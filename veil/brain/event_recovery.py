"""Replay unfinished event writes and publish recovery results using the existing Brain transactions."""
from __future__ import annotations

from datetime import datetime, timedelta

from veil.brain.event_story import event_snapshot, is_finished, narrative_fields, reopened, render_stages
from veil.brain import event_regroup
from veil.brain.storage import brain_events
from veil.brain.storage.brain_authority import ProjectionConflict, ProjectionLocked
from veil.brain.storage.brain_read import BrainRead, record_time


class EventRecovery:
    def __init__(self, memory, story, *, locked, edited, embedder):
        self.memory, self.story = memory, story
        self.locked, self.edited = locked, edited
        self.embedder = embedder

    @property
    def authority(self):
        return self.memory.brain_authority

    def retry_pending(self, limit=10, *, errors=None):
        authority = self.authority
        fixed = 0
        attempted = 0
        pending = sorted(self.story.read_events('event-stages', stage_scope='unfinished'),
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
            current, stages = event_snapshot(self.authority.db_path, event_id)
            seen_event = current
            if current:
                # Never overwrite a newer index with the pending snapshot: keep its memory_id and latest
                # state, fold this stage into the story, and leave the projection for retry_dirty().
                if is_finished(current):
                    current = reopened(current)
                event = {**current, **brain_events.stage_summary([*stages, clean]), 'story_pending': True, 'dirty': True}
                if not event.get('memory_id') and isinstance(snapshot.get('memory_id'), str):
                    event['memory_id'] = snapshot['memory_id']
            else:
                event = {**snapshot, 'story': snapshot.get('story') or clean['text'],
                         'story_pending': True, 'dirty': True, **brain_events.stage_summary([clean])}
            if not event.get('memory_id'):
                rows = self.story.read_ledger('event-projection', stage_ids=(clean['stage_id'],))
                if projected := next((row['memory_id'] for row in reversed(rows)
                                      if isinstance(row, dict) and row.get('stage_id') and row.get('memory_id')), None):
                    event['memory_id'] = projected
            if self.locked(event.get('memory_id')):
                # Ticket 456: keep the stage pending for the unlock, but skip it
                # without spending a batch slot so later unlocked stages are not starved.
                continue
            attempted += 1
            # P6-S2 review: a stage whose bundle failed had its evidence and quotes rolled back with
            # that transaction. Recovering it must go through the same bundle path and commit the
            # stage together with its evidence; marking it committed alone would lose the chain.
            collected, explicit_quotes, _ = self.story.stage_evidence(clean)
            stamp = record_time(clean.get('saved_at')) or record_time(clean.get('at')) or datetime.now().astimezone()
            ledger_rows = self.story.evidence_ledger(clean, collected, explicit_quotes, stamp)
            need_projection = not event.get('memory_id')
            try:
                authority.commit_event_bundle(
                    event=event, stage={**clean, 'state': 'committed'},
                    projection=(self.story.projection(event['story']) if need_projection else None),
                    title=(event.get('title') or 'Event') if need_projection else '',
                    importance=event.get('importance'), pinned=event.get('pinned'),
                    embedder=self.embedder() if need_projection else None, old_story='',
                    operation_reason='待提交阶段恢复',
                    ledger_rows=ledger_rows, abort_on_locked=True,
                    seen_event=seen_event)
                fixed += 1
            except (ProjectionLocked, ProjectionConflict):
                continue
            except Exception as exc:
                if errors is None:
                    raise
                errors.append(type(exc).__name__)
                continue
        return fixed


    def _recover_revisions(self):
        """Finish old metadata only when the legacy write demonstrably reached the memory."""
        with BrainRead(self.authority.db_path) as reader:
            rows = brain_events.pending_revisions(reader.connection)
        resolved = set()
        for row in rows:
            revision_id = row.get('revision_id')
            if revision_id in resolved:
                continue
            event = self.story.event(row.get('event_id'))
            if event is None:
                continue
            memory_id = event.get('memory_id')
            story, started = str(row.get('story') or ''), record_time(row.get('at'))
            latest = record_time(event.get('last_story_at'))
            written = self.memory.content_for(memory_id) if memory_id else None
            receipt = {'event_id': event['event_id'], 'revision_id': revision_id,
                       'at': datetime.now().astimezone().isoformat()}
            if (not written or not story or not started or written.strip() != self.story.projection(story)
                    or (latest and latest.astimezone() > started.astimezone())):
                self.authority.write_event_rows(lambda db: brain_events.append_ledger(
                    db, 'event-revision', {**receipt, 'state': 'superseded'}))
                resolved.add(revision_id)
                continue
            if self.edited(event):
                continue
            try:
                self.authority.commit_event_bundle(
                    event={**event, 'story': story, 'dirty': False, 'last_story_at': row['at']},
                    seen_event=event, seen_projection=written, abort_on_locked=True,
                    ledger_rows=(('event-revision', {**receipt, 'state': 'done'}),))
            except (ProjectionConflict, ProjectionLocked):
                continue
            resolved.add(revision_id)


    def retry_dirty(self, limit=10, *, errors=None):
        authority = self.authority
        try:
            self._recover_revisions()
        except Exception as exc:
            if errors is None:
                import logging
                logging.getLogger(__name__).warning('Legacy revision recovery failed: %s', type(exc).__name__)
            else:
                errors.append(type(exc).__name__)
        fixed = self.retry_pending(limit, errors=errors)
        if fixed >= limit:
            return fixed
        for event in self.story.read_events('events', event_scope='dirty'):
            memory_id = event.get('memory_id')
            if self.locked(memory_id):
                # Ticket 453: keep the reviewed story and its pending flags for the unlock.
                # Rebuilding here would pay for a story that must not be persisted and would
                # clear `dirty`, so the stage could never be projected after Lan unlocks.
                continue
            try:
                if memory_id and (self.edited(event) or not self.memory.refresh_visibility(memory_id)):
                    continue
                seen_event = event
                event = dict(event)
                before = self.memory.content_for(memory_id) if memory_id else None
                old_story = event.get('story') or ''
                stages_now = brain_events.ordered_stages(self.story.read_events('event-stages', event['event_id'], stage_scope='committed')) if not old_story or event.get('story_pending') else ()
                story = old_story or render_stages(stages_now)
                if event.get('story_pending'):
                    # Ticket 421: finish the narrative before projecting it; a pending rebuild keeps the
                    # previous good story and waits for the next pass instead of writing a partial one.
                    rebuilt, source_name, pending = self.story.compose(stages_now, story, event)
                    if pending:
                        continue
                    story = rebuilt
                    event.update(narrative_fields(story, source_name, False, stages_now), belief_history=None)
                event['dirty'] = bool(event.get('story_pending'))
                event.pop('pending_review', None)
                projection = self.story.projection(story)
                authority.commit_event_bundle(
                    event=event, projection=projection, embedder=self.embedder(),
                    old_story=old_story, operation_reason='事件故事重写',
                    seen_projection=before, seen_event=seen_event,
                    abort_on_locked=True)
            except (ProjectionLocked, ProjectionConflict):
                continue
            except Exception as exc:
                if errors is None:
                    raise
                errors.append(type(exc).__name__)
                continue
            fixed += 1
            if fixed >= limit:
                break
        return fixed


    def dream_pass(self, why='tick'):
        """Lease recovery work; its result lives in the event report."""
        check_dupes = why == 'startup'
        with BrainRead(self.authority.db_path) as reader:
            if not brain_events.has_pending_recovery(reader.connection, check_duplicates=check_dupes):
                return 0

        write = self.authority.write_event_rows

        def claim(db):
            state = brain_events.read_state(db, 'event-dream')
            if not isinstance(state, dict):
                raise ValueError('unreadable event-dream lease')
            now = datetime.now().astimezone()
            lease = record_time(state.get('lease_until'))
            if state.get('status') == 'running' and lease and now < lease:
                return False
            brain_events.write_state(db, 'event-dream', {
                'status': 'running', 'lease_until': (now + timedelta(minutes=5)).isoformat(),
            })
            return True

        if not write(claim):
            return 0
        errors = []
        fixed = None
        try:
            fixed = self.retry_dirty(errors=errors)
            if check_dupes:
                moved = self.authority.write_event_rows(event_regroup.repair_duplicates)
                fixed += moved
                if moved:
                    self.retry_dirty(errors=errors)
            with BrainRead(self.authority.db_path) as reader:
                pending = brain_events.has_pending_recovery(reader.connection, check_duplicates=check_dupes)
            outcome = ('partial' if fixed else 'pending') if pending else 'succeeded'
        except Exception as exc:
            errors.append(type(exc).__name__)
        if errors:
            outcome = 'partial' if fixed else 'failed'
        report = {'at': datetime.now().astimezone().isoformat(), 'why': why, 'outcome': outcome,
                  'fixed': fixed, 'error': ', '.join(dict.fromkeys(errors))}
        def finish(db):
            brain_events.write_state(db, 'event-dream', {'status': 'idle'})
            brain_events.append_ledger(db, 'event-dream-report', report)
        write(finish)
        return fixed or 0
