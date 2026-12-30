"""Record bounded recent experiences for this role and combine them with autonomous activity for the next turn."""
import json
from datetime import timedelta

from veil import prompts
from veil.brain.storage.primitives import aware_record_time, load_json_dict, short_text
from veil.core.agent_types import UserError
from veil.core.facts import activity_context, activity_deliveries, activity_note
from veil.life.life_state import local_time_label
from veil.tools.recorded_tools import recorded_tool_name

MAX_ITEMS = 5
MAX_CONTEXT_BYTES = 18000
RECENT_AUTONOMY_LIMIT = 3
RECENT_AUTONOMY_HOURS = 48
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


def record_heart(store, cfg, note):
    with store.mutex:
        items = [old for old in _current_items(store, cfg) if old.get('kind') != 'heart']
        store.replace(f'{cfg.id}/recent-experiences.json', {'items': [*items, {'kind': 'heart', **note}]})


def last_glance(store, cfg):
    row = load_json_dict(store.root / cfg.id / 'glance-last.json', {}).get('activity')
    if (isinstance(row, dict) and aware_record_time(row.get('started_at'))
            and isinstance(row.get('foreground', {}), dict) and isinstance(row.get('tools', []), list)):
        return row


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
        reason = next((msg for code, msg in _GLANCE_ERROR_NOTES if ':' + code in reason), reason)
        if labels:
            reason = '；'.join([*labels, reason] if reason else labels)
    return {**activity, 'result_reason': reason}


def _glance_entry(activity, cfg):
    activity = glance_activity_outcome(activity, cfg)
    return {
        'id': 'glance:' + activity['started_at'], 'kind': 'glance', 'time': activity['started_at'],
        'foreground': {k: str(activity.get('foreground', {}).get(k) or '')[:200] for k in ('application', 'title')},
        'account': str(activity.get('note') or activity.get('decision') or '')[:600],
        'actions': [{k: str(a.get(k) or '')[:lim] for k, lim in (('tool', 80), ('path', 120), ('state', 40))}
                    for a in activity.get('tools', [])[:4] if isinstance(a, dict)],
        'result': activity.get('result', ''),
        'result_reason': str(activity.get('result_reason') or '')[:300] if activity.get('result_reason') != activity.get('decision') else '',
        **({'visual_status': vs[:60]} if (vs := str(activity.get('visual_status') or '').strip()) else {}),
        **({'deferred_thought': activity['deferred_thought'][:500]}
           if isinstance(activity.get('deferred_thought'), str) and activity['deferred_thought'].strip() else {}),
    }


def _recent_autonomy_entries(store, cfg, *, now_stamp=None, limit=RECENT_AUTONOMY_LIMIT):
    try:
        rows = store.read_tail(f'{cfg.id}/autonomy.jsonl', 12)
    except (OSError, UserError):
        return []
    ref = aware_record_time(now_stamp) if now_stamp else None
    cutoff = (ref - timedelta(hours=RECENT_AUTONOMY_HOURS)) if ref is not None else None
    picked = []
    for row in activity_deliveries(store, cfg, reversed(rows)):
        if not isinstance(row, dict) or (when := aware_record_time(started := row.get('started_at'))) is None:
            continue
        if ref is not None and (fin := aware_record_time(row.get('finished_at') or row.get('time'))) is not None and fin > ref:
            continue
        if cutoff is not None and when < cutoff and picked:
            continue
        note = short_text(activity_note(row), 220)
        picked.append({
            'kind': 'autonomy', 'time': str(started),
            'when': local_time_label(started, now_stamp),
            **activity_context(row),
            **({'thought_then': note} if note else {}),
            **({'unsent_thought': short_text(row['deferred_thought'], 240)}
               if isinstance(row.get('deferred_thought'), str) and row['deferred_thought'].strip() else {}),
        })
        if len(picked) >= limit:
            break
    return list(reversed(picked))


def _screen_entries(rows, glance, now_stamp):
    # Only the shell acknowledgement proves display. Older windows are never resurrected.
    before, seen = 0, set()
    for row in reversed(rows):
        if row.get('screen_pop_event') != 'shown' or recorded_tool_name(row) != 'ambush_screen':
            continue
        call, text, stamp = row.get('call_id'), row.get('screen_pop_text'), row.get('time')
        if not isinstance(call, str) or not call or call in seen or not isinstance(text, str) or not text or not aware_record_time(stamp):
            continue
        run = row.get('autonomy_run_id')
        if row.get('stale_glance'):
            continue
        if glance and aware_record_time(stamp) < aware_record_time(glance['started_at']):
            before += 1
            if before > 2:
                break
        seen.add(call)
        yield {'kind': 'screen_message', 'time': stamp, 'when': local_time_label(stamp, now_stamp),
               'call_id': call, 'style': row.get('screen_pop_style'), 'text': text[:500],
               'display_result': 'shown', 'activity_id': run}
        if len(seen) >= MAX_ITEMS:
            break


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


def heart_context(store, cfg, replies, cutoff):
    note = latest_heart_note(store, cfg, replies)
    if not note:
        return None
    source, window_start = aware_record_time(note['time']), aware_record_time(cutoff) if cutoff else None
    if window_start and source < window_start:
        return None
    return note


def recent_experience_context(store, cfg, *, now_stamp=None, for_autonomy=False, tool_rows=None, shown=None):
    if tool_rows is None:
        tool_rows = store.read_incremental(f'{cfg.id}/tools.jsonl')
    glance = last_glance(store, cfg)
    combined = list(_screen_entries(tool_rows, glance, now_stamp))
    if glance:
        combined.append(dict(_glance_entry(glance, cfg), when=local_time_label(glance['started_at'], now_stamp)))
    if not for_autonomy:
        combined.extend(_recent_autonomy_entries(store, cfg, now_stamp=now_stamp))
    if not combined:
        return None
    combined.sort(key=lambda it: str(it.get('time') or ''))
    while combined and len(json.dumps(combined, ensure_ascii=False).encode('utf-8')) > MAX_CONTEXT_BYTES - 1200:
        combined.pop(0)
    if shown is not None:
        shown.update('output:' + item['call_id'] for item in combined if item['kind'] == 'screen_message')
    return (prompts.text('memory.recent_experiences.frame').rstrip('\n') + '\nRecords: '
            + json.dumps(combined, ensure_ascii=False, separators=(',', ':'))) if combined else None


def experience_health(status):
    """Health verdict for recent-experience context and Dream unreviewed-chat switch."""
    if status.get('enabled') is False:
        return 'paused'
    if status.get('available') is False:
        return 'unknown'
    return 'idle' if status.get('enabled') and status.get('available') else 'unknown'
