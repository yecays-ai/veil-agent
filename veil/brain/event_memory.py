"""Ticket 407: one event, one memory.

A save is a *stage* of an event, not a memory of its own. Stages commit atomically (pending row ->
event row -> committed row); the event has exactly one stored memory whose body is the complete
searchable story, while every stage/evidence also stays in the local ledger and is readable with
`memory_timeline`. Chat injection remains bounded separately by the request token budget.

Grouping pairs deterministic signals with a model decision over the candidate events and the raw
chat/autonomy/tool evidence; anything uncertain becomes a provisional, recallable event and is
written to the review ledger. It is never forced into an unrelated event.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import uuid
from veil.core.model_settings import request_config
from datetime import datetime, timedelta

from veil.brain.content_safety import contains_secret
from veil.brain import event_grouping, event_recovery, event_regroup
from veil.brain.event_story import EventStory, facts, is_finished, is_retired, reopened, story_edited_after_save
from veil.brain.storage.brain_read import record_time
from veil.brain.storage import brain_events
from veil.brain.storage.brain_authority import ProjectionConflict, ProjectionLocked

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()

def _lock_for(role_id):
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(role_id, threading.RLock())

def _serialized(method):
    """One event write at a time per role: foreground appends, tidy revisions and recovery share it."""
    def wrapper(self, *args, **kwargs):
        with _lock_for(self.cfg.id):
            return method(self, *args, **kwargs)
    return wrapper

DEFAULTS = {
    'enabled': False,
    'evidence_minutes': 30,
    'evidence_items': 8,
    'evidence_chars': 400,
    'summary_chars': 0,          # 0 indexes the whole story; recall_budget still limits chat context
    'stage_chars': 0,            # ticket 421: 0 keeps the whole stage; the real request budget is the limit
    'story_batch_chars': 12000,  # ticket 421: stages are merged into the story in batches this size
    'search_query_chars': 2000,  # the embedding query may be shorter than the stage; grouping sees it all
    'timeline_page': 20,
}

# Phase 4 M3 field contract for `status == 'closed'` (M4 reads this, it does not re-derive it):
#   closed_reason == 'finished'  Peter let a matter that really ended rest (close_event). Story, stages,
#                                evidence and the memory body stay; the memory is NOT archived. Cold: left out
#                                of automatic recall and the opening, still found by breath_search,
#                                memory_read, memory_timeline and the memory page. A new stage or a rewrite by
#                                target_id reopens it (status 'open', closed_* fields dropped).
#   anything else (the older     every stage was moved elsewhere (move_stage). The memory is archived, the
#   'emptied' state)             event is a retired shell: not offered for rewrites, stages or timeline.


class EventMemory(EventStory):
    def __init__(self, memory, settings=None, model=None, sidecar=None, budget=None,
                 cost_category=None, daily_cap=None):
        self.memory = memory
        self.cfg = memory.cfg
        self.store = memory.store
        self.model = model if callable(model) else None
        self.sidecar = sidecar
        self.budget = budget if budget is not None else getattr(memory, 'budget', None)
        self.cost_category = cost_category
        self.daily_cap = daily_cap
        raw = settings if isinstance(settings, dict) else {}
        self.settings = dict(DEFAULTS)
        for key, default in DEFAULTS.items():
            value = raw.get(key, default)
            if type(value) is type(default):
                self.settings[key] = value
        self.settings['enabled'] = bool(raw.get('enabled', True))
        self.locked = None

    @property
    def _db_path(self):
        return self.store.root / self.cfg.id / 'brain.db'

    def _read_events(self, table, event_id=None, **filters):
        from veil.brain.storage.brain_read import BrainRead

        with BrainRead(self._db_path) as reader:
            return brain_events.read_rows(reader.connection, table, event_id, **filters)

    def _read_ledger(self, kind, limit=None, **filters):
        from veil.brain.storage.brain_read import BrainRead

        with BrainRead(self._db_path) as reader:
            return brain_events.read_ledger(reader.connection, kind, limit=limit, **filters)

    def append_ledger(self, kind, row):
        self.memory.brain_authority.write_event_rows(lambda db: brain_events.append_ledger(db, kind, row))

    def _embedder(self):
        try:
            return self.memory.embedder()
        except Exception:
            return None

    def _is_locked(self, memory_id):
        if not memory_id or not callable(self.locked):
            return False
        try:
            return bool(self.locked(memory_id))
        except Exception:
            return True

    def _invalidate_projection(self, memory_id):
        if memory_id:
            try:
                self.memory.record_native_update(memory_id, None)
            except Exception as exc:
                logging.getLogger(__name__).warning('event projection cache update failed (%s)', type(exc).__name__)

    # --- read side -------------------------------------------------------------------------
    def events(self):
        latest = {}
        for row in self._read_events('events'):
            if isinstance(row, dict) and isinstance(row.get('event_id'), str):
                latest[row['event_id']] = row
        return latest

    def _event(self, event_id):
        return next(iter(self._read_events('events', event_id)), None) if event_id else None

    def event_row_for_memory(self, memory_id):
        rows = self._read_events('events', memory_id=memory_id) if memory_id else ()
        return max(rows, key=lambda event: str(event.get('last_at') or ''), default=None)

    def event_for_memory(self, memory_id):
        row = self.event_row_for_memory(memory_id)
        return row['event_id'] if row else None

    def event_map(self, memory_ids):
        from veil.brain.storage.brain_read import BrainRead

        keys = tuple(memory_ids)
        if not keys:
            return {}
        with BrainRead(self._db_path) as reader:
            return dict(reader.connection.execute(
                "SELECT memory_id,event_id FROM events WHERE status IS NOT 'merged' "
                f"AND memory_id IN ({','.join('?' for _ in keys)}) ORDER BY event_id", keys))

    def _stage_rows(self, event_id=None):
        latest = {}
        for row in self._read_events('event-stages', event_id):
            if isinstance(row, dict) and isinstance(row.get('stage_id'), str):
                latest[row['stage_id']] = row
        return latest

    def pending_stages(self):
        return self._read_events('event-stages', stage_scope='unfinished')

    @staticmethod
    def _committed_stages(rows):
        return sorted((row for row in rows if row.get('state') == 'committed'),
                      key=lambda row: str(row.get('at') or row.get('saved_at') or ''))

    def stages(self, event_id=None):
        return self._committed_stages(self._read_events('event-stages', event_id, stage_scope='committed'))

    def _record_snapshot(self, event_id):
        from veil.brain.storage.brain_read import BrainRead

        with BrainRead(self._db_path) as reader:
            reader.connection.execute('BEGIN')
            event = next(iter(brain_events.read_rows(reader.connection, 'events', event_id)), None)
            stages = brain_events.read_rows(reader.connection, 'event-stages', event_id, stage_scope='committed')
            return event, self._committed_stages(stages)

    def _visible(self, event):
        memory_id = event.get('memory_id')
        if not memory_id or not callable(getattr(self.memory, 'refresh_visibility', None)):
            return True
        try:
            return bool(self.memory.refresh_visibility(memory_id))
        except Exception:
            return False

    def _infer_at(self, now):
        """The latest real chat/tool/autonomy row near the save, or None: an unknown date stays unknown."""
        cutoff = now - timedelta(minutes=max(1, self.settings['evidence_minutes']))
        stamps = []
        for path in (f'{self.cfg.id}/chat.jsonl', f'{self.cfg.id}/tools.jsonl',
                     f'{self.cfg.id}/autonomy.jsonl'):
            try:
                rows = self.store.read_tail(path, 20)
            except Exception:
                continue
            for row in rows:
                stamp = record_time(row.get('time'))
                if stamp is not None and cutoff <= stamp <= now:
                    stamps.append(stamp)
        return max(stamps) if stamps else None

    @staticmethod
    def _normalise_source(source):
        """A compact, traceable source range: what it came from and when that material was said or done."""
        if not isinstance(source, dict):
            return None
        kinds = source.get('kinds')
        if not isinstance(kinds, list) or not kinds:
            kind = source.get('kind')
            kinds = [kind] if isinstance(kind, str) and kind else []
        kinds = [str(item) for item in kinds if isinstance(item, str) and item]
        out = {'kind': '+'.join(dict.fromkeys(kinds)) or 'unknown'}
        for key in ('from', 'to'):
            value = source.get(key)
            if isinstance(value, str) and value:
                out[key] = value
        count = source.get('count')
        if type(count) is int and count > 0:
            out['count'] = count
        ids = source.get('message_ids')
        if isinstance(ids, list):
            ids = [item for item in ids if isinstance(item, str) and item]
            if ids:
                out['message_ids'] = ids
        return out

    @classmethod
    def _evidence_source(cls, rows):
        rows = [row for row in rows or [] if isinstance(row, dict)]
        if not rows:
            return None
        stamps = sorted(str(row.get('at')) for row in rows if row.get('at'))
        ids = [str(row.get('message_id')) for row in rows if row.get('message_id')]
        return {'kinds': sorted({str(row.get('kind')) for row in rows if row.get('kind')}),
                'from': stamps[0] if stamps else None, 'to': stamps[-1] if stamps else None,
                'count': len(rows),
                **({'message_ids': list(dict.fromkeys(ids))[:40]} if ids else {})}

    def visible_events(self):
        rows = [row for row in self._read_events('events', event_scope='headers')
                if isinstance(row, dict) and isinstance(row.get('event_id'), str) and not is_retired(row)]
        batch = getattr(self.memory, '_visible_memory_ids', None)
        if callable(batch):
            visible = batch(row['memory_id'] for row in rows if row.get('memory_id'))
            rows = [row for row in rows if not row.get('memory_id') or row['memory_id'] in visible]
        else:
            rows = [row for row in rows if self._visible(row)]
        rows.sort(key=lambda event: str(event.get('last_at') or event.get('last_saved_at') or ''), reverse=True)
        return rows

    # --- write side ------------------------------------------------------------------------
    @staticmethod
    def _locked_story_view(event, reviewed, old_story):
        """Reviewed-story view committed when the target is or just became locked (ticket 453)."""
        view = dict(event)
        view.update({
            'story': old_story or event.get('story') or '',
            'story_source': reviewed['story_source'],
            'story_through': reviewed['story_through'],
            'story_through_id': reviewed['story_through_id'],
            'story_coverage': reviewed['story_coverage'] or [],
            'last_story_at': reviewed['last_story_at'],
            'story_pending': True, 'dirty': True,
            'pending_review': True,
        })
        return view

    def _find_recorded_stage(self, stage_id, source_key):
        rows = self._read_events('event-stages', record_stage=(stage_id, source_key))
        exact = next((row for row in rows if row['stage_id'] == stage_id), None)
        matching = [row for row in rows if source_key and row.get('source_key') == source_key]
        committed = next((row for row in matching if row['state'] == 'committed'), None)
        pending = [row for row in matching
                   if row['state'] == 'pending' and isinstance(row.get('event_id'), str)]
        # A reworded retry reuses the newest journal entry rather than grouping a new stage.
        retry = max(pending, key=lambda row: str(row.get('saved_at') or row.get('at') or ''), default=None)
        if retry is None and exact is not None and exact['state'] == 'pending':
            retry = exact
        return committed or exact, retry

    def _duplicate_stage_receipt(self, existing, event_id, title, interpretation):
        if event_id and existing.get('event_id') != event_id:
            raise ValueError('stage already belongs to another event')
        event = self._event(existing.get('event_id')) or {}
        if interpretation and existing.get('interpretation') != interpretation:
            def apply(db):
                brain_events.upsert_stage(db, {**existing, 'interpretation': ' '.join(interpretation.split())[:300]},
                                          commit=False, ensure=False)
                if event:
                    stages = brain_events.read_rows(db, 'event-stages', event['event_id'], stage_scope='committed')
                    brain_events.upsert_event(db, {**event, 'story_pending': True, 'dirty': True,
                                                  'belief_history': brain_events.belief_history(self._committed_stages(stages))},
                                              commit=False, ensure=False)
            self.memory.brain_authority.write_event_rows(apply)
            if event:
                self.retry_dirty()
        return {'event_id': existing.get('event_id'), 'title': event.get('title') or title,
                'memory_id': event.get('memory_id'), 'updated': True, 'changed': True,
                'locked': False, 'confidence': event.get('confidence'), 'duplicate': True,
                'stage_id': existing['stage_id'], 'source': existing.get('source')}

    def _record_target(self, event_id, pending_reuse, *, title, text, source, stage_id, occurred, saved_at):
        """Resolve grouping or reuse the journaled target before doing any writes."""
        if pending_reuse is not None or event_id:
            if pending_reuse is not None:
                reused_event_id = str(pending_reuse.get('event_id') or '')
                if event_id and event_id != reused_event_id:
                    self._review(reused_event_id, 'retry target differed from the journaled pending stage; '
                                                  'kept the journaled experience to avoid a duplicate')
                event_id = reused_event_id
            seen_event = self._event(event_id) if event_id else None
            if seen_event is not None:
                if is_retired(seen_event) or not self._visible(seen_event):
                    raise ValueError('unknown event')
                event = reopened(seen_event)
                if occurred is not None:
                    event['last_at'] = occurred.isoformat()
            else:
                snapshot = (pending_reuse or {}).get('event_row')
                if not isinstance(snapshot, dict) or not snapshot.get('event_id') or is_retired(snapshot):
                    raise ValueError('unknown event')
                event = dict(snapshot)
            confidence = event.get('confidence') or 0.5
            updated = True
        else:
            probe = {'at': occurred.isoformat() if occurred else None,
                     'saved_at': saved_at.isoformat(),
                     'stage_id': stage_id, 'text': text, 'source': source}
            event, updated, confidence = event_grouping.attach(self, probe, title)
            seen_event = event if updated else None
            if updated:
                event = reopened(event, last_at=probe['at'])
        return event, seen_event, updated, confidence

    @_serialized
    def record(self, text, title, *, why='', at=None, importance=None, pinned=None,
               interpretation='', event_id=None, source=None, source_key=''):
        authority = self.memory.brain_authority
        saved_at = datetime.now().astimezone()
        # When the caller knows when it happened (the tidy batch), use that. Peter's own save during a
        # conversation happened around the latest message, not at whatever time the tidy job runs.
        occurred = record_time(at) or self._infer_at(saved_at)
        order_at = occurred or saved_at
        text = ' '.join((text or '').split())
        if not text:
            raise ValueError('empty stage')
        key = source_key or order_at.strftime('%Y-%m-%d')
        stage_id = 's-' + hashlib.sha1(
            f'{title or ""}|{text}|{key}'.encode('utf-8')).hexdigest()[:16]
        existing, pending_reuse = self._find_recorded_stage(stage_id, source_key)
        if existing is not None and existing['state'] == 'committed':
            return self._duplicate_stage_receipt(existing, event_id, title, interpretation)
        if pending_reuse is not None:
            stage_id = str(pending_reuse.get('stage_id') or stage_id)
        event, seen_event, updated, confidence = self._record_target(
            event_id, pending_reuse, title=title, text=text, source=source,
            stage_id=stage_id, occurred=occurred, saved_at=saved_at)
        limit = self.settings.get('stage_chars') or 0
        stage = {
            'stage_id': stage_id, 'at': occurred.isoformat() if occurred else None,
            'occurred_at': occurred.isoformat() if occurred else None,
            'at_known': bool(occurred), 'saved_at': saved_at.isoformat(),
            'text': text[:limit] if limit > 0 else text,
            'facts': facts(text), 'why': why,
        }
        if source_key:
            stage['source_key'] = source_key
        summary = self._normalise_source(source)
        if summary:
            stage['source'] = summary
        if interpretation:
            stage['interpretation'] = ' '.join(interpretation.split())[:300]
        stage['event_id'] = event['event_id']
        authority.write_event_rows(lambda db: brain_events.journal_stage(
            db, stage, event, supersede=bool(pending_reuse is not None and source_key)))
        old_story = event.get('story')
        memory_id = event.get('memory_id')
        # Capture the committed projection before generating; the bundle rechecks it under lock.
        old_projection = self.memory.content_for(memory_id, refresh=True) if memory_id else None
        def pending_reply(*, locked_state=False, conflict=False):
            reply = {'event_id': event['event_id'], 'title': event.get('title') or title,
                     'memory_id': event.get('memory_id'), 'updated': updated, 'changed': False,
                     'locked': locked_state, 'confidence': confidence, 'pending': True}
            if conflict:
                reply['version_conflict'] = True
            return reply

        current, committed = self._record_snapshot(event['event_id'])
        if current != seen_event:
            return pending_reply(conflict=True)
        collected, explicit_quotes, evidence = self._story_evidence_for_stage(stage)
        story, story_source, through, story_pending = self._write_story(
            committed + [dict(stage, _evidence=evidence)], stage['text'], event)
        projection = self._projection(story)
        story_unchanged = not story_pending and story == old_story and projection == old_projection
        if self._event(event['event_id']) != seen_event:
            return pending_reply(conflict=True)
        if memory_id:
            try:
                locked = bool(callable(self.locked) and self.locked(memory_id))
                locked = locked or self._lan_edited(event)
                if callable(getattr(self.memory, 'refresh_visibility', None)):
                    locked = locked or not self.memory.refresh_visibility(memory_id)
            except Exception:
                return pending_reply()
        else:
            locked = False

        source_seen = self._normalise_source(self._evidence_source(collected))
        if source_seen and not stage.get('source'):
            stage['source'] = source_seen

        reviewed = {key: event.get(key) for key in
                    ('story_source', 'story_through', 'story_through_id', 'story_coverage', 'last_story_at')}
        stages = committed + [stage]
        event.update({
            'last_at': occurred.isoformat() if occurred else event.get('last_at'),
            'last_saved_at': saved_at.isoformat(),
            'stage_count': len(stages),
            'story': story,
            'story_source': story_source,
            'story_through': through or event.get('story_through'),
            'story_through_id': (event.get('story_through_id') if story_pending else stage['stage_id']),
            'story_coverage': ((event.get('story_coverage') or []) if story_pending else
                               [row.get('stage_id') for row in stages
                                if row.get('stage_id')]),
            'story_pending': story_pending,
            'belief_history': brain_events.belief_history(stages),
            'confidence': confidence,
            'dirty': story_pending,
            'last_story_at': (reviewed['last_story_at'] if locked or story_pending
                              else datetime.now().astimezone().isoformat()),
            'revision': int(event.get('revision') or 0) + 1,
        })
        if 'first_at_known' not in event:
            event['first_at_known'] = stage['at_known'] if not updated else event.get('first_at_known', True)
        event['last_at_known'] = stage['at_known']
        ledger_rows = []
        locked_review_row = ('event-review', {
            'at': saved_at.isoformat(), 'event_id': event['event_id'],
            'reason': 'locked event got a new stage; reviewed story waits for unlock'})
        locked_event = self._locked_story_view(event, reviewed, old_story) if memory_id else None
        if locked:
            event = locked_event
            story_pending = True
            ledger_rows.append(locked_review_row)
        if event.get('status') == 'uncertain':
            ledger_rows.append(('event-review', {
                'at': saved_at.isoformat(), 'event_id': event['event_id'],
                'reason': 'low confidence grouping; candidate links kept'}))
        evidence_rows, quote_rows = self._stage_evidence_ledger(
            stage, event['event_id'], collected, explicit_quotes, saved_at)
        ledger_rows.extend(evidence_rows)

        try:
            result = authority.commit_event_bundle(
                event=event, stage={**stage, 'state': 'committed'},
                projection=None if locked or story_unchanged or (story_pending and memory_id) else projection,
                title=title or event.get('title') or 'Event',
                importance=importance, pinned=pinned,
                embedder=None if story_unchanged else self._embedder(), old_story=old_story or '',
                operation_reason='事件故事更新', ledger_rows=ledger_rows,
                quotes=quote_rows,
                seen_projection=old_projection, seen_event=seen_event,
                locked_event=locked_event, locked_ledger_rows=(locked_review_row,) if locked_event is not None and not locked else ())
        except ProjectionConflict:
            # The committed body changed between the read above and the transaction; nothing new
            # was overwritten and the stage stays journaled for recovery.
            return pending_reply(locked_state=locked, conflict=True)
        except Exception:
            return pending_reply(locked_state=locked)
        memory_id = result['memory_id']
        event['memory_id'] = memory_id
        if result.get('locked'):
            # Ticket 453: the lock was taken after the check above; the bundle committed the
            # reviewed-story view instead of the candidate projection.
            locked = True
            story_pending = True
            if locked_event is not None:
                event = dict(locked_event, memory_id=memory_id)
        changed = result['changed'] or locked or story_pending or story_unchanged
        self._invalidate_projection(memory_id)
        return {'event_id': event['event_id'], 'title': event.get('title') or title,
                'memory_id': event.get('memory_id'), 'updated': updated, 'changed': changed,
                'locked': locked, 'confidence': confidence, 'story_pending': story_pending,
                'index_pending': result['index_pending'], 'story_source': story_source,
                'at': stage['at'], 'at_known': stage['at_known'], 'saved_at': stage['saved_at'],
                'source': stage.get('source'), 'stage_id': stage_id}


    @_serialized
    def apply_dream_revision(self, mem, op):
        story = ' '.join(op.get('story', '').split())
        if not mem.get('whole') or not story or contains_secret(story):
            return 'needs_full_revision'
        event, stages = self._record_snapshot(mem['event_id'])
        if (not event or event.get('memory_id') != mem['id'] or event.get('story_pending')
                or event.get('status') not in ('open', 'uncertain') or len(stages) != mem['stage_count']):
            return 'conflict'
        if story == ' '.join(mem['event_story'].split()):
            return 'unchanged'
        status = self.revise(mem['event_id'], story, why=op['reason'], seen=mem['body'],
                             seen_story=mem['event_story'])
        if status == 'write_failed':
            raise RuntimeError('event_revision_write_failed')
        return status

    @_serialized
    def revise(self, event_id, text, title='', seen=None, why='整理', *, merge_sources=None, source=None, seen_story=None, archive_raw=False):
        """Replace the event's narrative without appending it as a new stage (tidy revisions)."""
        event = self._event(event_id)
        if event is None or is_retired(event) or not self._visible(event):
            return 'closed'
        memory_id = event.get('memory_id')
        old_story = event.get('story') or ''
        if seen_story is not None and seen_story != old_story:
            return 'conflict'
        old_projection = None
        if memory_id:
            if self._lan_edited(event) or self._is_locked(memory_id):
                return 'locked'
            old_projection = self.memory.content_for(memory_id, refresh=True)
            if seen is not None and old_projection is not None and old_projection.strip() != str(seen).strip():
                return 'conflict'
        text = ' '.join((text or '').split())
        if not text:
            return 'empty'
        revision_id = 'r-' + uuid.uuid4().hex[:12]
        stamp = datetime.now().astimezone().isoformat()
        projection = self._projection(text)
        explicit_title = title.strip()[:100] if isinstance(title, str) and title.strip() else ''
        authority = self.memory.brain_authority
        updated_event = reopened(event) if is_finished(event) else dict(event)
        updated_event.update({
            'story': text, 'dirty': bool(event.get('story_pending')), 'last_story_at': stamp,
            'story_source': 'tidy', 'revision_id': revision_id,
            'title': (explicit_title or event.get('title') or '')[:100],
        })
        try:
            authority.commit_event_bundle(
                event=updated_event,
                projection=projection if memory_id else None,
                title=explicit_title,
                embedder=self._embedder(),
                old_story=old_story, merge_sources=merge_sources, archive_raw=archive_raw or bool(explicit_title),
                operation_reason='事件故事修订',
                # P6-S2 review: the body checked above may have changed since; re-check inside the
                # transaction so a draft based on the old text can never overwrite a newer save.
                seen_projection=old_projection if memory_id else None, seen_event=event,
                ledger_rows=(
                    ('event-revision', {'state': 'done', 'event_id': event_id,
                                        'revision_id': revision_id, 'at': stamp,
                                        'source': self._normalise_source(source)}),
                    ('event-op', {'at': stamp, 'op': 'revise', 'event_id': event_id,
                                  'why': why, 'before': old_story[:500], 'after': text[:500]}),
                ),
            )
        except ProjectionLocked:
            # Ticket 453: the panel took the lock after the check above; refuse the whole revision.
            return 'locked'
        except ProjectionConflict:
            return 'conflict'
        except Exception:
            return 'write_failed'
        self._invalidate_projection(memory_id)
        return 'revised'


    def _event_model(self, messages, accounting, default):
        from veil.core.facts import disable_thinking_for_story
        cfg = request_config(self.cfg, 'peter', default, ceiling=True)
        options = {'thinking': 'disabled'} if (
            accounting == 'event-story' and disable_thinking_for_story(cfg.provider)
        ) else {}
        return self.budget.request_model(
            cfg, self.model, messages, accounting=accounting, category=self.cost_category or accounting,
            category_daily=self.daily_cap, detail=True, **options)


    # --- story and projection --------------------------------------------------------------


    def _lan_edited(self, event):
        memory_id = event.get('memory_id')
        if not memory_id or self.sidecar is None:
            return False
        return story_edited_after_save(self.sidecar.get(memory_id).get('lan_edited'), event)


    def _review(self, event_id, reason):
        self.append_ledger('event-review', {'at': datetime.now().astimezone().isoformat(),
                                             'event_id': event_id, 'reason': reason})

    # Maintenance and regrouping share the same per-role serialization as normal writes.
    retry_pending = _serialized(event_recovery.retry_pending)
    retry_dirty = _serialized(event_recovery.retry_dirty)
    move_stage = _serialized(event_regroup.move_stage)
    split_event = _serialized(event_regroup.split_event)
    close_event = _serialized(event_regroup.close_event)
    attach_memory = _serialized(event_regroup.attach_memory)
    dream_pass = _serialized(event_recovery.dream_pass)
    auto_correct = _serialized(event_regroup.auto_correct)
