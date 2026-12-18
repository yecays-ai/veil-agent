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
import json
import sqlite3
import threading
import uuid
from veil.core.model_settings import request_config
from datetime import datetime, timedelta

from veil import prompts
from veil.brain.content_safety import contains_secret
from veil.brain.json_response import parse_json_object
from veil.brain.event_story import CLOSED_FINISHED, EventStory, facts, is_finished, is_retired, preview
from veil.brain.storage.brain_read import record_time
from veil.brain.storage import brain_events, brain_writer
from veil.brain.storage.brain_authority import ProjectionConflict, ProjectionLocked
from veil.core.agent_types import identity_text

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()
_DREAM_UNREADABLE = object()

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
MIN_MERGE_CONFIDENCE = 0.6

# Phase 4 M3 field contract for `status == 'closed'` (M4 reads this, it does not re-derive it):
#   closed_reason == 'finished'  Peter let a matter that really ended rest (close_event). Story, stages,
#                                evidence and the memory body stay; the memory is NOT archived. Cold: left out
#                                of automatic recall and the opening, still found by breath_search,
#                                memory_read, memory_timeline and the memory page. A new stage or a rewrite by
#                                target_id reopens it (status 'open', closed_* fields dropped).
#   anything else (the older     every stage was moved elsewhere (move_stage). The memory is archived, the
#   'emptied' state)             event is a retired shell: not offered for rewrites, stages or timeline.
CLOSED_EMPTIED = 'emptied'
_CLOSED_FIELDS = ('closed_at', 'closed_reason', 'closed_why')

def story_edited_after_save(edited_at, event):
    edited, saved = record_time(edited_at), record_time(event.get('last_story_at'))
    return bool(edited and (not saved or edited.astimezone() > saved.astimezone()))


def _reopened(event, **fields):
    row = {key: value for key, value in event.items() if key not in _CLOSED_FIELDS}
    row.update(fields)
    row['status'] = 'open'
    return row


def _first_sentence(text, limit=140):
    text = ' '.join((text or '').split())
    if not text:
        return ''
    for index, char in enumerate(text):
        if char in '。！？.!?' and index >= 4:
            return text[:index + 1]
    return text[:limit]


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
        self._last_projection_pending = False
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

    def _save_event_row(self, table, row):
        write = brain_events.upsert_event if table == 'events' else brain_events.upsert_stage
        self.memory.brain_authority.write_event_rows(lambda db: write(db, row, commit=False, ensure=False))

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

    def _sync_projection_cache(self, memory_id, *, created=False, title='', content=''):
        if not memory_id:
            return
        try:
            self.memory.bucket_details_cache.pop(memory_id, None)
            if created and callable(getattr(self.memory, 'record_native', None)):
                self.memory.record_native({'content': content, 'title': title}, f'新建→{memory_id}')
            elif content and callable(getattr(self.memory, 'record_native_update', None)):
                self.memory.record_native_update(memory_id, content)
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

    def event_map(self):
        return {event['memory_id']: event['event_id'] for event in self.events().values()
                if isinstance(event.get('memory_id'), str) and event.get('status') != 'merged'}

    def _stage_rows(self, event_id=None):
        latest = {}
        for row in self._read_events('event-stages', event_id):
            if isinstance(row, dict) and isinstance(row.get('stage_id'), str):
                latest[row['stage_id']] = row
        return latest

    def pending_stages(self):
        return [row for row in self._stage_rows().values()
                if row.get('state') not in ('committed', 'superseded')]

    @staticmethod
    def _committed_stages(rows):
        return sorted((row for row in rows if row.get('state') == 'committed'),
                      key=lambda row: str(row.get('at') or row.get('saved_at') or ''))

    def stages(self, event_id=None):
        return self._committed_stages(self._stage_rows(event_id).values())

    def _record_snapshot(self, event_id):
        from veil.brain.storage.brain_read import BrainRead

        with BrainRead(self._db_path) as reader:
            reader.connection.execute('BEGIN')
            event = next(iter(brain_events.read_rows(reader.connection, 'events', event_id)), None)
            return event, self._committed_stages(brain_events.read_rows(reader.connection, 'event-stages', event_id))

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
        rows = [event for event in self.events().values()
                if not is_retired(event) and self._visible(event)]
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
            self._save_event_row('event-stages', {**existing, 'state': 'committed',
                                                 'interpretation': ' '.join(interpretation.split())[:300]})
            if event:
                event.update(story_pending=True, dirty=True,
                             belief_history=self._belief_history(event['event_id']))
                self._save_event_row('events', event)
                self.retry_dirty()
        return {'event_id': existing.get('event_id'), 'title': event.get('title') or title,
                'memory_id': event.get('memory_id'), 'updated': True, 'changed': True,
                'locked': False, 'confidence': event.get('confidence'), 'duplicate': True}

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
                event = _reopened(seen_event)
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
            event, updated, confidence = self._attach(probe, title)
            seen_event = event if updated else None
            if updated:
                event = _reopened(event, last_at=probe['at'])
        return event, seen_event, updated, confidence

    def _draft_record_story(self, event, stage):
        """Gather evidence and generate the candidate outside the write transaction."""
        collected, explicit_quotes, evidence = self._story_evidence_for_stage(stage)
        draft = self._write_story(
            self.stages(event['event_id']) + [dict(stage, _evidence=evidence)], stage['text'], event)
        return collected, explicit_quotes, draft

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
        collected, explicit_quotes, draft = self._draft_record_story(event, stage)
        story, story_source, through, story_pending = draft
        projection = self._projection(story)
        story_unchanged = not story_pending and story == old_story and projection == old_projection
        def pending_reply(*, locked_state=False, conflict=False):
            reply = {'event_id': event['event_id'], 'title': event.get('title') or title,
                     'memory_id': event.get('memory_id'), 'updated': updated, 'changed': False,
                     'locked': locked_state, 'confidence': confidence, 'pending': True}
            if conflict:
                reply['version_conflict'] = True
            return reply

        current, committed_now = self._record_snapshot(event['event_id'])
        if current != seen_event:
            # Keep the journaled stage for recovery without overwriting the newer version.
            return pending_reply(conflict=True)
        memory_id = event.get('memory_id')
        if memory_id:
            try:
                locked = bool(callable(self.locked) and self.locked(memory_id))
                locked = locked or self._lan_edited(event)
                if callable(getattr(self.memory, 'refresh_visibility', None)):
                    locked = locked or not self.memory.refresh_visibility(memory_id)
            except Exception:
                return pending_reply()
            changed = not locked
        else:
            changed, locked = True, False

        source_seen = self._normalise_source(self._evidence_source(collected))
        if source_seen and not stage.get('source'):
            stage['source'] = source_seen

        reviewed = {key: event.get(key) for key in
                    ('story_source', 'story_through', 'story_through_id', 'story_coverage', 'last_story_at')}
        event.update({
            'memory_id': memory_id or event.get('memory_id'),
            'last_at': occurred.isoformat() if occurred else event.get('last_at'),
            'last_saved_at': saved_at.isoformat(),
            'stage_count': len(committed_now) + 1,
            'story': story,
            'story_source': story_source,
            'story_through': through or event.get('story_through'),
            'story_through_id': (event.get('story_through_id') if story_pending else stage['stage_id']),
            'story_coverage': ((event.get('story_coverage') or []) if story_pending else
                               [row.get('stage_id') for row in committed_now + [stage]
                                if row.get('stage_id')]),
            'story_pending': story_pending,
            'belief_history': brain_events.belief_history(committed_now + [stage]),
            'confidence': confidence,
            'dirty': story_pending or (not changed and not locked),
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
        locked_event = None
        locked_ledger_rows = []
        if locked:
            event = self._locked_story_view(event, reviewed, old_story)
            story_pending = True
            ledger_rows.append(locked_review_row)
        elif memory_id:
            # Ticket 453: the panel can take the lock between the check above and the bundle's write
            # transaction. Keep a reviewed-story view ready so the bundle re-check inside its
            # transaction commits it instead of the candidate story, never touching the locked body.
            locked_event = self._locked_story_view(dict(event), reviewed, old_story)
            locked_ledger_rows = [locked_review_row]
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
                locked_event=locked_event, locked_ledger_rows=locked_ledger_rows)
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
        self._last_projection_pending = result['index_pending']
        confirmed = old_projection if locked or story_pending else projection
        self._sync_projection_cache(
            memory_id, created=old_projection is None,
            title=title or event.get('title') or 'Event', content=confirmed)
        return {'event_id': event['event_id'], 'title': event.get('title') or title,
                'memory_id': event.get('memory_id'), 'updated': updated, 'changed': changed,
                'locked': locked, 'confidence': confidence, 'story_pending': story_pending,
                'index_pending': self._last_projection_pending, 'story_source': story_source,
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
        if self.revise(mem['event_id'], story, why=op['reason'], seen=mem['body'],
                       seen_story=mem['event_story']):
            return 'revised'
        if self.last_revise_status == 'write_failed':
            raise RuntimeError('event_revision_write_failed')
        return self.last_revise_status

    @_serialized
    def revise(self, event_id, text, title='', seen=None, why='整理', *, merge_sources=None, source=None, seen_story=None, archive_raw=False):
        """Replace the event's narrative without appending it as a new stage (tidy revisions)."""
        self.last_revise_status = ''
        event = self._event(event_id)
        if event is None or is_retired(event) or not self._visible(event):
            self.last_revise_status = 'closed'
            return False
        memory_id = event.get('memory_id')
        old_story = event.get('story') or ''
        if seen_story is not None and seen_story != old_story:
            self.last_revise_status = 'conflict'
            return False
        old_projection = None
        if memory_id:
            if self._lan_edited(event) or self._is_locked(memory_id):
                self.last_revise_status = 'locked'
                return False
            old_projection = self.memory.content_for(memory_id, refresh=True)
            if seen is not None and old_projection is not None and old_projection.strip() != str(seen).strip():
                self.last_revise_status = 'conflict'
                return False
        text = ' '.join((text or '').split())
        if not text:
            self.last_revise_status = 'empty'
            return False
        revision_id = 'r-' + uuid.uuid4().hex[:12]
        stamp = datetime.now().astimezone().isoformat()
        projection = self._projection(text)
        explicit_title = title.strip()[:100] if isinstance(title, str) and title.strip() else ''
        authority = self.memory.brain_authority
        updated_event = _reopened(event) if is_finished(event) else dict(event)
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
                                        'revision_id': revision_id, 'story': text, 'at': stamp,
                                        'source': self._normalise_source(source)}),
                    ('event-op', {'at': stamp, 'op': 'revise', 'event_id': event_id,
                                  'why': why, 'before': old_story[:500], 'after': text[:500]}),
                ),
            )
        except ProjectionLocked:
            # Ticket 453: the panel took the lock after the check above; refuse the whole revision.
            self.last_revise_status = 'locked'
            return False
        except ProjectionConflict:
            self.last_revise_status = 'conflict'
            return False
        except Exception:
            self.last_revise_status = 'write_failed'
            return False
        self._sync_projection_cache(memory_id, content=projection)
        self.last_revise_status = 'ok'
        return True

    @_serialized
    def retry_pending(self, limit=10):
        authority = self.memory.brain_authority
        fixed = 0
        attempted = 0
        made = {}
        try:
            for row in self._read_ledger('event-projection'):
                if isinstance(row, dict) and row.get('stage_id') and row.get('memory_id'):
                    made[row['stage_id']] = row['memory_id']
        except Exception:
            made = {}
        pending = sorted(self.pending_stages(),
                         key=lambda row: str(row.get('saved_at') or row.get('at') or ''))
        chosen, older = {}, []
        for stage in pending:
            source = stage.get('source_key')
            key = ('source', source) if source else ('stage', stage.get('stage_id'))
            if key in chosen:
                older.append(chosen[key])
            chosen[key] = stage
        for stage in older:
            # Ticket 421 review: a reworded retry can leave two journal rows for one source entry.
            # Keep the newest wording and retire the old row instead of committing both.
            clean = {key: value for key, value in stage.items() if key != 'event_row'}
            self._save_event_row('event-stages', {**clean, 'state': 'superseded'})
        for stage in chosen.values():
            if attempted >= limit:
                break
            snapshot = stage.get('event_row')
            if not isinstance(snapshot, dict):
                continue
            clean = {key: value for key, value in stage.items() if key != 'event_row'}
            event_id = clean.get('event_id')
            projected = made.get(clean.get('stage_id'))
            current = self._event(event_id)
            seen_event = current
            if current:
                # Never overwrite a newer index with the pending snapshot: keep its memory_id and latest
                # state, fold this stage into the story, and leave the projection for retry_dirty().
                if is_finished(current):
                    current = _reopened(current)
                event = {**current, 'story_pending': True,
                         'stage_count': len(self.stages(event_id)) + 1,
                         'last_at': max(str(current.get('last_at') or ''), str(clean.get('at') or '')),
                         'dirty': True}
                if not event.get('memory_id') and isinstance(snapshot.get('memory_id'), str):
                    event['memory_id'] = snapshot['memory_id']
                if not event.get('memory_id') and projected:
                    event['memory_id'] = projected
            else:
                event = {**snapshot, 'story': snapshot.get('story') or clean['text'],
                         'story_pending': True, 'dirty': True, 'stage_count': 1}
                if not event.get('memory_id') and projected:
                    event['memory_id'] = projected
            if self._is_locked(event.get('memory_id')):
                # Ticket 456: keep the stage pending for the unlock, but skip it
                # without spending a batch slot so later unlocked stages are not starved.
                continue
            attempted += 1
            # P6-S2 review: a stage whose bundle failed had its evidence and quotes rolled back with
            # that transaction. Recovering it must go through the same bundle path and commit the
            # stage together with its evidence; marking it committed alone would lose the chain.
            collected, explicit_quotes, _ = self._story_evidence_for_stage(clean)
            stamp = record_time(clean.get('saved_at')) or record_time(clean.get('at')) or datetime.now().astimezone()
            ledger_rows, quote_rows = self._stage_evidence_ledger(
                clean, event_id, collected, explicit_quotes, stamp)
            need_projection = not event.get('memory_id')
            try:
                authority.commit_event_bundle(
                    event=event, stage={**clean, 'state': 'committed'},
                    projection=(self._projection(event['story']) if need_projection else None),
                    title=(event.get('title') or 'Event') if need_projection else '',
                    importance=event.get('importance'), pinned=event.get('pinned'),
                    embedder=self._embedder() if need_projection else None, old_story='',
                    operation_reason='待提交阶段恢复',
                    ledger_rows=ledger_rows, quotes=quote_rows, abort_on_locked=True,
                    seen_event=seen_event)
                fixed += 1
            except Exception:
                continue
        return fixed

    def _candidate_scores(self, stage, title, events):
        scores = {}
        now = record_time(stage.get('at')) or record_time(stage.get('saved_at')) or datetime.now().astimezone()

        def add(event_id, points, reason):
            row = scores.setdefault(event_id, {'score': 0.0, 'reasons': []})
            row['score'] += points
            row['reasons'].append(reason)

        ids = []
        try:
            # Ticket 421: the whole stage is the query up to the embedding budget; a long development
            # must not be grouped from its opening only. The grouping model still sees the full text.
            query = f'{title}\n{stage["text"]}'
            cap = int(self.settings.get('search_query_chars') or 0)
            if cap > 0:
                query = query[:cap]
            hits = self.memory.call('breath_search', {'query': query, 'max_results': 8}, search_rows=True)
            ids = [hit['id'] for hit in hits]
        except Exception:
            ids = []
        owners = {event['memory_id']: event['event_id'] for event in events.values()
                  if isinstance(event.get('memory_id'), str)}
        for memory_id in ids:
            if memory_id in owners:
                add(owners[memory_id], 4, 'memory search hit')
        recent = sorted(events.values(),
                        key=lambda event: str(event.get('last_at') or event.get('last_saved_at') or ''),
                        reverse=True)
        for event in recent[:5]:
            last = record_time(event.get('last_at'))
            if last is not None and abs((now - last).total_seconds()) <= 3 * 86400:
                add(event['event_id'], 1, 'recent event')
        return scores

    def _event_model(self, messages, accounting, default):
        from veil.core.facts import disable_thinking_for_story
        cfg = request_config(self.cfg, 'peter', default, ceiling=True)
        options = {'thinking': 'disabled'} if (
            accounting == 'event-story' and disable_thinking_for_story(cfg.provider)
        ) else {}
        return self.budget.request_model(
            cfg, self.model, messages, accounting=accounting, category=self.cost_category or accounting,
            category_daily=self.daily_cap, detail=True, **options)

    def _model_choose(self, stage, scores, title, events):
        """One structured decision over the candidate events and the raw evidence. None on any failure."""
        if self.model is None or not scores:
            return None
        ranked = sorted(scores.items(), key=lambda item: item[1]['score'], reverse=True)[:5]
        candidates = []
        for event_id, info in ranked:
            event = events.get(event_id) or {}
            recent = [f"{str(row.get('at'))[:16]} {preview(str(row.get('text') or ''), 800)}"
                      for row in self.stages(event_id)[-2:]]
            # Ticket 421: the existing story is part of the comparison. Deciding from two recent stages
            # alone made different discussions look alike.
            story = preview(str(event.get('story') or self._story(event_id) or ''), 800)
            candidates.append({'event_id': event_id, 'title': event.get('title'),
                               'span': [event.get('first_at'), event.get('last_at')],
                               'story': story, 'recent': recent, 'signals': info['reasons']})
        new_text = str(stage.get('text') or '')
        grouping_text = new_text
        if len(new_text) > 4000:
            # Ticket 421 review: a long stage's ending can be the part that says what it continues.
            # Send head and tail instead of silently dropping everything after the opening.
            head, tail = 2600, 1400
            grouping_text = new_text[:head] + ' …[middle omitted]… ' + new_text[-tail:]
        payload = {'new_stage': {'title': title, 'text': grouping_text,
                                 **({'text_truncated': True, 'full_chars': len(new_text)}
                                    if len(new_text) > 4000 else {}),
                                 'at': stage['at']},
                   'evidence': self._evidence_preview(record_time(stage.get('at')) or record_time(stage.get('saved_at'))
                                                      or datetime.now().astimezone(), stage.get('source')),
                   'candidates': candidates}
        content = json.dumps(payload, ensure_ascii=False)
        while len(content) > 24000 and candidates:
            # Keep the request bounded without cutting the JSON itself.
            candidates = candidates[:-1]
            payload['candidates'] = candidates
            content = json.dumps(payload, ensure_ascii=False)
        if not candidates:
            return None
        messages = [
            {'role': 'system', 'content': prompts.text('memory.event.group')},
            {'role': 'user', 'content': content},
        ]
        try:
            output = self._event_model(messages, 'event-group', 400)[0]
            payload = parse_json_object(output)
        except Exception:
            return None
        if not isinstance(payload, dict) or 'event_id' not in payload:
            return None
        chosen = payload.get('event_id')
        if chosen is not None and chosen not in [item['event_id'] for item in candidates]:
            return None
        try:
            confidence = max(0.0, min(1.0, float(payload.get('confidence'))))
        except (TypeError, ValueError):
            confidence = 0.5
        return {'event_id': chosen, 'confidence': confidence, 'reason': str(payload.get('reason') or '')[:200]}

    def _attach(self, stage, title):
        active = {event['event_id']: event for event in self.visible_events()}
        scores = self._candidate_scores(stage, title, active)
        if not scores:
            status = 'uncertain' if active else 'open'
            return self._new_event(stage, title, [], status), False, 0.4
        ranked = sorted(scores.items(), key=lambda item: item[1]['score'], reverse=True)
        # Similar words/day only produce candidates. The merge itself must be an event-relationship decision;
        # a high score alone never merges (review of #407).
        decision = self._model_choose(stage, scores, title, active) if self.model is not None else None
        if decision is not None and decision['confidence'] >= MIN_MERGE_CONFIDENCE:
            if decision['event_id'] is None:
                # The model saw the candidates and judged this a separate event: create it normally
                # instead of parking it as "uncertain" like a failed model call.
                return self._new_event(stage, title, [], 'open'), False, decision['confidence']
            event = active.get(decision['event_id'])
            if event is None or is_retired(event) or not self._visible(event):
                return self._new_event(stage, title, [], 'uncertain'), False, decision['confidence']
            return event, True, decision['confidence']
        links = [event_id for event_id, _ in ranked[:3]]
        confidence = decision['confidence'] if decision else round(min(0.9, ranked[0][1]['score'] / 8), 2)
        return self._new_event(stage, title, links, 'uncertain'), False, confidence

    def _new_event(self, stage, title, candidate_ids, status):
        when = record_time(stage.get('at')) or record_time(stage.get('saved_at')) or datetime.now().astimezone()
        event_id = 'e-' + when.strftime('%Y%m%d') + '-' + hashlib.sha1(
            f'{stage["stage_id"]}|{title}'.encode('utf-8')).hexdigest()[:6]
        return {'event_id': event_id, 'title': (title or _first_sentence(stage['text'], 60) or 'Event')[:100],
                'status': status, 'first_at': stage['at'], 'last_at': stage['at'],
                'first_saved_at': stage.get('saved_at'), 'last_saved_at': stage.get('saved_at'),
                'stage_count': 0, 'dirty': False,
                'candidate_links': candidate_ids}

    # --- story and projection --------------------------------------------------------------
    def _recover_revisions(self):
        """Finish old metadata only when the legacy write demonstrably reached the memory."""
        rows = self._read_ledger('event-revision')
        resolved = {row.get('revision_id') for row in rows if row.get('state') in ('done', 'superseded')}
        for row in rows:
            revision_id = row.get('revision_id')
            if row.get('state') != 'begin' or revision_id in resolved:
                continue
            event = self.events().get(row.get('event_id'))
            if event is None:
                continue
            memory_id = event.get('memory_id')
            story, started = str(row.get('story') or ''), record_time(row.get('at'))
            latest = record_time(event.get('last_story_at'))
            written = self.memory.content_for(memory_id, refresh=True) if memory_id else None
            receipt = {'event_id': event['event_id'], 'revision_id': revision_id,
                       'at': datetime.now().astimezone().isoformat()}
            if (not written or not story or not started or written.strip() != self._projection(story)
                    or (latest and latest.astimezone() > started.astimezone())):
                self.append_ledger('event-revision', {**receipt, 'state': 'superseded'})
                resolved.add(revision_id)
                continue
            if self._lan_edited(event):
                continue
            try:
                self.memory.brain_authority.commit_event_bundle(
                    event={**event, 'story': story, 'dirty': False, 'last_story_at': row['at']},
                    seen_event=event, seen_projection=written, abort_on_locked=True,
                    ledger_rows=(('event-revision', {**receipt, 'state': 'done'}),))
            except (ProjectionConflict, ProjectionLocked):
                continue
            resolved.add(revision_id)

    @_serialized
    def retry_dirty(self, limit=10):
        authority = self.memory.brain_authority
        try:
            self._recover_revisions()
        except Exception as exc:
            logging.getLogger(__name__).warning('legacy event revision recovery failed (%s)', type(exc).__name__)
        fixed = self.retry_pending(limit)
        for event in list(self.events().values()):
            if not event.get('dirty') or fixed >= limit:
                continue
            memory_id = event.get('memory_id')
            if self._is_locked(memory_id):
                # Ticket 453: keep the reviewed story and its pending flags for the unlock.
                # Rebuilding here would pay for a story that must not be persisted and would
                # clear `dirty`, so the stage could never be projected after Lan unlocks.
                continue
            try:
                if memory_id and (self._lan_edited(event) or not self.memory.refresh_visibility(memory_id)):
                    continue
                seen_event = event
                event = dict(event)
                before = self.memory.content_for(memory_id, refresh=True) if memory_id else None
                old_story = event.get('story') or ''
                story = old_story or self._story(event['event_id'])
                if event.get('story_pending'):
                    # Ticket 421: finish the narrative before projecting it; a pending rebuild keeps the
                    # previous good story and waits for the next pass instead of writing a partial one.
                    rebuilt, source_name, through, pending = self._write_story(
                        self.stages(event['event_id']), story, event)
                    if pending:
                        continue
                    story = rebuilt
                    stages_now = self.stages(event['event_id'])
                    event.update({'story': story, 'story_source': source_name,
                                  'story_through': through, 'story_pending': False,
                                  'story_through_id': stages_now[-1].get('stage_id'),
                                  'last_story_at': datetime.now().astimezone().isoformat(),
                                  'story_coverage': [row.get('stage_id') for row in stages_now
                                                     if row.get('stage_id')],
                                  'belief_history': brain_events.belief_history(stages_now)})
                event['dirty'] = bool(event.get('story_pending'))
                event.pop('pending_review', None)
                projection = self._projection(story)
                versions = ()
                if before and before.strip() != projection.strip() and old_story == event.get('story'):
                    versions = (('event-version', {'event_id': event['event_id'],
                                                   'memory_id': memory_id, 'old_content': before,
                                                   'at': datetime.now().astimezone().isoformat()}),)
                result = authority.commit_event_bundle(
                    event=event, projection=projection, embedder=self._embedder(),
                    old_story=old_story, operation_reason='事件故事重写',
                    ledger_rows=versions, seen_projection=before, seen_event=seen_event,
                    abort_on_locked=True)
            except Exception:
                continue
            fixed += 1
            self._last_projection_pending = result['index_pending']
            self._sync_projection_cache(result['memory_id'], content=projection)
        return fixed

    def _lan_edited(self, event):
        memory_id = event.get('memory_id')
        if not memory_id or self.sidecar is None:
            return False
        return story_edited_after_save(self.sidecar.get(memory_id).get('lan_edited'), event)

    def _refresh_event(self, db, event_id, *, close_empty=False):
        event = next(iter(brain_events.read_rows(db, 'events', event_id)), None)
        if not event:
            return None
        stages = self._committed_stages(brain_events.read_rows(db, 'event-stages', event_id))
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
            return archived_id
        event.update(stage_count=len(stages), story_pending=True, dirty=True,
                     belief_history=brain_events.belief_history(stages))
        brain_events.upsert_event(db, event, commit=False, ensure=False)
        return None

    @_serialized
    def move_stage(self, stage_id, to_event_id, why='纠正归组'):
        stage = next(iter(self._read_events('event-stages', record_stage=(stage_id, ''))), None)
        target = self._event(to_event_id)
        if (not stage or stage.get('state') != 'committed' or not target
                or target.get('status') == 'merged' or not self._visible(target)):
            return False
        source = self._event(stage.get('event_id'))
        if not source or not self._visible(source):
            return False
        source_id = stage.get('event_id')
        if source_id == to_event_id:
            return False
        if any(self._is_locked(row.get('memory_id')) for row in (source, target)):
            return False
        if self._lan_edited(source) or self._lan_edited(target):
            self._review(source_id, identity_text('{user_name} edited this event; a stage move was blocked', self.cfg))
            return False
        archived_id = None
        def apply(db):
            nonlocal archived_id
            if is_finished(target):
                # A new development joins a matter Peter had let rest: it is going on again.
                brain_events.upsert_event(db, _reopened(target), commit=False, ensure=False)
            brain_events.upsert_stage(db, {**stage, 'event_id': to_event_id, 'state': 'committed'},
                                      commit=False, ensure=False)
            archived_id = self._refresh_event(db, source_id, close_empty=True)
            self._refresh_event(db, to_event_id)
            brain_events.append_ledger(db, 'event-op', {
                'at': datetime.now().astimezone().isoformat(), 'op': 'move',
                'stage': stage_id, 'from': source_id, 'to': to_event_id, 'why': why})
        if not self.memory.brain_authority.write_event_rows(
                apply, require_unlocked=(source.get('memory_id'), target.get('memory_id'))):
            return False
        if archived_id:
            self.memory.bucket_details_cache.pop(archived_id, None)
            if callable(getattr(self.memory, 'refresh_visibility', None)):
                self.memory.refresh_visibility(archived_id)
        self.retry_dirty()
        return True

    @_serialized
    def split_event(self, event_id, stage_ids, title='', why='纠正归组'):
        event = self._event(event_id)
        if (not event or not stage_ids or not self._visible(event) or self._lan_edited(event)
                or self._is_locked(event.get('memory_id'))):
            return None
        stages = self._stage_rows(event_id)
        chosen = [stages.get(stage_id) for stage_id in stage_ids]
        chosen = [stage for stage in chosen if stage and stage.get('event_id') == event_id]
        if not chosen or len(chosen) == len(self.stages(event_id)):
            return None
        when = record_time(chosen[0].get('at')) or datetime.now().astimezone()
        new_id = 'e-' + when.strftime('%Y%m%d') + '-' + hashlib.sha1(
            f'{event_id}|{",".join(stage_ids)}'.encode('utf-8')).hexdigest()[:6]
        new_event = {'event_id': new_id, 'title': (title or event.get('title') or 'Event')[:100],
                     'status': 'open', 'first_at': chosen[0].get('at'), 'last_at': chosen[-1].get('at'),
                     'stage_count': len(chosen), 'dirty': True, 'story': '',
                     'belief_history': [], 'related_to': [event_id]}
        def apply(db):
            brain_events.upsert_event(db, new_event, commit=False, ensure=False)
            for stage in chosen:
                brain_events.upsert_stage(db, {**stage, 'event_id': new_id, 'state': 'committed'},
                                          commit=False, ensure=False)
            self._refresh_event(db, event_id)
            self._refresh_event(db, new_id)
            brain_events.append_ledger(db, 'event-op', {
                'at': datetime.now().astimezone().isoformat(), 'op': 'split',
                'from': event_id, 'to': new_id,
                'stages': list(stage_ids), 'why': why})
        self.memory.brain_authority.write_event_rows(apply)
        self.retry_dirty()
        return new_id

    @_serialized
    def close_event(self, event_id, why='', *, if_current=None):
        """Rest a finished matter without deleting it; optionally require the Dream snapshot to be current."""
        event = self._event(event_id)
        if event is None or not self._visible(event):
            return 'unknown'
        if is_finished(event):
            return 'already'
        if is_retired(event):
            return 'retired'
        if if_current is not None and (event.get('status') != 'open' or not if_current()):
            return 'stale'
        memory_id = event.get('memory_id')
        if self._is_locked(memory_id):
            return 'locked'
        if memory_id and self.sidecar is not None and self.sidecar.get(memory_id).get('lan_edited'):
            return 'edited'
        stamp = datetime.now().astimezone().isoformat()
        reason = ' '.join(str(why or '').split())[:200]
        def apply(db):
            brain_events.upsert_event(
                db, {**event, 'status': 'closed', 'closed_reason': CLOSED_FINISHED,
                     'closed_at': stamp, 'closed_why': reason}, commit=False, ensure=False)
            brain_events.append_ledger(db, 'event-op', {
                'at': stamp, 'op': 'close', 'event_id': event_id, 'why': reason})
        self.memory.brain_authority.write_event_rows(apply)
        return 'closed'

    @_serialized
    def attach_memory(self, memory_id, to_event_id, why='整理：接到旧事件', *, story=None, snapshots=None):
        """Attach a single-stage experience without rebuilding either story from raw stages."""
        source_id = self.event_for_memory(memory_id)
        rows = self.events()
        source, target = rows.get(source_id), rows.get(to_event_id)
        if not source and self.sidecar is not None and target and (
                self.sidecar.get(memory_id).get('merged_into') == target.get('memory_id')):
            return 'already'
        if not source or not target or is_retired(target) or not self._visible(target):
            return 'unknown'
        if source_id == to_event_id:
            return 'already'
        if is_retired(source) or not self._visible(source) or not target.get('memory_id'):
            return 'unknown'
        if len(self.stages(source_id)) != 1:
            return 'not_single'
        if self._lan_edited(source) or self._lan_edited(target):
            return 'edited'
        if any(self._is_locked(row.get('memory_id')) for row in (source, target)):
            return 'locked'
        if not story or not snapshots:
            return 'needs_full_revision'
        for row, seen in zip((source, target), snapshots):
            if (row.get('story_pending') or row['memory_id'] != seen['id']
                    or row['event_id'] != seen['event_id'] or row.get('story') != seen['event_story']
                    or len(self.stages(row['event_id'])) != seen['stage_count']):
                return 'conflict'
            if self._projection(row.get('story')) != seen['body']:
                return 'needs_full_revision'
        if self.revise(to_event_id, story, why=why, seen=snapshots[1]['body'],
                       merge_sources={memory_id: snapshots[0]['body']}):
            return 'moved'
        if self.last_revise_status == 'write_failed':
            raise RuntimeError('event_merge_write_failed')
        return self.last_revise_status

    @_serialized
    def dream_pass(self, why='tick'):
        """agent-memory style claim/lease/watermark around recovery, so two ticks never run together."""
        from veil.brain.storage.brain_events import has_pending_recovery
        self.memory.brain_authority._retry_pending(memory=self.memory)
        check_dupes = why == 'startup'
        if not has_pending_recovery(self.pending_stages(), self.events(), lambda: self._read_ledger('event-revision'), check_duplicates=check_dupes):
            return 0
        now = datetime.now().astimezone()
        state = self._dream_state()
        if state is _DREAM_UNREADABLE:
            return 0  # A failed read cannot prove there is no lease; skip this tick.
        lease = record_time(state.get('lease_until'))
        if state.get('status') == 'running' and lease and now < lease:
            return 0
        state.update({'status': 'running', 'lease_until': (now + timedelta(minutes=5)).isoformat(),
                      'attempt': int(state.get('attempt') or 0) + 1, 'started_at': now.isoformat()})
        self.memory.brain_authority.write_event_rows(lambda db: brain_events.write_state(db, 'event-dream', state, commit=False))
        try:
            fixed = self.retry_dirty()
            if check_dupes:
                fixed += self.auto_correct()
            outcome = 'succeeded'
            error = ''
        except Exception as exc:
            fixed, outcome, error = 0, 'failed', type(exc).__name__
        end = datetime.now().astimezone()
        state.update({'status': 'idle', 'lease_until': None, 'last_run_at': end.isoformat(),
                      'last_outcome': outcome, 'last_fixed': fixed, 'last_error': error,
                      'covered_through': str((max((event.get('last_at') or '' for event in self.events().values()),
                                                   default='')))})
        self.memory.brain_authority.write_event_rows(lambda db: brain_events.write_state(db, 'event-dream', state, commit=False))
        self.append_ledger('event-dream-report', {'at': end.isoformat(), 'why': why, 'outcome': outcome,
                                        'fixed': fixed, 'error': error})
        return fixed

    def _dream_state(self):
        from veil.brain.storage.brain_read import BrainRead

        try:
            with BrainRead(self._db_path) as reader:
                state = brain_events.read_state(reader.connection, 'event-dream')
            return state if isinstance(state, dict) else _DREAM_UNREADABLE
        except (OSError, ValueError, sqlite3.Error):
            return _DREAM_UNREADABLE

    @_serialized
    def auto_correct(self):
        """Merge only events that provably share the same stored memory; never guess from topics."""
        by_memory, fixed = {}, 0
        for event in self.events().values():
            if event.get('status') == 'merged':
                continue
            if isinstance(event.get('memory_id'), str):
                by_memory.setdefault(event['memory_id'], []).append(event)
        for memory_id, group in by_memory.items():
            if len(group) < 2:
                continue
            keep = max(group, key=lambda item: int(item.get('stage_count') or 0))
            before = {'story': keep.get('story'), 'stage_count': keep.get('stage_count')}
            moved = [0]
            def apply(db, keep=keep, group=group, memory_id=memory_id, before=before, moved=moved):
                for other in group:
                    if other['event_id'] == keep['event_id']:
                        continue
                    for stage in self._committed_stages(
                            brain_events.read_rows(db, 'event-stages', other['event_id'])):
                        brain_events.upsert_stage(db, {**stage, 'event_id': keep['event_id'],
                                                       'state': 'committed'}, commit=False, ensure=False)
                        moved[0] += 1
                    other['status'] = 'merged'
                    other['merged_from'] = keep['event_id']
                    brain_events.upsert_event(db, other, commit=False, ensure=False)
                kept_stages = self._committed_stages(
                    brain_events.read_rows(db, 'event-stages', keep['event_id']))
                keep.update(stage_count=len(kept_stages), story_pending=True, dirty=True)
                brain_events.upsert_event(db, keep, commit=False, ensure=False)
                brain_events.append_ledger(db, 'event-op', {
                    'at': datetime.now().astimezone().isoformat(), 'op': 'merge',
                    'into': keep['event_id'], 'memory_id': memory_id, 'stages': moved[0],
                    'before': before, 'after': {'stage_count': keep['stage_count']}})
            self.memory.brain_authority.write_event_rows(apply)
            fixed += moved[0]
        if fixed:
            self.retry_dirty()
        return fixed

    def _review(self, event_id, reason):
        self.append_ledger('event-review', {'at': datetime.now().astimezone().isoformat(),
                                             'event_id': event_id, 'reason': reason})
