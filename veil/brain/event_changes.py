"""Apply event ownership, source and visibility changes in the caller's Brain transaction."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime

from veil.brain.storage import brain_events, brain_read, brain_writer
from veil.brain.storage.brain_authority import ProjectionConflict
from veil.brain.storage.primitives import (
    CLOSED_EMPTIED,
    CLOSED_FINISHED,
    event_edit_state,
    is_finished,
    is_retired,
    record_time,
    render_stage,
    render_stages,
    reopened,
)

_RETIRED_EVENT_KEYS = ('story_pending', 'dirty', 'pending_review', 'story_coverage', 'story_through_id')


def event_title(text):
    text = ' '.join((text or '').split())
    for idx, ch in enumerate(text):
        if ch in '。！？.!?' and idx >= 4:
            return text[:min(idx + 1, 100)]
    return text[:60]


def _clean_event(event, *, stamp):
    cleaned = {k: v for k, v in event.items() if k not in _RETIRED_EVENT_KEYS}
    cleaned['story'] = None
    cleaned['updated_at'] = stamp
    return cleaned


def _refresh_event(db, event, *, close_empty=False, remaining_body=None, appended_stages=None, reason='事件阶段调整'):
    stamp = datetime.now().astimezone().isoformat()
    event = _clean_event(event, stamp=stamp)
    stages = brain_events.ordered_stages(
        brain_events.read_rows(db, 'event-stages', event['event_id'], stage_scope='committed'))
    event.update(brain_events.stage_summary(stages))
    if not stages and close_empty:
        event.update(status='closed', closed_reason=CLOSED_EMPTIED, last_story_at=stamp)
        if mid := event.get('memory_id'):
            row = db.execute('SELECT is_deleted, is_tombstone FROM memories WHERE id=?', (mid,)).fetchone()
            if row is not None and not row[0] and not row[1]:
                brain_writer.apply_update_memory(db, mid, {'body': '这段经历已全部移到别处，不再从这里想起。'},
                                                 vector=None, state='pending', operation_reason='事件清空归档',
                                                 event_id=event['event_id'])
                brain_writer.apply_set_state(db, mid, archived=True, reason='事件清空归档')
    elif stages:
        mid = event.get('memory_id')
        if mid:
            row = db.execute('SELECT body, bucket, is_deleted, is_tombstone FROM memories WHERE id=?', (mid,)).fetchone()
            if row is not None and not row[2] and not row[3]:
                if appended_stages:
                    existing = brain_read.effective_memory_body(db, mid, row[0], archived=row[1] == 'archive')
                    addition = render_stages(appended_stages)
                    body = f'{existing.rstrip()}\n\n{addition}'.strip() if existing.strip() else addition
                else:
                    body = remaining_body if remaining_body is not None else render_stages(stages)
                brain_writer.apply_update_memory(db, mid, {'body': body}, vector=None, state='pending',
                                                 operation_reason=reason, event_id=event['event_id'])
        else:
            body = render_stages(stages)
            created = brain_writer.apply_create_memory(
                db, {'body': body, 'title': (event.get('title') or event_title(body) or 'Event')[:100]},
                vector=None, state='pending')
            event['memory_id'] = created['memory_id']
            db.execute('INSERT OR IGNORE INTO event_sources(event_id,ord,memory_id,part) VALUES(?,?,?,?)',
                       (event['event_id'], 0, event['memory_id'], 'projection'))
    brain_events.upsert_event(db, event, commit=False, ensure=False)
    return len(stages)


def edit_state(db, event, *, all_panel_edits=False):
    if not (key := event.get('memory_id')):
        return None
    return event_edit_state(brain_read.memory_edit_guards(db, [key]).get(key), event, all_panel_edits=all_panel_edits)


def _resolve_or_promote_target(db, target_id):
    if not target_id:
        return None
    direct = next(iter(brain_events.read_rows(db, 'events', target_id)), None)
    if direct is not None:
        return direct
    linked = brain_read.linked_events(db, (target_id,)).get(target_id)
    if linked:
        return next(iter(brain_events.read_rows(db, 'events', linked[0])), None)
    if not (seed := standalone_event(db, target_id)):
        return None
    event, stage, _ = seed
    brain_events.upsert_event(db, event, commit=False, ensure=False)
    brain_events.upsert_stage(db, stage, commit=False, ensure=False)
    db.execute('INSERT OR IGNORE INTO event_sources(event_id,ord,memory_id,part) VALUES(?,?,?,?)',
               (event['event_id'], 0, target_id, 'projection'))
    return event


def standalone_event(db, target_id):
    """An old card's first stage is the original, while its current body includes later edits."""
    guard = brain_read.memory_edit_guards(db, [target_id]).get(target_id)
    if not guard or guard['is_deleted'] or guard['is_tombstone'] or guard['bucket'] == 'archive':
        return None
    if event_edit_state(guard, {}):
        return None
    row = db.execute('SELECT title, name, body, created, why_remembered FROM memories WHERE id=?', (target_id,)).fetchone()
    if not row or not (row[2] or '').strip():
        return None
    title, name, current, created, why = row
    body = brain_read.standalone_origin(db, target_id, current)
    when = record_time(created) or datetime.now().astimezone()
    at_iso = created or when.isoformat()
    eid = f'e-{when:%Y%m%d}-{uuid.uuid4().hex[:12]}'
    sid = 's-' + hashlib.sha1(f'{target_id}|{body}|{at_iso}'.encode('utf-8')).hexdigest()[:16]
    stage = {'stage_id': sid, 'event_id': eid, 'state': 'committed', 'at': at_iso, 'occurred_at': at_iso,
             'saved_at': at_iso, 'at_known': bool(record_time(created)), 'text': body, 'why': why or ''}
    event = {'event_id': eid, 'memory_id': target_id, 'title': (title or name or event_title(body) or 'Event')[:100],
             'status': 'open', 'story': None, 'updated_at': datetime.now().astimezone().isoformat(),
             **brain_events.stage_summary([stage])}
    return event, stage, current


def replace_stage(body, stage, replacement=''):
    """Modify only an intact, unique paragraph of the current body."""
    padded = '\n\n' + body.strip() + '\n\n'
    for part in (render_stage(stage), stage['text'].strip()):
        marked = '\n\n' + part + '\n\n'
        if marked in padded and padded.find(marked) == padded.rfind(marked):
            return padded.replace(marked, '\n\n' + (replacement + '\n\n' if replacement else ''), 1).strip()
    return None


def _without_stages(db, source, moved):
    mid = source.get('memory_id')
    if not mid:
        return ''
    row = db.execute('SELECT body FROM memories WHERE id=?', (mid,)).fetchone()
    body = brain_read.effective_memory_body(db, mid, row[0])
    for stage in moved:
        body = replace_stage(body, stage)
        if body is None:
            break
    return body


def regroup_stages(db, stage_ids, why, *, source_id=None, target_id=None, title=''):
    stage_ids = list(dict.fromkeys(stage_ids))
    if not stage_ids:
        return None
    stages = db.execute("SELECT event_id,at FROM event_stages WHERE state='committed' AND "
                        "stage_id IN (SELECT value FROM json_each(?))", (json.dumps(stage_ids),)).fetchall()
    if len(stages) != len(stage_ids):
        return None
    source_id = source_id or stages[0][0]
    if any(owner != source_id for owner, _ in stages):
        return None
    source = next(iter(brain_events.read_rows(db, 'events', source_id)), None)
    if not source or is_retired(source) or edit_state(db, source):
        return None
    split = not target_id
    count, = db.execute("SELECT COUNT(*) FROM event_stages WHERE event_id=? AND state='committed'", (source_id,)).fetchone()
    empty = len(stage_ids) == count
    if empty and (split or brain_events.has_unfinished_stages(db, [source_id])):
        return None
    moved_stages = brain_events.ordered_stages(
        brain_events.read_rows(db, 'event-stages', stage_ids=stage_ids, stage_scope='committed'))
    remaining = _without_stages(db, source, moved_stages)
    if remaining is None or (source.get('memory_id') and (not remaining) != empty):
        return None
    target = _resolve_or_promote_target(db, target_id) if target_id else None
    if target_id and (not target or target.get('status') == 'merged' or target['event_id'] == source_id):
        return None
    if target and edit_state(db, target):
        return None
    if split:
        when = record_time(min(at or '' for _, at in stages)) or datetime.now().astimezone()
        target_eid = f'e-{when:%Y%m%d}-{uuid.uuid4().hex[:12]}'
        target = {'event_id': target_eid, 'title': (title or source.get('title') or 'Event')[:100],
                  'status': 'open', 'story': None, 'related_to': [source_id]}
    else:
        target_eid = target['event_id']
    brain_events.relocate_stages(db, source_id, target_eid, stage_ids)
    _refresh_event(db, source, close_empty=not split, remaining_body=remaining, reason='移出阶段' if not split else '拆分阶段')
    _refresh_event(db, reopened(target) if is_finished(target) else target,
                   appended_stages=None if split else moved_stages,
                   reason='拆分为独立经历' if split else '移入阶段')
    brain_events.append_ledger(db, 'event-op', {
        'at': datetime.now().astimezone().isoformat(), 'from': source_id, 'to': target_eid, 'why': why,
        **({'op': 'split', 'stages': stage_ids} if split else {'op': 'move', 'stage': stage_ids[0]}),
    })
    return target_eid


def withdraw_chat_drafts(db, drafts):
    affected, cards = {}, {}
    for eid, sid, mid, seq, _ in drafts:
        if eid:
            stages, revisions = affected.setdefault(eid, (set(), set()))
            if sid:
                stages.add(sid)
            else:
                revisions.add(seq)
        elif mid:
            cards.setdefault(mid, []).append(seq)
    for mid, removed in cards.items():
        brain_writer.retire_card_revisions(db, mid, removed)
    changed = bool(cards)
    for event in brain_events.read_rows(db, 'events', event_ids=list(affected)):
        if not (mid := event.get('memory_id')):
            continue
        if event.get('status') == 'merged':
            expected = event.get('story') or ''
            if not expected or not db.execute('SELECT 1 FROM memories WHERE id=? AND body=?', (mid, expected)).fetchone():
                continue
        elif is_retired(event):
            continue
        _withdraw_sources(db, event, *affected[event['event_id']])
        changed = True
    return changed


def _withdraw_sources(db, event, removed, retired):
    eid, mid = event['event_id'], event['memory_id']
    preserved = None
    if removed and not retired:
        stages = brain_events.read_rows(db, 'event-stages', stage_ids=list(removed), stage_scope='committed')
        if len(stages) == len(removed):
            preserved = _without_stages(db, event, stages)
    remaining, first, changes = brain_events.retire_chat_sources(db, event, removed, retired, preserved)
    stamp = datetime.now().astimezone().isoformat()
    event = _clean_event({**event, **brain_events.stage_summary(remaining)}, stamp=stamp)
    manual = event.get('story_source') == 'panel'
    if not manual and (guard := brain_read.memory_edit_guards(db, [mid]).get(mid)) and guard['lan_edited']:
        manual, titled = brain_events.legacy_panel_edits(db, event)
        if titled:
            event['title_source'] = 'panel'
    if manual:
        event['story_source'] = 'panel'
        changes.clear()
    elif 'body' in changes:
        if not changes['body']:
            event.update(status='closed', closed_reason='source_changed')
            brain_events.upsert_event(db, event, commit=False, ensure=False)
            brain_writer.apply_set_state(db, mid, archived=True, reason='原消息已变更')
            return
        event['story_source'] = 'tidy' if event.get('revision_id') else 'direct'
        event['last_story_at'] = stamp
    if not manual and event.get('title_source', first) in (removed | retired) and 'body' in changes:
        changes.setdefault('title', event_title(changes['body']))
    if 'title' in changes:
        event['title'] = changes['title']
        event.pop('title_source', None)
    if changes:
        saved = brain_writer.apply_update_memory(db, mid, changes, operation_reason='原消息已变更', event_id=eid)
        if saved.get('changed'):
            event.setdefault('withdrawn_versions', []).append(saved['version_seq'])
    brain_events.upsert_event(db, event, commit=False, ensure=False)


def close_event_tx(db, event_id, why, if_current):
    event = next(iter(brain_events.read_rows(db, 'events', event_id)), None) if event_id else None
    if not event:
        return 'unknown'
    state = edit_state(db, event, all_panel_edits=True)
    if state == 'unknown':
        return state
    if is_finished(event):
        return 'already'
    if is_retired(event):
        return 'retired'
    if if_current is not None and (event.get('status') != 'open' or not if_current()):
        return 'stale'
    if state:
        return state
    stamp, reason = datetime.now().astimezone().isoformat(), ' '.join(str(why or '').split())[:200]
    brain_events.upsert_event(db, {**event, 'status': 'closed', 'closed_reason': CLOSED_FINISHED,
                                   'closed_at': stamp, 'closed_why': reason}, commit=False, ensure=False)
    brain_events.append_ledger(db, 'event-op', {'at': stamp, 'op': 'close', 'event_id': event_id, 'why': reason})
    return 'closed'


def recover_stage_owner(db, draft):
    """Follow historical same-card merges without reviving a retired event."""
    seed = draft['event_row']
    mid, eid = seed.get('memory_id'), draft['event_id']
    seen = set()
    while True:
        current, stages = brain_events.event_snapshot(db, eid)
        if not current or current.get('status') != 'merged':
            break
        seen.add(eid)
        eid = current.get('merged_from')
        if not eid or eid in seen or not mid or current.get('memory_id') != mid:
            raise ProjectionConflict('stage owner retired')
    if seen and (not current or current.get('memory_id') != mid):
        raise ProjectionConflict('stage owner missing or moved')
    if is_retired(current) and not (
        current.get('closed_reason') == CLOSED_EMPTIED and not stages and mid and current.get('memory_id') == mid
    ):
        raise ProjectionConflict('stage owner retired')
    event = current or seed
    event = reopened(event) if current and current.get('status') == 'closed' else dict(event)
    if not event.get('memory_id') and not mid:
        rows = brain_events.read_ledger(db, 'event-projection', stage_ids=(draft['stage_id'],))
        mid = next((r['memory_id'] for r in reversed(rows) if r.get('memory_id')), None)
    event['memory_id'] = event.get('memory_id') or mid
    return event, current, stages


def repair_duplicate_events(db):
    groups, moved = {}, 0
    for event in brain_events.read_rows(db, 'events', event_scope='duplicates'):
        groups.setdefault(event['memory_id'], []).append(event)
    for memory_id, group in groups.items():
        guard = brain_read.memory_edit_guards(db, [memory_id]).get(memory_id)
        if any(event_edit_state(guard, ev) for ev in group):
            continue
        if brain_events.has_unfinished_stages(db, (ev['event_id'] for ev in group)):
            continue
        keep = max(group, key=lambda it: (bool(it.get('revision_id')), it.get('updated_at') or '',
                                           int(it.get('stage_count') or 0)))
        before, count = {'stage_count': keep.get('stage_count')}, 0
        for other in group:
            if other is not keep:
                count += brain_events.relocate_stages(db, other['event_id'], keep['event_id'])
                brain_events.upsert_event(db, {**other, 'status': 'merged', 'merged_from': keep['event_id']}, commit=False, ensure=False)
        stages = brain_events.read_rows(db, 'event-stages', keep['event_id'], stage_scope='committed')
        keep.update(brain_events.stage_summary(stages))
        brain_events.upsert_event(db, keep, commit=False, ensure=False)
        after = len(stages)
        brain_events.append_ledger(db, 'event-op', {
            'at': datetime.now().astimezone().isoformat(), 'op': 'merge', 'into': keep['event_id'],
            'memory_id': memory_id, 'stages': count, 'before': before, 'after': {'stage_count': after},
        })
        moved += count
    return moved
