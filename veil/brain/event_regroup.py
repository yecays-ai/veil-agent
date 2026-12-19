"""Correct event membership and lifecycle, without a second memory write path."""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime

from veil.brain.event_story import CLOSED_EMPTIED, CLOSED_FINISHED, is_finished, is_retired, reopened, story_edited_after_save
from veil.brain.storage import brain_events, brain_writer
from veil.brain.storage.brain_read import recall_visible, record_time


def _refresh_event(db, event, *, close_empty=False):
    event = dict(event)
    stages = brain_events.read_rows(db, 'event-stages', event['event_id'], stage_scope='committed')
    event.update(brain_events.stage_summary(stages))
    if not stages and close_empty:
        event.update({'story': '', 'status': 'closed',
                      'closed_reason': CLOSED_EMPTIED,
                      'dirty': False,
                      'last_story_at': datetime.now().astimezone().isoformat()})
        memory_id = event.get('memory_id')
        archived_id = None
        if memory_id:
            row = db.execute(
                'SELECT is_deleted, is_tombstone FROM memories WHERE id=?',
                (memory_id,)).fetchone()
            if row is not None and not row[0] and not row[1]:
                brain_writer.apply_update_memory(
                    db, memory_id, {'body': '这段经历已全部移到别处，不再从这里想起。'},
                    vector=None, state='pending', operation_reason='事件清空归档')
                brain_writer.apply_set_state(
                    db, memory_id, archived=True, reason='事件清空归档')
                archived_id = memory_id
        brain_events.upsert_event(db, event, commit=False, ensure=False)
        return 0, archived_id
    event.update(story_pending=True, dirty=True)
    brain_events.upsert_event(db, event, commit=False, ensure=False)
    return len(stages), None


def _edit_state(db, event, *, all_panel_edits=False):
    if not (key := event.get('memory_id')):
        return None
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute("""SELECT m.bucket,m.type,m.is_tombstone,m.is_deleted,s.locked,s.lan_edited,
        EXISTS(SELECT 1 FROM delete_requests d WHERE d.memory_id=m.id AND d.status='pending') AS delete_pending
        FROM memories m LEFT JOIN sidecar_state s ON s.memory_id=m.id WHERE m.id=?""", (key,)).fetchone()
    if not row or not recall_visible(dict(row)):
        return 'unknown'
    if row['locked']:
        return 'locked'
    if row['lan_edited'] and (all_panel_edits or story_edited_after_save(row['lan_edited'], event)):
        return 'edited'
    return None


def regroup(db, stage_ids, why, *, source_id=None, target_id=None, title=''):
    """The UI's move/split, including permissions and dates, on one current SQLite snapshot."""
    stage_ids = list(dict.fromkeys(stage_ids))
    if not stage_ids:
        return None, None
    stages = db.execute("SELECT event_id,at FROM event_stages WHERE state='committed' AND "
                        "stage_id IN (SELECT value FROM json_each(?))", (json.dumps(stage_ids),)).fetchall()
    if len(stages) != len(stage_ids):
        return None, None
    source_id = source_id or stages[0][0]
    if source_id == target_id or any(owner != source_id for owner, _ in stages):
        return None, None
    events = {e['event_id']: e for e in brain_events.read_rows(
        db, 'events', event_ids=[source_id, target_id] if target_id else [source_id])}
    source, target = events.get(source_id), events.get(target_id)
    if not source or (target_id and (not target or target.get('status') == 'merged')):
        return None, None
    for event in events.values():
        state = _edit_state(db, event)
        if state == 'edited' and target_id:
            brain_events.append_ledger(db, 'event-review', {'event_id': source_id,
                'at': datetime.now().astimezone().isoformat(),
                'reason': 'A user-edited event was not regrouped.'})
        if state:
            return None, None
    split = target is None
    if split:
        count, = db.execute("SELECT COUNT(*) FROM event_stages WHERE event_id=? AND state='committed'",
                            (source_id,)).fetchone()
        if len(stage_ids) == count:
            return None, None
        when = record_time(min(at or '' for _, at in stages)) or datetime.now().astimezone()
        target_id = f'e-{when:%Y%m%d}-{uuid.uuid4().hex[:12]}'
        target = {'event_id': target_id, 'title': (title or source.get('title') or 'Event')[:100],
                  'status': 'open', 'story': '', 'related_to': [source_id]}
    brain_events.relocate_stages(db, source_id, target_id, stage_ids)
    _, archived = _refresh_event(db, source, close_empty=not split)
    _refresh_event(db, reopened(target) if is_finished(target) else target)
    brain_events.append_ledger(db, 'event-op', {'at': datetime.now().astimezone().isoformat(),
        'from': source_id, 'to': target_id, 'why': why,
        **({'op': 'split', 'stages': stage_ids} if split else {'op': 'move', 'stage': stage_ids[0]})})
    return target_id, archived


def close_event(db, event_id, why, if_current):
    """Resolve the actual current event and its edit rights in the same write transaction."""
    event = next(iter(brain_events.read_rows(db, 'events', event_id)), None) if event_id else None
    if not event:
        return 'unknown'
    state = _edit_state(db, event, all_panel_edits=True)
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
    stamp = datetime.now().astimezone().isoformat()
    reason = ' '.join(str(why or '').split())[:200]
    brain_events.upsert_event(db, {**event, 'status': 'closed', 'closed_reason': CLOSED_FINISHED,
                                  'closed_at': stamp, 'closed_why': reason}, commit=False, ensure=False)
    brain_events.append_ledger(db, 'event-op', {'at': stamp, 'op': 'close', 'event_id': event_id, 'why': reason})
    return 'closed'


def validate_attach(source, target, stages, snapshots, projection):
    for row, count, seen in zip((source, target), stages, snapshots):
        if (row.get('story_pending') or row['memory_id'] != seen['id']
                or row['event_id'] != seen['event_id'] or row.get('story') != seen['event_story']
                or count != seen['stage_count']):
            return 'conflict'
        if projection(row.get('story')) != seen['body']:
            return 'needs_full_revision'
    return None


def repair_duplicates(db):
    """Only a shared memory ID proves two events are duplicates. Recheck locks in the same transaction."""
    groups, moved = {}, 0
    for event in brain_events.read_rows(db, 'events', event_scope='duplicates'):
        groups.setdefault(event['memory_id'], []).append(event)
    for memory_id, group in groups.items():
        if any(_edit_state(db, event) for event in group):
            continue
        keep = max(group, key=lambda item: int(item.get('stage_count') or 0))
        before = {'story': keep.get('story'), 'stage_count': keep.get('stage_count')}
        count = 0
        for other in group:
            if other is keep:
                continue
            count += brain_events.relocate_stages(db, other['event_id'], keep['event_id'])
            brain_events.upsert_event(db, {**other, 'status': 'merged', 'merged_from': keep['event_id']},
                                      commit=False, ensure=False)
        after, _ = _refresh_event(db, keep)
        brain_events.append_ledger(db, 'event-op', {
            'at': datetime.now().astimezone().isoformat(), 'op': 'merge', 'into': keep['event_id'],
            'memory_id': memory_id, 'stages': count, 'before': before, 'after': {'stage_count': after}})
        moved += count
    return moved
