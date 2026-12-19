"""Replay unfinished event writes and publish recovery results using the existing Brain transactions."""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta

from veil.brain.event_story import is_finished, reopened
from veil.brain.storage import brain_events
from veil.brain.storage.brain_authority import ProjectionConflict, ProjectionLocked
from veil.brain.storage.brain_read import record_time


def retry_pending(service, limit=10):
    authority = service.memory.brain_authority
    fixed = 0
    attempted = 0
    pending = sorted(service.pending_stages(),
                     key=lambda row: str(row.get('saved_at') or row.get('at') or ''))
    chosen, older = {}, []
    for stage in pending:
        source = stage.get('source_key')
        key = ('source', source) if source else ('stage', stage.get('stage_id'))
        if key in chosen:
            older.append(chosen[key]['stage_id'])
        chosen[key] = stage
    if older:
        authority.write_event_rows(lambda db: brain_events.retire_pending(db, older))
    for stage in chosen.values():
        if attempted >= limit:
            break
        snapshot = stage.get('event_row')
        if not isinstance(snapshot, dict):
            continue
        clean = {key: value for key, value in stage.items() if key != 'event_row'}
        event_id = clean.get('event_id')
        current = service._event(event_id)
        seen_event = current
        if current:
            # Never overwrite a newer index with the pending snapshot: keep its memory_id and latest
            # state, fold this stage into the story, and leave the projection for retry_dirty().
            if is_finished(current):
                current = reopened(current)
            event = {**current, 'story_pending': True,
                     'stage_count': len(service.stages(event_id)) + 1,
                     'last_at': max(str(current.get('last_at') or ''), str(clean.get('at') or '')),
                     'dirty': True}
            if not event.get('memory_id') and isinstance(snapshot.get('memory_id'), str):
                event['memory_id'] = snapshot['memory_id']
        else:
            event = {**snapshot, 'story': snapshot.get('story') or clean['text'],
                     'story_pending': True, 'dirty': True, 'stage_count': 1}
        if not event.get('memory_id'):
            try:
                rows = service._read_ledger('event-projection', stage_ids=(clean['stage_id'],))
            except Exception:
                rows = ()
            if projected := next((row['memory_id'] for row in reversed(rows)
                                  if isinstance(row, dict) and row.get('stage_id') and row.get('memory_id')), None):
                event['memory_id'] = projected
        if service._is_locked(event.get('memory_id')):
            # Ticket 456: keep the stage pending for the unlock, but skip it
            # without spending a batch slot so later unlocked stages are not starved.
            continue
        attempted += 1
        # P6-S2 review: a stage whose bundle failed had its evidence and quotes rolled back with
        # that transaction. Recovering it must go through the same bundle path and commit the
        # stage together with its evidence; marking it committed alone would lose the chain.
        collected, explicit_quotes, _ = service._story_evidence_for_stage(clean)
        stamp = record_time(clean.get('saved_at')) or record_time(clean.get('at')) or datetime.now().astimezone()
        ledger_rows, quote_rows = service._stage_evidence_ledger(
            clean, event_id, collected, explicit_quotes, stamp)
        need_projection = not event.get('memory_id')
        try:
            authority.commit_event_bundle(
                event=event, stage={**clean, 'state': 'committed'},
                projection=(service._projection(event['story']) if need_projection else None),
                title=(event.get('title') or 'Event') if need_projection else '',
                importance=event.get('importance'), pinned=event.get('pinned'),
                embedder=service._embedder() if need_projection else None, old_story='',
                operation_reason='待提交阶段恢复',
                ledger_rows=ledger_rows, quotes=quote_rows, abort_on_locked=True,
                seen_event=seen_event)
            fixed += 1
        except Exception:
            continue
    return fixed


def _recover_revisions(service):
    """Finish old metadata only when the legacy write demonstrably reached the memory."""
    from veil.brain.storage.brain_read import BrainRead

    with BrainRead(service._db_path) as reader:
        rows = brain_events.pending_revisions(reader.connection)
    resolved = set()
    for row in rows:
        revision_id = row.get('revision_id')
        if revision_id in resolved:
            continue
        event = service._event(row.get('event_id'))
        if event is None:
            continue
        memory_id = event.get('memory_id')
        story, started = str(row.get('story') or ''), record_time(row.get('at'))
        latest = record_time(event.get('last_story_at'))
        written = service.memory.content_for(memory_id, refresh=True) if memory_id else None
        receipt = {'event_id': event['event_id'], 'revision_id': revision_id,
                   'at': datetime.now().astimezone().isoformat()}
        if (not written or not story or not started or written.strip() != service._projection(story)
                or (latest and latest.astimezone() > started.astimezone())):
            service.append_ledger('event-revision', {**receipt, 'state': 'superseded'})
            resolved.add(revision_id)
            continue
        if service._lan_edited(event):
            continue
        try:
            service.memory.brain_authority.commit_event_bundle(
                event={**event, 'story': story, 'dirty': False, 'last_story_at': row['at']},
                seen_event=event, seen_projection=written, abort_on_locked=True,
                ledger_rows=(('event-revision', {**receipt, 'state': 'done'}),))
        except (ProjectionConflict, ProjectionLocked):
            continue
        resolved.add(revision_id)


def retry_dirty(service, limit=10):
    authority = service.memory.brain_authority
    try:
        _recover_revisions(service)
    except Exception as exc:
        logging.getLogger(__name__).warning('legacy event revision recovery failed (%s)', type(exc).__name__)
    fixed = service.retry_pending(limit)
    if fixed >= limit:
        return fixed
    for event in service._read_events('events', event_scope='dirty'):
        memory_id = event.get('memory_id')
        if service._is_locked(memory_id):
            # Ticket 453: keep the reviewed story and its pending flags for the unlock.
            # Rebuilding here would pay for a story that must not be persisted and would
            # clear `dirty`, so the stage could never be projected after Lan unlocks.
            continue
        try:
            if memory_id and (service._lan_edited(event) or not service.memory.refresh_visibility(memory_id)):
                continue
            seen_event = event
            event = dict(event)
            before = service.memory.content_for(memory_id, refresh=True) if memory_id else None
            old_story = event.get('story') or ''
            story = old_story or service._story(event['event_id'])
            if event.get('story_pending'):
                # Ticket 421: finish the narrative before projecting it; a pending rebuild keeps the
                # previous good story and waits for the next pass instead of writing a partial one.
                stages_now = service.stages(event['event_id'])
                rebuilt, source_name, through, pending = service._write_story(stages_now, story, event)
                if pending:
                    continue
                story = rebuilt
                event.update({'story': story, 'story_source': source_name,
                              'story_through': through, 'story_pending': False,
                              'story_through_id': stages_now[-1].get('stage_id'),
                              'last_story_at': datetime.now().astimezone().isoformat(),
                              'story_coverage': [row.get('stage_id') for row in stages_now
                                                 if row.get('stage_id')],
                              'belief_history': brain_events.belief_history(stages_now)})
            event['dirty'] = bool(event.get('story_pending'))
            event.pop('pending_review', None)
            projection = service._projection(story)
            versions = ()
            if before and before.strip() != projection.strip() and old_story == event.get('story'):
                versions = (('event-version', {'event_id': event['event_id'],
                                               'memory_id': memory_id, 'old_content': before,
                                               'at': datetime.now().astimezone().isoformat()}),)
            result = authority.commit_event_bundle(
                event=event, projection=projection, embedder=service._embedder(),
                old_story=old_story, operation_reason='事件故事重写',
                ledger_rows=versions, seen_projection=before, seen_event=seen_event,
                abort_on_locked=True)
        except Exception:
            continue
        fixed += 1
        service._invalidate_projection(result['memory_id'])
        if fixed >= limit:
            break
    return fixed


def dream_pass(service, why='tick'):
    """Lease recovery work; its result lives in the event report."""
    from veil.brain.storage.brain_read import BrainRead

    check_dupes = why == 'startup'
    with BrainRead(service._db_path) as reader:
        if not brain_events.has_pending_recovery(reader.connection, check_duplicates=check_dupes):
            return 0
        try:
            state = brain_events.read_state(reader.connection, 'event-dream')
        except (ValueError, sqlite3.Error):
            return 0  # An unreadable lease is not an absent lease.
    if not isinstance(state, dict):
        return 0
    now = datetime.now().astimezone()
    lease = record_time(state.get('lease_until'))
    if state.get('status') == 'running' and lease and now < lease:
        return 0
    lease = {'status': 'running', 'lease_until': (now + timedelta(minutes=5)).isoformat()}
    write = service.memory.brain_authority.write_event_rows
    write(lambda db: brain_events.write_state(db, 'event-dream', lease, commit=False))
    try:
        fixed = service.retry_dirty()
        if check_dupes:
            fixed += service.auto_correct()
        outcome = 'succeeded'
        error = ''
    except Exception as exc:
        fixed, outcome, error = 0, 'failed', type(exc).__name__
    end = datetime.now().astimezone()
    write(lambda db: brain_events.write_state(db, 'event-dream', {'status': 'idle'}, commit=False))
    service.append_ledger('event-dream-report', {'at': end.isoformat(), 'why': why, 'outcome': outcome,
                                            'fixed': fixed, 'error': error})
    return fixed
