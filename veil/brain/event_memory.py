"""Ticket 407: one event, one memory — recording, grouping, regrouping, and revision.

A save is a *stage* of an event, not a memory of its own. Stages commit atomically (pending ->
event -> committed); each event owns one stored memory whose body is the searchable story, while
stages and evidence stay in the local ledger for `memory_timeline`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta

from veil import prompts
from veil.brain.event_changes import close_event_tx, edit_state, regroup_stages, validate_attach
from veil.brain.content_safety import contains_secret
from veil.brain.event_story import (
    EventRecovery, EventStory, event_snapshot, facts, narrative_fields, preview, render_stages,
)
from veil.brain.learned_evidence import LearnedEvidence, chat_unchanged_since, current_chat_evidence
from veil.brain.recent_experiences import chat_source_guard, chat_source_version, visible_chat
from veil.brain.storage import brain_events, brain_read, brain_writer
from veil.brain.storage.brain_authority import ProjectionConflict, ProjectionLocked
from veil.brain.storage.brain_read import BrainRead, linked_events
from veil.brain.storage.primitives import (
    event_clock_time, is_finished, is_retired, normalize_paragraphs, parse_json_object,
    record_time, reopened, story_edited_after_save,
)
from veil.core.agent_types import UserError
from veil.core.facts import disable_thinking_for_story
from veil.core.model_settings import request_config

_LOCKS, _LOCKS_GUARD = {}, threading.Lock()
MIN_MERGE_CONFIDENCE = 0.6
DEFAULTS = {
    'evidence_minutes': 30, 'evidence_items': 8, 'evidence_chars': 400,
    'summary_chars': 0, 'stage_chars': 0, 'story_batch_chars': 12000,
    'search_query_chars': 2000, 'timeline_page': 20,
}


def _lock_for(role_id):
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(role_id, threading.RLock())


def _serialized(method):
    def wrapper(self, *args, **kwargs):
        with _lock_for(self.cfg.id):
            return method(self, *args, **kwargs)
    return wrapper


def _first_sentence(text, limit=140):
    text = ' '.join((text or '').split())
    for idx, ch in enumerate(text):
        if ch in '。！？.!?' and idx >= 4:
            return text[:idx + 1]
    return text[:limit]


def _rank_candidates(stage, events, hits):
    owners, scores = {e.get('memory_id'): e['event_id'] for e in events}, {}
    for hit in hits:
        if owner := owners.get(hit['id']):
            score, reasons = scores.get(owner, (0, []))
            scores[owner] = score + 4, [*reasons, 'memory search hit']
    now = event_clock_time(stage['at']) or event_clock_time(stage['saved_at'])
    for ev in events[:5]:
        if (last := event_clock_time(ev.get('last_at'))) and abs((now - last).total_seconds()) <= 3 * 86400:
            key = ev['event_id']
            score, reasons = scores.get(key, (0, []))
            scores[key] = score + 1, [*reasons, 'recent event']
    return sorted(scores.items(), key=lambda p: p[1][0], reverse=True)


def _load_candidates(db_path, ranked):
    ids, candidates = [k for k, _ in ranked], []
    with BrainRead(db_path) as reader:
        db = reader.connection
        db.execute('BEGIN')
        rows = {r['event_id']: r for r in brain_events.read_rows(db, 'events', event_ids=ids)}
        for key, (_, signals) in ranked:
            row = rows.get(key)
            if not row or is_retired(row):
                continue
            recent = db.execute(
                "SELECT at,text FROM event_stages WHERE event_id=? AND state='committed' "
                "ORDER BY julianday(COALESCE(at,json_extract(payload_json,'$.saved_at'))) DESC,"
                "ord DESC,stage_id DESC LIMIT 2", (key,)).fetchall()
            story = row.get('story') or render_stages(brain_events.ordered_stages(
                brain_events.read_rows(db, 'event-stages', key, stage_scope='committed')))
            candidates.append({
                'event_id': key, 'title': row.get('title'), 'signals': signals,
                'span': [row.get('first_at'), row.get('last_at')], 'story': preview(story, 800),
                'recent': [f'{str(at)[:16]} {preview(t or "", 800)}' for at, t in reversed(recent)],
            })
    return rows, candidates


def _decide_group(stage, title, candidates, evidence, model):
    new_text = str(stage.get('text') or '')
    grouping_text = new_text[:2600] + ' …[middle omitted]… ' + new_text[-1400:] if len(new_text) > 4000 else new_text
    payload = {'new_stage': {'title': title, 'text': grouping_text, 'at': stage['at'],
                             **({'text_truncated': True, 'full_chars': len(new_text)} if len(new_text) > 4000 else {})},
               'evidence': evidence, 'candidates': candidates}
    content = json.dumps(payload, ensure_ascii=False)
    while len(content) > 24000 and candidates:
        candidates = candidates[:-1]
        payload['candidates'] = candidates
        content = json.dumps(payload, ensure_ascii=False)
    if not candidates:
        return None
    try:
        parsed = parse_json_object(model([{'role': 'system', 'content': prompts.text('memory.event.group')},
                                          {'role': 'user', 'content': content}], 'event-group', 400)[0])
    except Exception:
        return None
    if not isinstance(parsed, dict) or 'event_id' not in parsed:
        return None
    chosen = parsed.get('event_id')
    if chosen is not None and chosen not in [it['event_id'] for it in candidates]:
        return None
    try:
        confidence = max(0.0, min(1.0, float(parsed.get('confidence'))))
    except (TypeError, ValueError):
        confidence = 0.5
    return {'event_id': chosen, 'confidence': confidence}


def _new_event(stage, title, candidate_ids, status):
    when = record_time(stage.get('at')) or record_time(stage.get('saved_at')) or datetime.now().astimezone()
    eid = 'e-' + when.strftime('%Y%m%d') + '-' + hashlib.sha1(f'{stage["stage_id"]}|{title}'.encode('utf-8')).hexdigest()[:6]
    return {'event_id': eid, 'title': (title or _first_sentence(stage['text'], 60) or 'Event')[:100], 'status': status,
            'first_at': stage['at'], 'last_at': stage['at'], 'first_saved_at': stage.get('saved_at'),
            'last_saved_at': stage.get('saved_at'), 'stage_count': 0, 'dirty': False, 'candidate_links': candidate_ids}


class EventMemory:
    def __init__(self, memory, settings=None, model=None, sidecar=None, budget=None, cost_category=None, daily_cap=None):
        self.memory, self.cfg, self.store, self.sidecar = memory, memory.cfg, memory.store, sidecar
        self.budget = budget if budget is not None else getattr(memory, 'budget', None)
        self.cost_category, self.daily_cap, self.locked = cost_category, daily_cap, None
        raw = settings if isinstance(settings, dict) else {}
        self.settings = {k: (raw[k] if k in raw and type(raw[k]) is type(v) else v) for k, v in DEFAULTS.items()}
        self.story = EventStory(self.cfg, self.store, self.settings, self._db_path,
                                self._visible, model if callable(model) else None, self._event_model)
        self.recovery = EventRecovery(memory, self.story, locked=self._is_locked, edited=self._lan_edited,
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

    # --- read side ---
    def events(self):
        return {r['event_id']: r for r in self.story.read_events('events')}

    def event_row_for_memory(self, memory_id):
        return self.story.event(self.event_map((memory_id,), include_retired=True).get(memory_id))

    def event_for_memory(self, memory_id):
        return self.event_map((memory_id,)).get(memory_id) if memory_id else None

    def event_map(self, memory_ids, *, include_retired=False):
        with BrainRead(self._db_path) as reader:
            events = linked_events(reader.connection, memory_ids, include_retired=include_retired)
            return {mid: event[0] for mid, event in events.items()}

    def detail(self, event_id):
        return self.story.detail(event_id)

    def timeline(self, event_id, offset=0, limit=None):
        return self.story.timeline(event_id, offset, limit)

    def pending_stages(self):
        return self.story.read_events('event-stages', stage_scope='unfinished')

    def stages(self, event_id=None):
        return brain_events.ordered_stages(self.story.read_events('event-stages', event_id, stage_scope='committed'))

    def retire_chat_drafts(self, message_ids, *, retry_stage=None, save_chat=None):
        def retire(db):
            live = None
            affected, cards = {}, {}
            for eid, sid, mid, seq, draft in brain_events.chat_drafts(db, message_ids, retry_stage):
                if message_ids is None:
                    # A crash may leave the new chat file and the old Brain transaction.
                    source = draft.get('source') or {}
                    if not (ids := source.get('message_ids')):
                        continue
                    if live is None:
                        rows = self.store.read_incremental(f'{self.cfg.id}/chat.jsonl')
                        live = {r['id']: r for r in visible_chat(rows)}
                        versions = {k: r['version'] for k, r in live.items()}
                    if version := source.get('version'):
                        if version == chat_source_version(versions, ids):
                            continue
                    else:
                        saved = draft.get('saved_at') or draft.get('at')
                        if not saved or all(chat_unchanged_since(live.get(k), saved) for k in ids):
                            continue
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
                    # A restored copy may already have been rewritten independently.
                    if not db.execute('SELECT 1 FROM memories WHERE id=? AND body=?',
                                      (mid, self.story.projection(event.get('story') or ''))).fetchone():
                        continue
                elif is_retired(event):
                    continue
                if retry_stage and edit_state(db, event, all_panel_edits=True):
                    continue
                self._rebuild_chat_draft(db, event, *affected[event['event_id']])
                changed = True
            if save_chat:
                save_chat()
            return changed

        return self.memory.brain_authority.write_event_rows(retire)

    def _rebuild_chat_draft(self, db, event, removed, retired):
        eid, mid = event['event_id'], event['memory_id']
        remaining, current, base, first = brain_events.retire_chat_sources(db, event, removed, retired)
        event.update(brain_events.stage_summary(remaining))
        # Source invalidation applies even to a locked/archived card. A hand-written body is independent.
        manual = event.get('story_source') == 'panel'
        if not manual and (guard := brain_read.memory_edit_guard(db, mid)) and guard['lan_edited']:
            manual, titled = brain_events.legacy_panel_edits(db, event)
            if titled:
                event['title_source'] = 'panel'
        if manual:
            base, current = event['story'], []
        if not base and not current:
            event.update(status='closed', closed_reason='source_changed', story_pending=False, dirty=False,
                         story_coverage=[], story_through_id=None)
            brain_events.upsert_event(db, event, commit=False, ensure=False)
            brain_writer.apply_set_state(db, mid, archived=True, reason='自动整理的原消息已变更')
            return
        story = '\n\n'.join(filter(None, (base, render_stages(current))))
        changes = {} if manual else {'body': self.story.projection(story)}
        title_source = event.get('title_source', first)
        if title_source in removed or title_source in retired:
            event['title'] = changes['title'] = _first_sentence(base or current[0]['text'], 60)[:100]
            event['title_source'] = 'panel' if manual else event.get('revision_id') or (remaining[0]['stage_id'] if remaining else None)
        old_story = event.get('story')
        saved = brain_writer.apply_update_memory(db, mid, changes, operation_reason='原消息已变更',
                                                 archive_body=old_story if story != old_story else None, event_id=eid)
        if saved.get('changed'):
            event['withdrawn_versions'].append(saved['version_seq'])
        if manual:
            event.update(story_source='panel', story_coverage=[s['stage_id'] for s in remaining],
                         story_through_id=None, story_pending=False, dirty=False)
        else:
            source = 'tidy' if event.get('revision_id') and not current else 'composed'
            event.update(narrative_fields(story, source, False, remaining))
        brain_events.upsert_event(db, event, commit=False, ensure=False)

    def _group(self, stage, title):
        events, ranked = self.visible_events(), []
        if events:
            query, cap = f'{title}\n{stage["text"]}', self.settings['search_query_chars']
            try:
                hits = self.memory.search(query[:cap] if cap > 0 else query, limit=8, use_vectors=self.model is not None)
            except Exception as exc:
                logging.getLogger(__name__).warning('Event grouping search failed; using recent events (%s)', type(exc).__name__)
                hits = []
            ranked = _rank_candidates(stage, events, hits)
        if not ranked:
            return _new_event(stage, title, [], 'uncertain' if events else 'open'), False, 0.4
        decision = None
        if self.model is not None:
            rows, candidates = _load_candidates(self._db_path, ranked[:5])
            evidence = self.story.evidence_preview(record_time(stage['at']) or record_time(stage['saved_at']), stage.get('source'))
            decision = _decide_group(stage, title, candidates, evidence, self._event_model)
        if decision and decision['confidence'] >= MIN_MERGE_CONFIDENCE:
            chosen = decision['event_id']
            if chosen and self._visible(rows[chosen]):
                return rows[chosen], True, decision['confidence']
            return _new_event(stage, title, [], 'uncertain' if chosen else 'open'), False, decision['confidence']
        confidence = decision['confidence'] if decision else round(min(0.9, ranked[0][1][0] / 8), 2)
        return _new_event(stage, title, [k for k, _ in ranked[:3]], 'uncertain'), False, confidence

    def _visible(self, event):
        mid = event.get('memory_id')
        return not mid or self.memory.refresh_visibility(mid)

    def _infer_at(self, now):
        cutoff, stamps = now - timedelta(minutes=max(1, self.settings['evidence_minutes'])), []
        for name in ('chat', 'tools', 'autonomy'):
            try:
                rows = self.store.read_tail(f'{self.cfg.id}/{name}.jsonl', 20)
            except Exception:
                continue
            stamps.extend(s for r in rows if (s := event_clock_time(r.get('time'))) is not None and cutoff <= s <= now)
        return max(stamps) if stamps else None

    @staticmethod
    def _normalise_source(source):
        if not isinstance(source, dict):
            return None
        kinds = source.get('kinds')
        if not isinstance(kinds, list) or not kinds:
            kinds = [source.get('kind')]
        kinds = [k for k in kinds if isinstance(k, str) and k]
        out = {'kind': '+'.join(dict.fromkeys(kinds)) or 'unknown',
               **{k: source[k] for k in ('from', 'to', 'version') if isinstance(source.get(k), str) and source[k]}}
        if type(source.get('count')) is int and source['count'] > 0:
            out['count'] = source['count']
        if isinstance(source.get('message_ids'), list):
            if ids := [it for it in source['message_ids'] if isinstance(it, str) and it]:
                out['message_ids'] = ids
        return out

    @staticmethod
    def _evidence_source(rows):
        if not rows:
            return None
        stamps = sorted(str(r['at']) for r in rows if r.get('at'))
        ids = [str(r['message_id']) for r in rows if r.get('message_id')]
        return {'kinds': sorted({str(r['kind']) for r in rows if r.get('kind')}),
                'from': stamps[0] if stamps else None, 'to': stamps[-1] if stamps else None, 'count': len(rows),
                **({'message_ids': list(dict.fromkeys(ids))[:40]} if ids else {})}

    def visible_events(self):
        rows = [r for r in self.story.read_events('events', event_scope='headers')
                if isinstance(r, dict) and isinstance(r.get('event_id'), str) and not is_retired(r)]
        ids = [r['memory_id'] for r in rows if r.get('memory_id')]
        if ids:
            visible = self.memory.visible_records(ids, visibility_only=True)
            rows = [r for r in rows if not r.get('memory_id') or r['memory_id'] in visible]
        rows.sort(key=lambda e: str(e.get('last_at') or e.get('last_saved_at') or ''), reverse=True)
        return rows

    # --- write side ---
    def _find_recorded_stage(self, stage_id, source_key, version):
        rows = self.story.read_events('event-stages', record_stage=(stage_id, source_key))
        committed = next((r for r in rows if r['state'] == 'committed'), None)
        pending = [r for r in rows if r['state'] == 'pending']
        # Rewording can resume the same draft. An edit must choose its own target.
        same = (r for r in pending if not version or (r.get('source') or {}).get('version') == version)
        retry = max(same, key=lambda r: str(r.get('saved_at') or r.get('at') or ''), default=None)
        return committed, retry, [r['stage_id'] for r in pending if r is not retry]

    def _duplicate_stage_receipt(self, existing, event_id, title, interpretation):
        if event_id and existing.get('event_id') != event_id:
            raise ValueError('stage already belongs to another event')
        event = self.story.event(existing.get('event_id')) or {}
        interpretation = ' '.join(interpretation.split())[:300]
        changed = bool(interpretation and existing.get('interpretation') != interpretation)

        def apply(db):
            if not event or is_retired(event) or edit_state(db, event):
                raise ProjectionLocked('This experience is unavailable, locked or user-edited. Nothing was changed.')
            brain_events.upsert_stage(db, {**existing, 'interpretation': interpretation}, commit=False, ensure=False)
            brain_events.upsert_event(db, {**event, 'story_pending': True, 'dirty': True, 'belief_history': None}, commit=False, ensure=False)

        if changed:
            self.memory.brain_authority.write_event_rows(apply)
            self._rebuild_after_event_edit()
        elif not event or is_retired(event) or not self._visible(event):
            raise ProjectionLocked('This experience is unavailable. Nothing was changed.')
        return {'event_id': existing.get('event_id'), 'title': event.get('title') or title, 'memory_id': event.get('memory_id'),
                'updated': changed, 'changed': changed, 'confidence': event.get('confidence'),
                'duplicate': True, 'stage_id': existing['stage_id'], 'source': existing.get('source')}

    def _record_target(self, event_id, pending, stage, title):
        if not pending and not event_id:
            event, updated, confidence = self._group(stage, title)
            if updated:
                return reopened(event, last_at=stage['at']), event, confidence
            return event, None, confidence
        if pending:
            if event_id and event_id != pending.get('event_id'):
                self._review(pending.get('event_id'), 'retry kept the journaled target to avoid a duplicate')
            event_id = pending.get('event_id')
        current = self.story.event(event_id)
        target = current or (pending or {}).get('event_row')
        if not isinstance(target, dict) or not target.get('event_id') or is_retired(target) or (current and not self._visible(current)):
            raise ValueError('unknown event')
        event = reopened(current) if current else dict(target)
        if stage['at']:
            event['last_at'] = stage['at']
        return event, current, event.get('confidence') or 0.5

    @_serialized
    def record(self, text, title, *, why='', at=None, importance=None, pinned=None,
               interpretation='', event_id=None, source=None, source_key='', resume_batch=False, related_memory_id=None):
        authority, saved_at = self.memory.brain_authority, datetime.now().astimezone()
        occurred = record_time(at) or self._infer_at(saved_at)
        text = normalize_paragraphs(text)
        if not text:
            raise ValueError('empty stage')
        key = source_key or (occurred or saved_at).strftime('%Y-%m-%d')
        version = (source or {}).get('version') if resume_batch else None
        if version:
            key += ':' + version
        identity_text = ' '.join(text.split())
        stage_id = 's-' + hashlib.sha1(f'{title or ""}|{identity_text}|{key}'.encode('utf-8')).hexdigest()[:16]
        existing, pending_reuse, obsolete = self._find_recorded_stage(stage_id, source_key, version)
        if existing is not None:
            if not resume_batch or not source_key or source_key != existing.get('source_key'):
                return self._duplicate_stage_receipt(existing, event_id, title, interpretation)
            if (not version or version == (existing.get('source') or {}).get('version')
                    or not self.retire_chat_drafts(source['message_ids'], retry_stage=existing)):
                return self._duplicate_stage_receipt(existing, None, title, '')
        if pending_reuse is not None:
            stage_id = pending_reuse['stage_id']
        occ_iso = occurred.isoformat() if occurred else None
        probe = {'at': occ_iso, 'saved_at': saved_at.isoformat(), 'stage_id': stage_id, 'text': text, 'source': source}
        event, seen_event, confidence = self._record_target(event_id, pending_reuse, probe, title)
        limit = self.settings['stage_chars']
        stage = {
            'stage_id': stage_id, 'event_id': event['event_id'], 'at': occ_iso, 'occurred_at': occ_iso,
            'at_known': bool(occurred), 'saved_at': saved_at.isoformat(),
            'text': text[:limit] if limit > 0 else text, 'facts': facts(text), 'why': why,
            **({'source_key': source_key} if source_key else {}),
            **({'related_memory_id': related_memory_id} if related_memory_id else {}),
            **({'source': summary} if (summary := self._normalise_source(source)) else {}),
            **({'interpretation': ' '.join(interpretation.split())[:300]} if interpretation else {}),
        }
        versions = source.get('versions') if isinstance(source, dict) else None
        pending = dict(stage, source_versions=versions) if versions else stage
        authority.write_event_rows(lambda db: brain_events.journal_stage(db, pending, event, obsolete))
        old_story, memory_id = event.get('story'), event.get('memory_id')
        old_projection = self.memory.content_for(memory_id) if memory_id else None

        receipt = {'event_id': event['event_id'], 'title': event.get('title') or title, 'memory_id': memory_id,
                   'updated': bool(seen_event or pending_reuse), 'confidence': confidence}
        deferred = dict(receipt, changed=False, locked=False, pending=True)
        current, committed = event_snapshot(self._db_path, event['event_id'])
        if current != seen_event:
            return dict(deferred, version_conflict=True)
        collected, direct, evidence = self.story.stage_evidence(stage)
        locked = bool(memory_id and (self._is_locked(memory_id) or self._lan_edited(event) or not self._visible(event)))
        story, story_source, story_pending = ((old_story, event.get('story_source'), True) if locked
                                              else self.story.compose(committed + [dict(stage, _evidence=evidence)], stage['text'], event))
        projection = self.story.projection(story)
        story_unchanged = not story_pending and story == old_story and projection == old_projection
        if (source_seen := self._normalise_source(self._evidence_source(collected))) and not stage.get('source'):
            stage['source'] = source_seen
        stages = committed + [stage]
        event.update(**brain_events.stage_summary(stages), **narrative_fields(story, story_source, story_pending, stages),
                     last_saved_at=saved_at.isoformat(), confidence=confidence, revision=int(event.get('revision') or 0) + 1)
        ledger_rows = ([('event-review', {'at': saved_at.isoformat(), 'event_id': event['event_id'],
                                          'reason': 'low confidence grouping; candidate links kept'})]
                       if event.get('status') == 'uncertain' else []) + self.story.evidence_ledger(stage, collected, direct, saved_at)
        try:
            result = authority.commit_event_bundle(
                event=event, stage={**stage, 'state': 'committed'},
                if_current=chat_source_guard(self.memory, versions),
                projection=None if locked or story_unchanged or (story_pending and memory_id) else projection,
                title=event.get('title') or title or 'Event', importance=importance, pinned=pinned,
                embedder=None if story_unchanged else self._embedder(), old_story=old_story or '',
                operation_reason='事件故事更新', ledger_rows=ledger_rows, seen_projection=old_projection,
                seen_event=seen_event, defer_story=locked, allow_locked_stage=True)
        except ProjectionConflict:
            return dict(deferred, locked=locked, version_conflict=True)
        except Exception as exc:
            logging.getLogger(__name__).warning('Event commit deferred (%s)', type(exc).__name__)
            return dict(deferred, locked=locked)
        if result is None:
            raise UserError('整理期间原消息已改变，未保存旧内容，没有推进游标。')
        event, locked = result['event'], result['locked']
        story_pending = bool(event.get('story_pending'))
        return {
            **receipt, 'memory_id': event.get('memory_id'), 'locked': locked, 'story_pending': story_pending,
            'changed': result['changed'] or locked or story_pending or story_unchanged,
            'index_pending': result['index_pending'], 'story_source': event.get('story_source'),
            'at': stage['at'], 'at_known': stage['at_known'], 'saved_at': stage['saved_at'],
            'source': stage.get('source'), 'stage_id': stage_id,
        }

    @_serialized
    def apply_dream_revision(self, mem, op, *, if_current=None):
        story = normalize_paragraphs(op.get('story', ''))
        if not mem.get('whole') or not story or contains_secret(story):
            return 'needs_full_revision'
        event, stages = event_snapshot(self._db_path, mem['event_id'])
        if (not event or event.get('memory_id') != mem['id'] or event.get('story_pending')
                or event.get('status') not in ('open', 'uncertain') or len(stages) != mem['stage_count']):
            return 'conflict'
        if story == normalize_paragraphs(mem['event_story']):
            return 'unchanged'
        status = self.revise(mem['event_id'], story, why=op['reason'], seen=mem['body'], seen_story=mem['event_story'], if_current=if_current)
        if status == 'write_failed':
            raise RuntimeError('event_revision_write_failed')
        return status

    def _merged_source(self, memory_ids):
        # Capture each side before its stages change owners, including any later chat revisions.
        cards = brain_read.read_dream_memories(self._db_path, memory_ids)
        if not any(m.get('revision_at') for m in cards):
            return None
        ids = {ref[5:] for m in cards for ref in m['chat_quotes']}
        live = LearnedEvidence.chat_index(self.memory.store.root / self.cfg.id / 'chat.jsonl', ids=ids)
        if live is None:
            raise ProjectionConflict('cannot verify chat evidence')
        sources = [ref[5:] for m in cards for ref, quote in m['chat_quotes'].items()
                   if current_chat_evidence(live.get(ref[5:]), quote, m['revision_at'] or m['created'], self.settings['evidence_chars'])]
        return {'kind': 'chat', 'message_ids': list(dict.fromkeys(sources))}

    @_serialized
    def revise(self, event_id, text, title='', seen=None, why='整理', *, why_remembered='', merge_sources=None,
               source=None, seen_story=None, archive_raw=False, source_key='', if_current=None):
        if self.revision_recorded(source_key):
            return 'revised'
        event = self.story.event(event_id)
        if event is None or is_retired(event) or not self._visible(event):
            return 'closed'
        for mid in merge_sources or ():
            candidate = self.event_row_for_memory(mid)
            if candidate and candidate['event_id'] != event_id and (is_retired(candidate) or self._lan_edited(candidate)):
                return 'merge_blocked'
        memory_id, old_story = event.get('memory_id'), event.get('story') or ''
        if seen_story is not None and seen_story != old_story:
            return 'conflict'
        old_projection = None
        if memory_id:
            if self._lan_edited(event) or self._is_locked(memory_id):
                return 'locked'
            old_projection = self.memory.content_for(memory_id)
            if seen is not None and old_projection is not None and old_projection.strip() != str(seen).strip():
                return 'conflict'
        if not (text := normalize_paragraphs(text)):
            return 'empty'
        revision_id, stamp = 'r-' + uuid.uuid4().hex[:12], datetime.now().astimezone().isoformat()
        explicit_title = title.strip()[:100] if isinstance(title, str) and title.strip() else ''
        updated = {**(reopened(event) if is_finished(event) else dict(event)),
                   'story': text, 'dirty': bool(event.get('story_pending')), 'last_story_at': stamp,
                   'story_source': 'tidy', 'revision_id': revision_id, 'title': (explicit_title or event.get('title') or '')[:100]}
        if explicit_title:
            updated['title_source'] = revision_id
        try:
            if merge_sources:
                source = self._merged_source([memory_id, *merge_sources])
            self.memory.brain_authority.commit_event_bundle(
                event=updated, projection=self.story.projection(text) if memory_id else None, title=explicit_title,
                why_remembered=why_remembered,
                if_current=if_current or chat_source_guard(self.memory, (source or {}).get('versions')),
                embedder=self._embedder(), old_story=old_story, merge_sources=merge_sources,
                archive_raw=archive_raw or bool(explicit_title), operation_reason='事件故事修订',
                seen_projection=old_projection if memory_id else None, seen_event=event,
                ledger_rows=(
                    ('event-revision', {'state': 'done', 'event_id': event_id, 'revision_id': revision_id, 'at': stamp,
                                        **({'merged': True} if merge_sources else {}),
                                        **({'source_key': source_key} if source_key else {}), 'source': self._normalise_source(source)}),
                    ('event-op', {'at': stamp, 'op': 'revise', 'event_id': event_id, 'why': why,
                                  'before': old_story[:500], 'after': text[:500]}),
                ))
        except ProjectionLocked:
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
        cfg = request_config(self.cfg, 'peter', default, ceiling=True, chat_limit=accounting != 'event-story')
        options = {'thinking': 'disabled'} if (accounting == 'event-story' and disable_thinking_for_story(cfg.provider)) else {}
        return self.budget.request_model(cfg, self.model, messages, accounting=accounting,
                                         category=self.cost_category or accounting, category_daily=self.daily_cap, detail=True, **options)

    def _lan_edited(self, event):
        mid = event.get('memory_id')
        return bool(mid and self.sidecar is not None and story_edited_after_save(self.sidecar.get(mid).get('lan_edited'), event))

    def _review(self, event_id, reason):
        self.append_ledger('event-review', {'at': datetime.now().astimezone().isoformat(), 'event_id': event_id, 'reason': reason})

    @_serialized
    def retry_pending(self, limit=10):
        return self.recovery.retry_pending(limit)

    @_serialized
    def retry_dirty(self, limit=10):
        return self.recovery.retry_dirty(limit)

    def _rebuild_after_event_edit(self):
        try:
            self.recovery.dream_pass('event-edit')
        except (OSError, sqlite3.Error, UserError, ValueError) as exc:
            logging.getLogger(__name__).warning('Deferred event rebuild could not run (%s)', type(exc).__name__)

    @_serialized
    def _regroup(self, stage_ids, why, **destination):
        target = self.memory.brain_authority.write_event_rows(lambda db: regroup_stages(db, stage_ids, why, **destination))
        if target:
            self._rebuild_after_event_edit()
        return target

    def move_stage(self, stage_id, to_event_id, why='纠正归组'):
        return bool(to_event_id and self._regroup([stage_id], why, target_id=to_event_id))

    def split_event(self, event_id, stage_ids, title='', why='纠正归组'):
        return self._regroup(stage_ids, why, source_id=event_id, title=title) if event_id else None

    @_serialized
    def close_event(self, event_id, why='', *, if_current=None):
        return self.memory.brain_authority.write_event_rows(lambda db: close_event_tx(db, event_id, why, if_current))

    @_serialized
    def dream_pass(self, why='tick'):
        return self.recovery.dream_pass(why)

    @_serialized
    def attach_memory(self, memory_id, to_event_id, why='整理：接到旧事件', *, story=None, snapshots=None, if_current=None):
        source, target = self.story.event(self.event_for_memory(memory_id)), self.story.event(to_event_id)
        if not target or is_retired(target) or not self._visible(target) or not target.get('memory_id'):
            return 'unknown'
        if not source:
            return 'already' if (self.sidecar and self.sidecar.get(memory_id).get('merged_into') == target['memory_id']) else 'unknown'
        if source['event_id'] == to_event_id:
            return 'already'
        if is_retired(source) or not self._visible(source):
            return 'unknown'
        if any(self._lan_edited(r) for r in (source, target)):
            return 'edited'
        if any(self._is_locked(r.get('memory_id')) for r in (source, target)):
            return 'locked'
        if (source_count := len(self.stages(source['event_id']))) != 1:
            return 'not_single'
        if not story or not snapshots:
            return 'needs_full_revision'
        if validation := validate_attach(source, target, (source_count, len(self.stages(to_event_id))), snapshots, self.story.projection):
            return validation
        status = self.revise(to_event_id, story, why=why, seen=snapshots[1]['body'],
                             seen_story=snapshots[1]['event_story'], merge_sources={memory_id: snapshots[0]['body']}, if_current=if_current)
        if status == 'write_failed':
            raise RuntimeError('event_merge_write_failed')
        return 'moved' if status == 'revised' else status
