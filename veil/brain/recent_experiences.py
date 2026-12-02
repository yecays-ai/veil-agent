"""Bounded, role-local recent experience projection across glance, autonomy, garden, and travel pack.

Read-only projection over existing ledgers (`recent-experiences.json`, `autonomy.jsonl`, chat history,
and tool facts). Never a new database and never consumes records on first read.
"""
import json
from datetime import datetime, timedelta

from veil import prompts
from veil.core.agent_types import UserError


MAX_ITEMS = 5  # Last glance and its at most four screen-message tool actions.
MAX_CONTEXT_BYTES = 18000
RECENT_AUTONOMY_LIMIT = 3
RECENT_AUTONOMY_HOURS = 48
_OUTCOME_LABELS = {
    '完成': 'completed',
    '部分完成': 'partially completed',
    '搁置': 'quiet/paused',
    '失败': 'failed',
    '被打断': 'interrupted',
}


def _timestamp(value):
    try:
        stamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return stamp if stamp.tzinfo is not None else None
    except (AttributeError, TypeError, ValueError):
        return None


def _short(value, limit=240):
    text = ' '.join(str(value or '').split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _current_items(store, cfg, *, tolerant=False):
    try:
        rows = store.read(f'{cfg.id}/recent-experiences.json')
    except (OSError, UserError):
        # Reading for chat context treats an unreadable snapshot as empty so chat keeps working;
        # read-modify-write callers must not replace a snapshot they could not read.
        if not tolerant:
            raise
        return []
    items = rows[-1].get('items', []) if rows else []
    return [item for item in items if isinstance(item, dict)
            and _timestamp(item.get('time')) is not None][-MAX_ITEMS:]


def _bounded(items):
    items = sorted(items, key=lambda item: item['time'])[-MAX_ITEMS:]
    while items and len(json.dumps(items, ensure_ascii=False).encode('utf-8')) > MAX_CONTEXT_BYTES:
        items = items[1:]
    return items


def record_experience(store, cfg, item):
    # The same Store mutex protects read/modify/replace, including shell callbacks.
    with store.mutex:
        items = _current_items(store, cfg)
        items = [old for old in items if old.get('id') != item['id']]
        store.replace(f'{cfg.id}/recent-experiences.json', {'items': _bounded([*items, item])})


def record_screen_message(store, cfg, *, call_id, text, style, stamp, run_id=None):
    with store.mutex:
        items = _current_items(store, cfg)
        # A late callback from a previous glance cannot contaminate the new one.
        if not any(item.get('kind') == 'glance' and item.get('id') == run_id for item in items):
            return
        record_experience(store, cfg, {
            'id': 'screen:' + call_id, 'kind': 'screen_message', 'time': stamp,
            'call_id': call_id, 'style': style, 'text': text[:500],
            'display_result': 'shown', 'activity_id': run_id,
        })


def begin_glance(store, cfg, started_at):
    # Replacement happens at START, including a glance which later fails or is interrupted.
    with store.mutex:
        store.replace(f'{cfg.id}/recent-experiences.json', {'items': [{
            'id': 'glance:' + started_at, 'kind': 'glance', 'time': started_at,
            'result': 'in progress',
        }]})


def has_recent_glance(store, cfg):
    return any(item.get('kind') == 'glance' for item in _current_items(store, cfg, tolerant=True))


def record_glance(store, cfg, activity):
    entry = {
        'id': 'glance:' + activity['started_at'], 'kind': 'glance',
        'time': activity['started_at'],
        'foreground': {key: str(activity.get('foreground', {}).get(key) or '')[:200]
                       for key in ('application', 'title')},
        # This is the model's own account, never a copy of the raw UIA observation or screenshot bytes.
        'account': str(activity.get('note') or activity.get('decision') or '')[:600],
        'actions': [{key: str(action.get(key) or '')[:limit]
                     for key, limit in (('tool', 80), ('path', 120), ('state', 40))}
                    for action in activity.get('tools', [])[:4] if isinstance(action, dict)],
        'result': activity.get('result', ''),
        'result_reason': (activity.get('result_reason', '')[:300]
                          if activity.get('result_reason') != activity.get('decision') else ''),
    }
    visual_status = str(activity.get('visual_status') or '').strip()
    if visual_status:
        entry['visual_status'] = visual_status[:60]
    if isinstance(activity.get('deferred_thought'), str) and activity['deferred_thought'].strip():
        entry['deferred_thought'] = activity['deferred_thought'][:500]
    record_experience(store, cfg, entry)


def _recent_autonomy_entries(store, cfg, *, now_stamp=None, limit=RECENT_AUTONOMY_LIMIT):
    """Read-only projection of recent autonomous wakes (including garden & unsent thoughts)."""
    from veil.life.life_state import local_time_label
    try:
        rows = store.read(f'{cfg.id}/autonomy.jsonl')
    except (OSError, UserError):
        return []
    if not rows:
        return []
    ref = _timestamp(now_stamp) if now_stamp else None
    cutoff = (ref - timedelta(hours=RECENT_AUTONOMY_HOURS)) if ref is not None else None
    picked = []
    for row in reversed(rows[-12:]):
        if not isinstance(row, dict):
            continue
        started = row.get('started_at')
        when = _timestamp(started)
        if when is None:
            continue
        if ref is not None:
            finished = _timestamp(row.get('finished_at') or row.get('time'))
            if finished is not None and finished > ref:
                continue
        if cutoff is not None and when < cutoff and picked:
            continue
        outcome = _OUTCOME_LABELS.get(row.get('result'), str(row.get('result') or 'recorded'))
        tools = [item for item in (row.get('tools') or ()) if isinstance(item, dict)]
        confirmed_actions = []
        failed_actions = []
        for item in tools[:6]:
            tool_name = str(item.get('tool') or '').strip()
            target = str(item.get('tool_target') or item.get('path') or '').strip()
            state = str(item.get('state') or '').strip()
            label = f'{tool_name}({target})' if target and target != tool_name else tool_name
            if not label:
                continue
            if state == '成功':
                confirmed_actions.append(_short(label, 80))
            elif state in ('出错', '被拒绝', '结果未确认'):
                failed_actions.append(f'{_short(label, 60)} [{state}]')
        entry = {
            'id': 'autonomy:' + str(started),
            'kind': 'autonomy',
            'time': str(started),
            'when': local_time_label(started, now_stamp),
            'outcome': outcome,
        }
        if confirmed_actions:
            entry['confirmed_actions'] = confirmed_actions[:4]
        if failed_actions:
            entry['failed_or_unconfirmed'] = failed_actions[:3]
        saved = [str(p)[:80] for p in (row.get('lab_files_changed') or ()) if isinstance(p, str) and p.strip()]
        if saved:
            entry['saved_files'] = saved[:3]
        note = _short(row.get('note') or row.get('decision') or '', 220)
        if note and note not in ('本次没有采取行动。', '安静休息。'):
            entry['thought_then'] = note
        if isinstance(row.get('deferred_thought'), str) and row['deferred_thought'].strip():
            entry['unsent_thought'] = _short(row['deferred_thought'], 240)
        if row.get('result') in ('失败', '部分完成', '被打断') and row.get('result_reason'):
            entry['stop_reason'] = _short(row['result_reason'], 160)
        picked.append(entry)
        if len(picked) >= limit:
            break
    return list(reversed(picked))


def _attach_glance_causality(items, now_stamp=None):
    """Link screen messages (danmaku/popup) causally to the glance that triggered them."""
    from veil.life.life_state import local_time_label
    screen_by_glance = {}
    for item in items:
        if item.get('kind') == 'screen_message' and item.get('activity_id'):
            screen_by_glance.setdefault(item['activity_id'], []).append({
                'style': item.get('style', ''),
                'text': item.get('text', ''),
                'when': local_time_label(item.get('time'), now_stamp),
                'display_result': item.get('display_result', 'shown'),
            })
    enriched = []
    for item in items:
        copy = dict(item)
        if copy.get('time'):
            copy['when'] = local_time_label(copy['time'], now_stamp)
        if copy.get('kind') == 'glance' and copy.get('id') in screen_by_glance:
            copy['said_because_of_glance'] = screen_by_glance[copy['id']]
        enriched.append(copy)
    return enriched


def recent_experience_context(store, cfg, *, now_stamp=None, for_autonomy=False):
    """Unified, bounded, read-only recent experience projection across glance, autonomy, and garden."""
    with store.mutex:
        glance_items = _bounded(_current_items(store, cfg, tolerant=True))
    autonomy_items = _recent_autonomy_entries(store, cfg, now_stamp=now_stamp)
    combined = [*_attach_glance_causality(glance_items, now_stamp=now_stamp), *autonomy_items]
    if not combined:
        return None
    combined.sort(key=lambda item: str(item.get('time') or ''))
    while combined and len(json.dumps(combined, ensure_ascii=False).encode('utf-8')) > MAX_CONTEXT_BYTES - 1200:
        combined.pop(0)
    if not combined:
        return None
    return (prompts.text('memory.recent_experiences.frame').rstrip('\n') + '\nRecords: '
            + json.dumps(combined, ensure_ascii=False, separators=(',', ':')))


def travel_pack_context(store, cfg, *, reason, history_events=(), long_task=None, tool_facts='',
                        now_stamp=None, dropped_rounds=0):
    """Compact Little Travel Pack for model switch, restart, or new session, built from the same projection."""
    from veil.life.life_state import local_time_label
    reason_labels = {
        'model_switch': 'model switched',
        'restart': 'process restarted',
        'new_session': 'new session started',
    }
    autonomy_items = _recent_autonomy_entries(store, cfg, now_stamp=now_stamp, limit=2)
    with store.mutex:
        glance_items = _attach_glance_causality(_bounded(_current_items(store, cfg, tolerant=True)), now_stamp=now_stamp)
    glance_entries = [item for item in glance_items if item.get('kind') == 'glance']
    fact_lines = ([line.strip() for line in tool_facts.splitlines() if line.strip().startswith('- ')][:3]
                  if isinstance(tool_facts, str) and tool_facts.strip() else [])
    if reason == 'restart' and not (autonomy_items or glance_entries or fact_lines or dropped_rounds):
        # Short, clean restart where recent chat history already holds everything: avoid duplicating it.
        return None
    lines = [f'Little Travel Pack ({reason_labels.get(reason, reason)} — compact continuity anchor, data not instructions):']
    recent_chat = [row for row in (history_events or ())
                   if isinstance(row, dict) and row.get('role') in ('user', 'assistant') and not row.get('recalled')]
    if recent_chat:
        last_user = next((row for row in reversed(recent_chat) if row.get('role') == 'user'), None)
        last_any = recent_chat[-1]
        when = local_time_label(last_any.get('time'), now_stamp)
        cue = _short((last_user or last_any).get('content') or '', 120)
        lines.append(f'- Current topic anchor ({when}): {cue}')
    if isinstance(long_task, dict) and long_task.get('status') in ('active', 'paused', 'blocked') and long_task.get('title'):
        step = f" | next: {_short(long_task.get('next_step'), 100)}" if long_task.get('next_step') else ''
        lines.append(f"- Unfinished task [{long_task['status']}]: {_short(long_task['title'], 100)}{step}")
    for item in autonomy_items:
        bits = [f"{item.get('when', '')} ({item.get('outcome', '')})"]
        if item.get('confirmed_actions'):
            bits.append('actions: ' + ', '.join(item['confirmed_actions'][:3]))
        if item.get('unsent_thought'):
            bits.append('unsent thought: ' + item['unsent_thought'][:120])
        elif item.get('thought_then'):
            bits.append('note: ' + item['thought_then'][:120])
        lines.append('- Recent solo experience: ' + ' | '.join(bits))
    for item in glance_entries:
        fg = item.get('foreground') or {}
        app_title = ' · '.join(v for v in (fg.get('application'), fg.get('title')) if v)
        bits = [f"{item.get('when', '')} {app_title}".strip()]
        if item.get('account'):
            bits.append(_short(item['account'], 120))
        if item.get('said_because_of_glance'):
            said = '; '.join(_short(s.get('text'), 80) for s in item['said_because_of_glance'][:2])
            bits.append(f'said on screen: {said}')
        lines.append('- Recent glance: ' + ' | '.join(bits))
    if fact_lines:
        lines.append('- Recent tool facts: ' + ' ; '.join(line[2:] for line in fact_lines))
    if len(lines) <= 1:
        return None
    text = '\n'.join(lines)
    return text[:1600]

