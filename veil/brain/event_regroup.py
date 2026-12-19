"""Correct event membership and lifecycle, without a second memory write path."""
from __future__ import annotations

import hashlib
from datetime import datetime

from veil.brain.event_story import CLOSED_EMPTIED, CLOSED_FINISHED, is_finished, is_retired, reopened, story_edited_after_save
from veil.brain.storage import brain_events, brain_writer
from veil.brain.storage.brain_authority import ProjectionConflict
from veil.brain.storage.brain_read import record_time
from veil.core.agent_types import identity_text


def _refresh_event(service, db, event, *, close_empty=False):
    event = dict(event)
    stages = service._committed_stages(brain_events.read_rows(
        db, 'event-stages', event['event_id'], stage_scope='committed'))
    if not stages and close_empty:
        event.update({'story': '', 'stage_count': 0, 'status': 'closed',
                      'closed_reason': CLOSED_EMPTIED,
                      'belief_history': [], 'dirty': False,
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
    event.update(stage_count=len(stages), story_pending=True, dirty=True,
                 belief_history=brain_events.belief_history(stages))
    brain_events.upsert_event(db, event, commit=False, ensure=False)
    return len(stages), None


def _regroup_stages(service, source, target, stage_ids, audit, *, split=False):
    source_id, target_id = source['event_id'], target['event_id']
    archived_id = None

    def apply(db):
        nonlocal archived_id
        for event_id, seen in ((source_id, source), (target_id, None if split else target)):
            current = next(iter(brain_events.read_rows(db, 'events', event_id)), None)
            if current != seen:
                raise ProjectionConflict('event changed concurrently')
            if seen and (memory_id := seen.get('memory_id')):
                mark = db.execute('SELECT lan_edited FROM sidecar_state WHERE memory_id=?',
                                  (memory_id,)).fetchone()
                if mark and story_edited_after_save(mark[0], seen):
                    raise ProjectionConflict('event was edited by the user')
        if brain_events.relocate_stages(db, source_id, target_id, stage_ids) != len(stage_ids):
            raise ProjectionConflict('selected stage is no longer committed to this event')
        _, archived_id = _refresh_event(service, db, source, close_empty=not split)
        _refresh_event(service, db, reopened(target) if is_finished(target) else target)
        brain_events.append_ledger(db, 'event-op', {
            'at': datetime.now().astimezone().isoformat(), 'from': source_id, 'to': target_id, **audit})

    try:
        if not service.memory.brain_authority.write_event_rows(
                apply, require_unlocked=(source.get('memory_id'), target.get('memory_id'))):
            return False
    except ProjectionConflict:
        return False
    service._invalidate_projection(archived_id)
    if archived_id:
        service.memory.refresh_visibility(archived_id)
    service.retry_dirty()
    return True


def move_stage(service, stage_id, to_event_id, why='纠正归组'):
    stage = next(iter(service._read_events('event-stages', record_stage=(stage_id, ''))), None)
    target = service._event(to_event_id)
    if (not stage or stage.get('state') != 'committed' or not target
            or target.get('status') == 'merged' or not service._visible(target)):
        return False
    source_id = stage['event_id']
    source = service._event(source_id)
    if not source or source_id == to_event_id or not service._visible(source):
        return False
    if service._lan_edited(source) or service._lan_edited(target):
        service._review(source_id, identity_text('{user_name} edited this event; a stage move was blocked', service.cfg))
        return False
    return _regroup_stages(service, source, target, [stage_id], {'op': 'move', 'stage': stage_id, 'why': why})


def split_event(service, event_id, stage_ids, title='', why='纠正归组'):
    event = service._event(event_id)
    if not event or not stage_ids or not service._visible(event) or service._lan_edited(event):
        return None
    stages = {row['stage_id']: row for row in service.stages(event_id)}
    stage_ids = list(dict.fromkeys(stage_ids))
    if not set(stage_ids) < stages.keys():
        return None
    first, last = stages[stage_ids[0]].get('at'), stages[stage_ids[-1]].get('at')
    when = record_time(first) or datetime.now().astimezone()
    new_id = 'e-' + when.strftime('%Y%m%d') + '-' + hashlib.sha1(
        f'{event_id}|{",".join(stage_ids)}'.encode('utf-8')).hexdigest()[:6]
    new_event = {'event_id': new_id, 'title': (title or event.get('title') or 'Event')[:100],
                 'status': 'open', 'first_at': first, 'last_at': last,
                 'stage_count': len(stage_ids), 'dirty': True, 'story': '',
                 'belief_history': [], 'related_to': [event_id]}
    if _regroup_stages(service, event, new_event, stage_ids,
                           {'op': 'split', 'stages': stage_ids, 'why': why}, split=True):
        return new_id
    return None


def close_event(service, event_id, why='', *, if_current=None):
    """Rest a finished matter without deleting it; optionally require the Dream snapshot to be current."""
    event = service._event(event_id)
    if event is None or not service._visible(event):
        return 'unknown'
    if is_finished(event):
        return 'already'
    if is_retired(event):
        return 'retired'
    if if_current is not None and (event.get('status') != 'open' or not if_current()):
        return 'stale'
    memory_id = event.get('memory_id')
    if service._is_locked(memory_id):
        return 'locked'
    if memory_id and service.sidecar is not None and service.sidecar.get(memory_id).get('lan_edited'):
        return 'edited'
    stamp = datetime.now().astimezone().isoformat()
    reason = ' '.join(str(why or '').split())[:200]
    def apply(db):
        brain_events.upsert_event(
            db, {**event, 'status': 'closed', 'closed_reason': CLOSED_FINISHED,
                 'closed_at': stamp, 'closed_why': reason}, commit=False, ensure=False)
        brain_events.append_ledger(db, 'event-op', {
            'at': stamp, 'op': 'close', 'event_id': event_id, 'why': reason})
    service.memory.brain_authority.write_event_rows(apply)
    return 'closed'


def attach_memory(service, memory_id, to_event_id, why='整理：接到旧事件', *, story=None, snapshots=None):
    """Attach a single-stage experience without rebuilding either story from raw stages."""
    source_id = service.event_for_memory(memory_id)
    source, target = service._event(source_id), service._event(to_event_id)
    if not source and service.sidecar is not None and target and (
            service.sidecar.get(memory_id).get('merged_into') == target.get('memory_id')):
        return 'already'
    if not source or not target or is_retired(target) or not service._visible(target):
        return 'unknown'
    if source_id == to_event_id:
        return 'already'
    if is_retired(source) or not service._visible(source) or not target.get('memory_id'):
        return 'unknown'
    if len(service.stages(source_id)) != 1:
        return 'not_single'
    if service._lan_edited(source) or service._lan_edited(target):
        return 'edited'
    if any(service._is_locked(row.get('memory_id')) for row in (source, target)):
        return 'locked'
    if not story or not snapshots:
        return 'needs_full_revision'
    for row, seen in zip((source, target), snapshots):
        if (row.get('story_pending') or row['memory_id'] != seen['id']
                or row['event_id'] != seen['event_id'] or row.get('story') != seen['event_story']
                or len(service.stages(row['event_id'])) != seen['stage_count']):
            return 'conflict'
        if service._projection(row.get('story')) != seen['body']:
            return 'needs_full_revision'
    status = service.revise(to_event_id, story, why=why, seen=snapshots[1]['body'],
                         merge_sources={memory_id: snapshots[0]['body']})
    if status == 'write_failed':
        raise RuntimeError('event_merge_write_failed')
    return 'moved' if status == 'revised' else status


def auto_correct(service):
    """Merge only events that provably share the same stored memory; never guess from topics."""
    by_memory, fixed = {}, 0
    for event in service._read_events('events', event_scope='duplicates'):
        by_memory.setdefault(event['memory_id'], []).append(event)
    for memory_id, group in by_memory.items():
        if len(group) < 2:
            continue
        keep = max(group, key=lambda item: int(item.get('stage_count') or 0))
        before = {'story': keep.get('story'), 'stage_count': keep.get('stage_count')}
        moved = 0
        def apply(db):
            nonlocal moved
            for other in group:
                if other['event_id'] == keep['event_id']:
                    continue
                moved += brain_events.relocate_stages(db, other['event_id'], keep['event_id'])
                other['status'] = 'merged'
                other['merged_from'] = keep['event_id']
                brain_events.upsert_event(db, other, commit=False, ensure=False)
            stage_count, _ = _refresh_event(service, db, keep)
            brain_events.append_ledger(db, 'event-op', {
                'at': datetime.now().astimezone().isoformat(), 'op': 'merge',
                'into': keep['event_id'], 'memory_id': memory_id, 'stages': moved,
                'before': before, 'after': {'stage_count': stage_count}})
        service.memory.brain_authority.write_event_rows(apply)
        fixed += moved
    if fixed:
        service.retry_dirty()
    return fixed
