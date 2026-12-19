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
import threading
import logging
import sqlite3
import uuid
from veil.core.model_settings import request_config
from veil.core.agent_types import UserError
from datetime import datetime, timedelta

from veil.brain.content_safety import contains_secret
from veil.brain import event_grouping, event_recovery, event_regroup
from veil.brain.event_story import EventStory, event_snapshot, facts, is_finished, is_retired, narrative_fields, reopened, story_edited_after_save
from veil.brain.storage.brain_read import BrainRead, record_time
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


class EventMemory:
    def __init__(self, memory, settings=None, model=None, sidecar=None, budget=None,
                 cost_category=None, daily_cap=None):
        self.memory = memory
        self.cfg = memory.cfg
        self.store = memory.store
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
        self.story = EventStory(self.cfg, self.store, self.settings, self._db_path,
                                self._visible, model if callable(model) else None, self._event_model)
        self.recovery = event_recovery.EventRecovery(
            memory, self.story, locked=self._is_locked, edited=self._lan_edited,
            embedder=self._embedder)



    @property
    def model(self):
        return self.story.model

    @model.setter
    def model(self, value):
        self.story.model = value

    @property
    def _db_path(self):
        return self.store.root / self.cfg.id / 'brain.db'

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

    # --- read side -------------------------------------------------------------------------
    def events(self):
        return {row['event_id']: row for row in self.story.read_events('events')}

    def _event(self, event_id):
        return self.story.event(event_id) if event_id else None

    def event_row_for_memory(self, memory_id):
        # A closed target is different from an ordinary card: never let Dream rewrite it as one.
        return self._event(self.event_map((memory_id,), include_retired=True).get(memory_id))

    def event_for_memory(self, memory_id):
        return self.event_map((memory_id,)).get(memory_id) if memory_id else None

    def event_map(self, memory_ids, *, include_retired=False):
        from veil.brain.storage.brain_read import linked_events
        with BrainRead(self._db_path) as reader:
            return {mid: eid for mid, (eid, _) in linked_events(reader.connection, memory_ids, include_retired=include_retired).items()}

    def detail(self, event_id):
        return self.story.detail(event_id)

    def timeline(self, event_id, offset=0, limit=None):
        return self.story.timeline(event_id, offset, limit)

    def projection(self, story):
        return self.story.projection(story)

    def pending_stages(self):
        return self.story.read_events('event-stages', stage_scope='unfinished')

    def stages(self, event_id=None):
        return brain_events.ordered_stages(self.story.read_events('event-stages', event_id, stage_scope='committed'))

    def _group(self, stage, title):
        events = self.visible_events()
        ranked = []
        if events:  # No candidate exists; even the first save used to buy a search embedding.
            query = f'{title}\n{stage["text"]}'
            cap = self.settings['search_query_chars']
            try:
                hits = self.memory.call('breath_search', {'query': query[:cap] if cap > 0 else query,
                                                         'max_results': 8}, search_rows=True)
            except Exception:
                hits = []
            ranked = event_grouping.rank(stage, events, hits)
        if not ranked:
            return event_grouping.new_event(stage, title, [], 'uncertain' if events else 'open'), False, 0.4
        decision = None
        if self.model is not None:
            rows, candidates = event_grouping.candidates(self._db_path, ranked[:5])
            evidence = self.story.evidence_preview(record_time(stage['at']) or record_time(stage['saved_at']), stage.get('source'))
            decision = event_grouping.decide(stage, title, candidates, evidence, self._event_model)
        if decision and decision['confidence'] >= event_grouping.MIN_MERGE_CONFIDENCE:
            chosen = decision['event_id']
            if chosen and self._visible(rows[chosen]):
                return rows[chosen], True, decision['confidence']
            status = 'uncertain' if chosen else 'open'
            return event_grouping.new_event(stage, title, [], status), False, decision['confidence']
        links = [key for key, _ in ranked[:3]]
        confidence = decision['confidence'] if decision else round(min(0.9, ranked[0][1][0] / 8), 2)
        return event_grouping.new_event(stage, title, links, 'uncertain'), False, confidence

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
        rows = [row for row in self.story.read_events('events', event_scope='headers')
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
    def _find_recorded_stage(self, stage_id, source_key):
        rows = self.story.read_events('event-stages', record_stage=(stage_id, source_key))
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
                    brain_events.upsert_event(db, {**event, 'story_pending': True, 'dirty': True, 'belief_history': None},
                                              commit=False, ensure=False)
            self.memory.brain_authority.write_event_rows(apply)
            if event:
                self._rebuild_after_event_edit()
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
            event, updated, confidence = self._group(probe, title)
            seen_event = event if updated else None
            if updated:
                event = reopened(event, last_at=probe['at'])
        return event, seen_event, updated, confidence

    @_serialized
    def record(self, text, title, *, why='', at=None, importance=None, pinned=None,
               interpretation='', event_id=None, source=None, source_key='', resume_batch=False):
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
            if resume_batch and source_key and source_key == existing.get('source_key'):
                return self._duplicate_stage_receipt(existing, None, title, '')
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
        old_projection = self.memory.content_for(memory_id) if memory_id else None
        def pending_reply(*, locked_state=False, conflict=False):
            reply = {'event_id': event['event_id'], 'title': event.get('title') or title,
                     'memory_id': event.get('memory_id'), 'updated': updated, 'changed': False,
                     'locked': locked_state, 'confidence': confidence, 'pending': True}
            if conflict:
                reply['version_conflict'] = True
            return reply

        current, committed = event_snapshot(self._db_path, event['event_id'])
        if current != seen_event:
            return pending_reply(conflict=True)
        collected, direct, evidence = self.story.stage_evidence(stage)
        locked = bool(memory_id and (self._is_locked(memory_id) or self._lan_edited(event)
                                     or not self._visible(event)))
        if locked:
            story, story_source, story_pending = old_story, event.get('story_source'), True
        else:
            story, story_source, story_pending = self.story.compose(
                committed + [dict(stage, _evidence=evidence)], stage['text'], event)
        projection = self.projection(story)
        story_unchanged = not story_pending and story == old_story and projection == old_projection

        source_seen = self._normalise_source(self._evidence_source(collected))
        if source_seen and not stage.get('source'):
            stage['source'] = source_seen

        stages = committed + [stage]
        event.update({
            **brain_events.stage_summary(stages),
            **narrative_fields(story, story_source, story_pending, stages),
            'last_saved_at': saved_at.isoformat(), 'confidence': confidence,
            'revision': int(event.get('revision') or 0) + 1,
        })
        ledger_rows = []
        if event.get('status') == 'uncertain':
            ledger_rows.append(('event-review', {
                'at': saved_at.isoformat(), 'event_id': event['event_id'],
                'reason': 'low confidence grouping; candidate links kept'}))
        ledger_rows.extend(self.story.evidence_ledger(stage, collected, direct, saved_at))

        try:
            result = authority.commit_event_bundle(
                event=event, stage={**stage, 'state': 'committed'},
                projection=None if locked or story_unchanged or (story_pending and memory_id) else projection,
                title=title or event.get('title') or 'Event',
                importance=importance, pinned=pinned,
                embedder=None if story_unchanged else self._embedder(), old_story=old_story or '',
                operation_reason='事件故事更新', ledger_rows=ledger_rows,
                seen_projection=old_projection, seen_event=seen_event,
                defer_story=locked, allow_locked_stage=True)
        except ProjectionConflict:
            # The committed body changed between the read above and the transaction; nothing new
            # was overwritten and the stage stays journaled for recovery.
            return pending_reply(locked_state=locked, conflict=True)
        except Exception:
            return pending_reply(locked_state=locked)
        event = result['event']
        locked = result['locked']
        story_pending = bool(event.get('story_pending'))
        changed = result['changed'] or locked or story_pending or story_unchanged
        return {'event_id': event['event_id'], 'title': event.get('title') or title,
                'memory_id': event.get('memory_id'), 'updated': updated, 'changed': changed,
                'locked': locked, 'confidence': confidence, 'story_pending': story_pending,
                'index_pending': result['index_pending'], 'story_source': event.get('story_source'),
                'at': stage['at'], 'at_known': stage['at_known'], 'saved_at': stage['saved_at'],
                'source': stage.get('source'), 'stage_id': stage_id}


    @_serialized
    def apply_dream_revision(self, mem, op):
        story = ' '.join(op.get('story', '').split())
        if not mem.get('whole') or not story or contains_secret(story):
            return 'needs_full_revision'
        event, stages = event_snapshot(self._db_path, mem['event_id'])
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
    def revise(self, event_id, text, title='', seen=None, why='整理', *, merge_sources=None, source=None, seen_story=None, archive_raw=False, source_key=''):
        """Replace the event's narrative without appending it as a new stage (tidy revisions)."""
        if self.revision_recorded(source_key):
            return 'revised'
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
            old_projection = self.memory.content_for(memory_id)
            if seen is not None and old_projection is not None and old_projection.strip() != str(seen).strip():
                return 'conflict'
        text = ' '.join((text or '').split())
        if not text:
            return 'empty'
        revision_id = 'r-' + uuid.uuid4().hex[:12]
        stamp = datetime.now().astimezone().isoformat()
        projection = self.projection(text)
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
                                        **({'source_key': source_key} if source_key else {}),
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
        return 'revised'


    def revision_recorded(self, source_key):
        if not source_key:
            return False
        with BrainRead(self._db_path) as reader:
            return brain_events.revision_recorded(reader.connection, source_key)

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
    @_serialized
    def retry_pending(self, limit=10):
        return self.recovery.retry_pending(limit)

    @_serialized
    def retry_dirty(self, limit=10):
        return self.recovery.retry_dirty(limit)

    def _rebuild_after_event_edit(self):
        # The user edit already committed; the Dream report owns the separate rebuild outcome.
        try:
            self.recovery.dream_pass('event-edit')
        except (OSError, sqlite3.Error, UserError, ValueError) as exc:
            logging.getLogger(__name__).warning('Deferred event rebuild could not run (%s)', type(exc).__name__)

    @_serialized
    def _regroup(self, stage_ids, why, **destination):
        target, archived = self.memory.brain_authority.write_event_rows(
            lambda db: event_regroup.regroup(db, stage_ids, why, **destination))
        if archived:
            self.memory.refresh_visibility(archived)
        if target:
            self._rebuild_after_event_edit()
        return target

    def move_stage(self, stage_id, to_event_id, why='纠正归组'):
        return bool(to_event_id and self._regroup([stage_id], why, target_id=to_event_id))

    def split_event(self, event_id, stage_ids, title='', why='纠正归组'):
        return self._regroup(stage_ids, why, source_id=event_id, title=title) if event_id else None

    @_serialized
    def close_event(self, event_id, why='', *, if_current=None):
        return self.memory.brain_authority.write_event_rows(
            lambda db: event_regroup.close_event(db, event_id, why, if_current))

    @_serialized
    def dream_pass(self, why='tick'):
        return self.recovery.dream_pass(why)

    @_serialized
    def attach_memory(self, memory_id, to_event_id, why='整理：接到旧事件', *, story=None, snapshots=None):
        source = self._event(self.event_for_memory(memory_id))
        target = self._event(to_event_id)
        if not target or is_retired(target) or not self._visible(target) or not target.get('memory_id'):
            return 'unknown'
        if not source:
            merged = self.sidecar and self.sidecar.get(memory_id).get('merged_into')
            return 'already' if merged == target['memory_id'] else 'unknown'
        if source['event_id'] == to_event_id:
            return 'already'
        if is_retired(source) or not self._visible(source):
            return 'unknown'
        if any(self._lan_edited(row) for row in (source, target)):
            return 'edited'
        if any(self._is_locked(row.get('memory_id')) for row in (source, target)):
            return 'locked'
        source_count = len(self.stages(source['event_id']))
        if source_count != 1:
            return 'not_single'
        if not story or not snapshots:
            return 'needs_full_revision'
        counts = (source_count, len(self.stages(to_event_id)))
        validation = event_regroup.validate_attach(source, target, counts, snapshots, self.projection)
        if validation:
            return validation
        status = self.revise(to_event_id, story, why=why, seen=snapshots[1]['body'],
                             seen_story=snapshots[1]['event_story'],
                             merge_sources={memory_id: snapshots[0]['body']})
        if status == 'write_failed':
            raise RuntimeError('event_merge_write_failed')
        return 'moved' if status == 'revised' else status
