"""Record bounded recent experiences for this role and combine them with autonomous activity for the next turn."""
import json
from datetime import timedelta

from veil import prompts
from veil.brain.storage.brain_read import aware_record_time
from veil.core.agent_types import UserError


MAX_ITEMS = 5  # Bounded recent glance and confirmed desktop displays.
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
            and aware_record_time(item.get('time')) is not None]


def _bounded(items):
    ordered = sorted(items, key=lambda item: item['time'])
    heart = [item for item in ordered if item.get('kind') == 'heart'][-1:]
    items = [item for item in ordered if item.get('kind') != 'heart'][-MAX_ITEMS:]
    # Keep even an empty heart: it prevents a cleared chat note from resurfacing.
    while items and len(json.dumps([*items, *heart], ensure_ascii=False).encode('utf-8')) > MAX_CONTEXT_BYTES:
        items = items[1:]
    return [*items, *heart]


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
        if str(run_id or '').startswith('glance:') and not any(
                item.get('kind') == 'glance' and item.get('id') == run_id for item in items):
            return
        record_experience(store, cfg, {
            'id': 'screen:' + call_id, 'kind': 'screen_message', 'time': stamp,
            'call_id': call_id, 'style': style, 'text': text[:500],
            'display_result': 'shown', 'activity_id': run_id,
        })


def begin_glance(store, cfg, started_at):
    # Replacement happens at START, including a glance which later fails or is interrupted.
    # Keep recent shown messages so a failed or blocked follow-up
    # glance never erases the danmaku/popup Peter just sent; old glance observations stay cleared.
    with store.mutex:
        previous = _current_items(store, cfg, tolerant=True)
        shown_messages = [
            item for item in previous
            if item.get('kind') == 'screen_message'
            and item.get('display_result') == 'shown'
            and isinstance(item.get('text'), str) and item.get('text').strip()
        ]
        kept = sorted(shown_messages, key=lambda item: str(item.get('time') or ''))[-2:]
        store.replace(f'{cfg.id}/recent-experiences.json', {'items': [
            *kept,
            *(item for item in previous if item.get('kind') == 'heart'),
            {
                'id': 'glance:' + started_at, 'kind': 'glance', 'time': started_at,
                'result': 'in progress',
            },
        ]})


def glance_activity_outcome(activity, cfg):
    """Describe the run from confirmed delivery, even for records saved by older versions."""
    result = activity.get('result', '')
    reason = str(activity.get('result_reason') or '')
    aliases = {alias: name for name, alias in (getattr(cfg, 'tool_aliases', None) or {}).items()}
    delivered = {aliases.get(action.get('tool'), action.get('tool'))
                 for action in activity.get('tools') or ()
                 if isinstance(action, dict) and action.get('state') == '成功'}
    labels = [label for name, label in (('screen_pop', '屏幕消息已显示'), ('send_message', '聊天消息已送达'))
              if name in delivered]
    if result in ('失败', '搁置', '部分完成'):
        if labels:
            result = '部分完成'
        for code, message in (
            ('image_unsupported', '这条模型线路未启用图片输入，后续请求没有发出'),
            ('image_capability_unknown', '未确认模型支持图片，后续请求没有发出'),
            ('tools_capability_unknown', '未确认模型支持工具，后续请求没有发出'),
        ):
            if ':' + code in reason:
                reason = message
                break
        if labels:
            reason = '；'.join([*labels, reason] if reason else labels)
    return {**activity, 'result': result, 'result_reason': reason}


def record_glance(store, cfg, activity):
    activity = glance_activity_outcome(activity, cfg)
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
    ref = aware_record_time(now_stamp) if now_stamp else None
    cutoff = (ref - timedelta(hours=RECENT_AUTONOMY_HOURS)) if ref is not None else None
    picked = []
    for row in reversed(rows[-12:]):
        if not isinstance(row, dict):
            continue
        started = row.get('started_at')
        when = aware_record_time(started)
        if when is None:
            continue
        if ref is not None:
            finished = aware_record_time(row.get('finished_at') or row.get('time'))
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


def latest_heart_note(store, cfg, replies):
    """An explicit release shadows earlier notes, even after a restart."""
    with store.mutex:
        notes = [row for row in _current_items(store, cfg, tolerant=True) if row.get('kind') == 'heart']
    for row in replies:
        if 'heart_note' in row:
            notes.append(row)
        if isinstance(row.get('heart_followup'), dict):
            notes.append(row['heart_followup'])
    # In a single timestamp prefer the later bubble/follow-up over its first draft.
    dated = ((stamp, row) for row in reversed(notes)
             if (stamp := aware_record_time(row.get('heart_note_time') or row.get('time'))) is not None)
    stamp, latest = max(dated, key=lambda pair: pair[0], default=(None, {}))
    text = latest.get('heart_note')
    if isinstance(text, str) and text.strip():
        return {'time': stamp.isoformat(), 'text': text}


def heart_context(store, cfg, replies, cutoff, *, now_stamp, autonomous):
    """Project a dated experience within the existing history and wake windows."""
    from veil.life.life_state import TIME_SEPARATOR_MINUTES

    note = latest_heart_note(store, cfg, replies)
    if not note:
        return None
    source = aware_record_time(note['time'])
    window_start = aware_record_time(cutoff) if cutoff else None
    if window_start and source < window_start:
        return None
    age = aware_record_time(now_stamp) - source
    if autonomous and age > timedelta(hours=RECENT_AUTONOMY_HOURS):
        return None
    return {**note, 'returning': age >= timedelta(minutes=TIME_SEPARATOR_MINUTES)}


def recent_experience_context(store, cfg, *, now_stamp=None, for_autonomy=False):
    """Unified, bounded, read-only recent experience projection across glance, autonomy, and garden."""
    with store.mutex:
        glance_items = _bounded([item for item in _current_items(store, cfg, tolerant=True)
                                 if item.get('kind') != 'heart'])
    autonomy_items = [] if for_autonomy else _recent_autonomy_entries(store, cfg, now_stamp=now_stamp)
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

