"""Bounded, role-local continuity for recent desktop experiences, not long-term memory."""
import json
from datetime import datetime

from veil import prompts
from veil.core.agent_types import UserError


MAX_ITEMS = 5  # Last glance and its at most four screen-message tool actions.
MAX_CONTEXT_BYTES = 18000


def _timestamp(value):
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return stamp if stamp.tzinfo is not None else None
    except (AttributeError, TypeError, ValueError):
        return None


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
    record_experience(store, cfg, {
        'id': 'glance:' + activity['started_at'], 'kind': 'glance',
        'time': activity['started_at'],
        'foreground': {key: str(activity.get('foreground', {}).get(key) or '')[:200]
                       for key in ('application', 'title')},
        # This is the model's own account, never a copy of the raw UIA observation.
        'account': activity.get('decision', '')[:600],
        'actions': [{key: str(action.get(key) or '')[:limit]
                     for key, limit in (('tool', 80), ('path', 120), ('state', 40))}
                    for action in activity.get('tools', [])[:4] if isinstance(action, dict)],
        'result': activity.get('result', ''),
        'result_reason': (activity.get('result_reason', '')[:300]
                          if activity.get('result_reason') != activity.get('decision') else ''),
        **({'deferred_thought': activity['deferred_thought'][:500]}
           if isinstance(activity.get('deferred_thought'), str) and activity['deferred_thought'].strip() else {}),
    })


def recent_experience_context(store, cfg):
    with store.mutex:
        items = _bounded(_current_items(store, cfg, tolerant=True))
    if not items:
        return None
    return (prompts.text('memory.recent_experiences.frame').rstrip('\n') + '\nRecords: '
            + json.dumps(items, ensure_ascii=False, separators=(',', ':')))
