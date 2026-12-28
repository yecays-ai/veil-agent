"""Record bounded recent experiences for this role and combine them with autonomous activity for the next turn."""
import json
from datetime import timedelta

from veil import prompts
from veil.brain.storage.primitives import aware_record_time, short_text
from veil.core.agent_types import UserError
from veil.core.facts import activity_deliveries, activity_note
from veil.life.life_state import local_time_label
from veil.tools.recorded_tools import recorded_tool_name, recorded_target

MAX_ITEMS = 5
MAX_CONTEXT_BYTES = 18000
RECENT_AUTONOMY_LIMIT = 3
RECENT_AUTONOMY_HOURS = 48
_OUTCOME_LABELS = {'完成': 'completed', '部分完成': 'partially completed', '搁置': 'quiet/paused', '失败': 'failed', '被打断': 'interrupted'}
_GLANCE_ERROR_NOTES = (
    ('image_unsupported', '这条模型线路未启用图片输入，后续请求没有发出'),
    ('image_capability_unknown', '未确认模型支持图片，后续请求没有发出'),
    ('tools_capability_unknown', '未确认模型支持工具，后续请求没有发出'),
)


def _current_items(store, cfg, *, tolerant=False):
    try:
        rows = store.read(f'{cfg.id}/recent-experiences.json')
    except (OSError, UserError):
        if not tolerant:
            raise
        return []
    items = rows[-1].get('items', []) if rows else []
    return [it for it in items if isinstance(it, dict) and aware_record_time(it.get('time')) is not None]


def _bounded(items):
    ordered = sorted(items, key=lambda it: it['time'])
    heart = [it for it in ordered if it.get('kind') == 'heart'][-1:]
    items = [it for it in ordered if it.get('kind') != 'heart'][-MAX_ITEMS:]
    while items and len(json.dumps([*items, *heart], ensure_ascii=False).encode('utf-8')) > MAX_CONTEXT_BYTES:
        items = items[1:]
    return [*items, *heart]


def record_experience(store, cfg, item):
    with store.mutex:
        items = _current_items(store, cfg)
        run_id = item.get('activity_id') if item.get('kind') == 'screen_message' else None
        if str(run_id or '').startswith('glance:') and not any(r.get('kind') == 'glance' and r.get('id') == run_id for r in items):
            return
        items = [old for old in items if old.get('id') != item['id']]
        store.replace(f'{cfg.id}/recent-experiences.json', {'items': _bounded([*items, item])})


def record_screen_message(store, cfg, *, call_id, text, style, stamp, run_id=None):
    record_experience(store, cfg, {'id': 'screen:' + call_id, 'kind': 'screen_message', 'time': stamp,
                                   'call_id': call_id, 'style': style, 'text': text[:500],
                                   'display_result': 'shown', 'activity_id': run_id})


def begin_glance(store, cfg, started_at):
    with store.mutex:
        previous = _current_items(store, cfg, tolerant=True)
        shown = [it for it in previous if it.get('kind') == 'screen_message' and it.get('display_result') == 'shown'
                 and isinstance(it.get('text'), str) and it['text'].strip()]
        store.replace(f'{cfg.id}/recent-experiences.json', {'items': [
            *sorted(shown, key=lambda it: str(it.get('time') or ''))[-2:],
            *(it for it in previous if it.get('kind') == 'heart'),
            {'id': 'glance:' + started_at, 'kind': 'glance', 'time': started_at, 'result': 'in progress'},
        ]})


def glance_activity_outcome(activity, cfg, store=None):
    result, reason = activity.get('result', ''), str(activity.get('result_reason') or '')
    delivered = {recorded_tool_name(a) for a in activity.get('tools') or ()
                 if isinstance(a, dict) and a.get('state') == '成功'}
    # Older custom names were saved in the glance summary without a canonical name.
    # The original tool ledger can identify them, but only within this exact glance.
    if store and activity.get('started_at') and result in ('失败', '搁置', '部分完成'):
        from veil.tools.tool_groups import group_of
        from veil.tools.tool_facts import tool_fact_rows
        unknown = {name for name in delivered if name and group_of(name) == 'other'}
        if unknown:
            run_id = 'glance:' + activity['started_at']
            try:
                rows = (r for r in store.read_incremental(f'{cfg.id}/tools.jsonl')
                        if isinstance(r, dict) and r.get('autonomy_run_id') == run_id)
                delivered.update(recorded_tool_name(r) for r, orphaned in tool_fact_rows(rows)
                                 if not orphaned and r.get('tool') in unknown and r.get('state') == '成功')
            except (OSError, UserError):
                pass  # No confirmed historical receipt; never infer delivery.
    labels = [label for name, label in (('ambush_screen', '屏幕消息已显示'), ('bubble_up', '聊天消息已送达')) if name in delivered]
    if result in ('失败', '搁置', '部分完成'):
        if labels:
            result = '部分完成'
        reason = next((msg for code, msg in _GLANCE_ERROR_NOTES if ':' + code in reason), reason)
        if labels:
            reason = '；'.join([*labels, reason] if reason else labels)
    return {**activity, 'result': result, 'result_reason': reason}


def record_glance(store, cfg, activity):
    activity = glance_activity_outcome(activity, cfg)
    entry = {
        'id': 'glance:' + activity['started_at'], 'kind': 'glance', 'time': activity['started_at'],
        'foreground': {k: str(activity.get('foreground', {}).get(k) or '')[:200] for k in ('application', 'title')},
        'account': str(activity.get('note') or activity.get('decision') or '')[:600],
        'actions': [{k: str(a.get(k) or '')[:lim] for k, lim in (('tool', 80), ('path', 120), ('state', 40))}
                    for a in activity.get('tools', [])[:4] if isinstance(a, dict)],
        'result': activity.get('result', ''),
        'result_reason': activity.get('result_reason', '')[:300] if activity.get('result_reason') != activity.get('decision') else '',
        **({'visual_status': vs[:60]} if (vs := str(activity.get('visual_status') or '').strip()) else {}),
        **({'deferred_thought': activity['deferred_thought'][:500]}
           if isinstance(activity.get('deferred_thought'), str) and activity['deferred_thought'].strip() else {}),
    }
    record_experience(store, cfg, entry)


def _recent_autonomy_entries(store, cfg, *, now_stamp=None, limit=RECENT_AUTONOMY_LIMIT):
    try:
        rows = store.read_incremental(f'{cfg.id}/autonomy.jsonl')
    except (OSError, UserError):
        return []
    if not rows:
        return []
    ref = aware_record_time(now_stamp) if now_stamp else None
    cutoff = (ref - timedelta(hours=RECENT_AUTONOMY_HOURS)) if ref is not None else None
    picked = []
    for row in activity_deliveries(store, cfg, reversed(rows[-12:])):
        if not isinstance(row, dict) or (when := aware_record_time(started := row.get('started_at'))) is None:
            continue
        if ref is not None and (fin := aware_record_time(row.get('finished_at') or row.get('time'))) is not None and fin > ref:
            continue
        if cutoff is not None and when < cutoff and picked:
            continue
        ok, bad = [], []
        for it in [t for t in (row.get('tools') or ()) if isinstance(t, dict)][:6]:
            tname, target, state = str(recorded_tool_name(it) or '').strip(), str(recorded_target(it, it.get('tool_target') or it.get('path')) or '').strip(), str(it.get('state') or '').strip()
            if not (label := f'{tname}({target})' if target and target != tname else tname):
                continue
            if state == '成功':
                ok.append(short_text(label, 80))
            elif state in ('出错', '被拒绝', '结果未确认'):
                bad.append(f'{short_text(label, 60)} [{state}]')
        saved = [str(p)[:80] for p in (row.get('lab_files_changed') or ()) if isinstance(p, str) and p.strip()]
        note = short_text(activity_note(row), 220)
        picked.append({
            'id': 'autonomy:' + str(started), 'kind': 'autonomy', 'time': str(started),
            'when': local_time_label(started, now_stamp),
            'outcome': _OUTCOME_LABELS.get(row.get('result'), str(row.get('result') or 'recorded')),
            **({'confirmed_actions': ok[:4]} if ok else {}),
            **({'failed_or_unconfirmed': bad[:3]} if bad else {}),
            **({'saved_files': saved[:3]} if saved else {}),
            **({'thought_then': note} if note else {}),
            **({'unsent_thought': short_text(row['deferred_thought'], 240)}
               if isinstance(row.get('deferred_thought'), str) and row['deferred_thought'].strip() else {}),
            **({'stop_reason': short_text(row['result_reason'], 160)}
               if row.get('result') in ('失败', '部分完成', '被打断') and row.get('result_reason') else {}),
        })
        if len(picked) >= limit:
            break
    return list(reversed(picked))


def _attach_glance_causality(items, now_stamp=None):
    screen_by_glance = {}
    for it in items:
        if it.get('kind') == 'screen_message' and it.get('activity_id'):
            screen_by_glance.setdefault(it['activity_id'], []).append({
                'style': it.get('style', ''), 'text': it.get('text', ''),
                'when': local_time_label(it.get('time'), now_stamp),
                'display_result': it.get('display_result', 'shown'),
            })
    return [{**it, **({'when': local_time_label(it['time'], now_stamp)} if it.get('time') else {}),
             **({'said_because_of_glance': screen_by_glance[it['id']]}
                if it.get('kind') == 'glance' and it.get('id') in screen_by_glance else {})} for it in items]


def latest_heart_note(store, cfg, replies):
    with store.mutex:
        notes = [r for r in _current_items(store, cfg, tolerant=True) if r.get('kind') == 'heart']
    for row in replies:
        if 'heart_note' in row:
            notes.append(row)
        if isinstance(row.get('heart_followup'), dict) and 'heart_note' in row['heart_followup']:
            notes.append(row['heart_followup'])
    dated = ((s, r) for r in reversed(notes) if (s := aware_record_time(r.get('heart_note_time') or r.get('time'))) is not None)
    stamp, latest = max(dated, key=lambda p: p[0], default=(None, {}))
    text = latest.get('heart_note')
    return {'time': stamp.isoformat(), 'text': text} if isinstance(text, str) and text.strip() else None


def heart_context(store, cfg, replies, cutoff, *, now_stamp, autonomous):
    note = latest_heart_note(store, cfg, replies)
    if not note:
        return None
    source, window_start = aware_record_time(note['time']), aware_record_time(cutoff) if cutoff else None
    if (window_start and source < window_start) or (autonomous and aware_record_time(now_stamp) - source > timedelta(hours=RECENT_AUTONOMY_HOURS)):
        return None
    return note


def recent_experience_context(store, cfg, *, now_stamp=None, for_autonomy=False):
    with store.mutex:
        glance_items = _bounded([it for it in _current_items(store, cfg, tolerant=True) if it.get('kind') != 'heart'])
    combined = [*_attach_glance_causality(glance_items, now_stamp=now_stamp),
                *([] if for_autonomy else _recent_autonomy_entries(store, cfg, now_stamp=now_stamp))]
    if not combined:
        return None
    combined.sort(key=lambda it: str(it.get('time') or ''))
    while combined and len(json.dumps(combined, ensure_ascii=False).encode('utf-8')) > MAX_CONTEXT_BYTES - 1200:
        combined.pop(0)
    return (prompts.text('memory.recent_experiences.frame').rstrip('\n') + '\nRecords: '
            + json.dumps(combined, ensure_ascii=False, separators=(',', ':'))) if combined else None


def experience_health(status):
    """One current-work verdict for health inspection, diagnostics and maintenance notices."""
    last, recovery = status.get('last') or {}, status.get('recovery') or {}
    if status.get('enabled') is False:
        return 'paused'
    if status.get('available') is False:
        return 'unknown'
    if status.get('enabled') and status.get('available') and status.get('worker_exited'):
        return 'stalled'
    backlog = sum(int(recovery.get(key) or 0) for key in ('pending', 'needs-review', 'needs-source'))
    pending = status.get('pending_chars')
    if last.get('kind') == 'error' and (pending is None or pending > 0 or backlog):
        return 'error'
    if any(recovery.get(key) for key in ('needs-review', 'needs-source')):
        return 'attention'
    if last.get('kind') == 'budget':
        return 'budget'
    if last:
        return 'observed'
    return 'idle' if status.get('enabled') and status.get('available') else 'unknown'
