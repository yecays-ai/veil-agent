"""Stage-backed event memories with a single authoritative body in memories.body."""
from __future__ import annotations

import hashlib
import logging
import re
import uuid
from datetime import datetime, timedelta

from veil.brain.content_safety import redact_event_evidence_text
from veil.brain.event_changes import (
    close_event_tx,
    event_title,
    recover_stage_owner,
    regroup_stages,
    repair_duplicate_events,
    replace_stage,
    standalone_event,
    withdraw_chat_drafts,
)
from veil.brain.experience_memory import (
    chat_source_guard,
    chat_source_version,
    stale_chat_drafts,
    visible_chat,
)
from veil.brain.learned_evidence import LearnedEvidence, current_chat_evidence
from veil.brain.memory_tool_protocol import MemoryToolResult, is_memory_tool_record
from veil.brain.storage import brain_events, brain_read
from veil.brain.storage.brain_authority import ProjectionConflict, ProjectionLocked
from veil.brain.storage.brain_lock import event_write_lock
from veil.brain.storage.brain_read import (
    BrainRead,
    effective_memory_body,
    linked_events,
)
from veil.brain.storage.brain_writer import WriteConflict
from veil.brain.storage.primitives import (
    card_revision,
    direct_source_key,
    event_clock_time,
    event_edit_state,
    is_finished,
    is_retired,
    json_fingerprint,
    normalize_paragraphs,
    public_memory_visible,
    record_time,
    render_stage,
    render_stages,
    reopened,
)
from veil.core.agent_types import UserError
from veil.core.facts import activity_deliveries
from veil.tools.recorded_tools import recorded_tool_name

DEFAULTS = {
    'evidence_minutes': 30, 'evidence_items': 8, 'evidence_chars': 400,
    'timeline_page': 20,
}

_NUMBER = re.compile(r'(?<![\w.])\d+(?:\.\d+)?(?![\w])(?!\.\d)')
_FILE = re.compile(r'[\w\-. \u4e00-\u9fff]{1,80}\.(?:txt|md|html|svg|png|jpg|json|csv|pdf|py|js|css|docx|xlsx)')
_DATE_NUM = re.compile(r'(?<!\d)(?:(?P<year>\d{4})\s*[-/年]\s*)?(?P<month>\d{1,2})\s*[-/月]\s*(?P<day>\d{1,2})\s*日?(?!\d)')
_DATE_MON = re.compile(r'\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{1,2})\b', re.I)


def facts(text):
    text = text or ''
    dates = {m.group().strip() for m in _DATE_NUM.finditer(text)
             if 1 <= int(m['month']) <= 12 and 1 <= int(m['day']) <= 31}
    dates.update(m.group() for m in _DATE_MON.finditer(text) if 1 <= int(m[2]) <= 31)
    return {'dates': sorted(dates), 'numbers': sorted(set(_NUMBER.findall(text))),
            'files': sorted({m.group().strip() for m in _FILE.finditer(text)})}


def format_timeline_evidence(proof):
    text = redact_event_evidence_text(str(proof.get('text') or ''))
    kind, mid = proof.get('kind'), proof.get('message_id')
    ref = ''
    if kind == 'chat' and text and isinstance(mid, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', mid):
        ref = f' [chat:{mid}]'
    elif kind == 'autonomy':
        aid = proof.get('activity_id') or mid
        if isinstance(aid, str) and aid:
            ref = f' [{aid}]' if aid.startswith('autonomy:') else f' [autonomy:{aid}]'
    elif kind == 'tool' and proof.get('tool'):
        state = f', {proof["state"]}' if proof.get('state') else ''
        kind = f'tool:{proof["tool"]}{state}'
    if sender := proof.get('outer_sender'):
        kind = f'{kind}; outer sender: {sender}; quoted authors are separate'
    if proof.get('clue'):
        kind = f'{kind}; nearby clue'
    return f'  evidence ({kind}):{ref} {text[:300]}'


def _serialized(method):
    def wrapper(self, *args, **kwargs):
        with event_write_lock(self.cfg.id):
            return method(self, *args, **kwargs)
    return wrapper


def _new_event(stage, title):
    when = record_time(stage.get('at')) or record_time(stage.get('saved_at')) or datetime.now().astimezone()
    eid = 'e-' + when.strftime('%Y%m%d') + '-' + hashlib.sha1(f'{stage["stage_id"]}|{title}'.encode('utf-8')).hexdigest()[:6]
    return {
        'event_id': eid,
        'title': (title or event_title(stage['text']) or 'Event')[:100],
        'status': 'open', 'story': None,
        'first_at': stage['at'], 'last_at': stage['at'],
        'first_saved_at': stage.get('saved_at'), 'last_saved_at': stage.get('saved_at'),
        'stage_count': 0,
    }


class EventMemory:
    def __init__(self, memory, settings=None):
        self.memory, self.cfg, self.store = memory, memory.cfg, memory.store
        self.db_path = memory.store.root / memory.cfg.id / 'brain.db'
        raw = settings if isinstance(settings, dict) else {}
        self.settings = {k: (raw[k] if k in raw and type(raw[k]) is type(v) else v) for k, v in DEFAULTS.items()}

    def read_events(self, table, event_id=None, **filters):
        with BrainRead(self.db_path) as reader:
            return brain_events.read_rows(reader.connection, table, event_id, **filters)

    def read_ledger(self, kind, limit=None, **filters):
        with BrainRead(self.db_path) as reader:
            return brain_events.read_ledger(reader.connection, kind, limit=limit, **filters)

    def event(self, event_id):
        return next(iter(self.read_events('events', event_id)), None) if event_id else None

    def visible(self, event):
        return not event.get('memory_id') or self.memory.refresh_visibility(event['memory_id'])

    def append_ledger(self, kind, row):
        self.memory.brain_authority.write_event_rows(lambda db: brain_events.append_ledger(db, kind, row))

    def _embedder(self):
        try:
            return self.memory.embedder()
        except Exception:
            return None

    def _projection(self, event):
        if not (mid := event.get('memory_id')):
            return None, None
        with BrainRead(self.db_path) as reader:
            row = brain_read.memory_edit_guards(reader.connection, [mid]).get(mid)
            body = effective_memory_body(reader.connection, mid, row['body'], archived=row['bucket'] == 'archive') if row else None
        state = 'unknown' if mid in self.memory.replacing_ids else event_edit_state(row, event)
        return state, body

    # --- read side ---
    def events(self):
        return {r['event_id']: r for r in self.read_events('events')}

    def event_row_for_memory(self, memory_id):
        return self.event(self.event_map((memory_id,), include_retired=True).get(memory_id))

    def event_for_memory(self, memory_id):
        return self.event_map((memory_id,)).get(memory_id) if memory_id else None

    def event_map(self, memory_ids, *, include_retired=False):
        with BrainRead(self.db_path) as reader:
            events = linked_events(reader.connection, memory_ids, include_retired=include_retired)
            return {mid: event[0] for mid, event in events.items()}

    def pending_stages(self):
        return self.read_events('event-stages', stage_scope='unfinished')

    def stages(self, event_id=None):
        return brain_events.ordered_stages(self.read_events('event-stages', event_id, stage_scope='committed'))

    def visible_events(self):
        rows = [r for r in self.read_events('events', event_scope='headers')
                if isinstance(r, dict) and isinstance(r.get('event_id'), str) and not is_retired(r)]
        ids = [r['memory_id'] for r in rows if r.get('memory_id')]
        if ids:
            visible = self.memory.visible_records(ids, visibility_only=True)
            rows = [r for r in rows if not r.get('memory_id') or r['memory_id'] in visible]
        rows.sort(key=lambda e: str(e.get('last_at') or e.get('last_saved_at') or ''), reverse=True)
        return rows

    def _evidence_by_stage(self, stages):
        grouped = {r['stage_id']: [] for r in stages}
        rows = self.read_ledger('stage-evidence', stage_ids=list(grouped))
        ids = {r.get('message_id') for r in rows if r.get('kind') == 'chat'}
        live = LearnedEvidence.chat_index(self.store.root / self.cfg.id / 'chat.jsonl', ids=ids, roles=('user', 'assistant')) or {}
        limit = self.settings['evidence_chars']
        for row in rows:
            proof = {k: row[k] for k in ('kind', 'at', 'saved_at', 'message_id', 'activity_id', 'tool', 'state', 'clue', 'text') if k in row}
            if row.get('kind') == 'chat':
                original = live.get(row.get('message_id'))
                if not current_chat_evidence(original, row.get('text'), row.get('saved_at') or row.get('at'),
                                             limit, role=row.get('role'), version=row.get('version')):
                    continue
                proof.update(outer_sender=row['role'], text=' '.join(original['text'].split())[:limit])
            grouped[row['stage_id']].append(proof)
        return grouped

    def _event_body(self, event, committed):
        mid = event.get('memory_id')
        if mid:
            with BrainRead(self.db_path) as reader:
                reader.connection.execute('BEGIN')
                row = reader.memory(mid)
                if row is not None:
                    archived = row['bucket'] == 'archive'
                    body = effective_memory_body(reader.connection, mid, row['body'], archived=archived)
                    story = event.get('story') or ''
                    archived_story = story if archived and story.strip() and story.strip() != (row['body'] or '').strip() else ''
                    revision = card_revision({**row, 'body': body}) if public_memory_visible(row) else None
                    return body, archived_story, revision
        return event.get('story') or render_stages(committed), '', None

    def detail(self, event_id):
        event = self.event(event_id)
        if event is None or event.get('closed_reason') == 'owner_deleted' or not self.visible(event):
            return None
        stage_rows = self.read_events('event-stages', event_id)
        committed = brain_events.ordered_stages(r for r in stage_rows if r.get('state') == 'committed')
        evidence = self._evidence_by_stage(committed)
        body, archived_story, _ = self._event_body(event, committed)
        with BrainRead(self.db_path) as reader:
            versions = reader.event_versions(event_id, event.get('memory_id'))
            refs = reader.revision_sources(event_id, event.get("memory_id"))
        related = [self.event(k) for k in event.get('related_to') or []]
        return {
            'event_id': event_id, 'memory_id': event.get('memory_id'), 'title': event.get('title'), 'status': event.get('status'),
            'first_at': event.get('first_at'), 'last_at': event.get('last_at'),
            'story': body, **({'archived_story': archived_story} if archived_story else {}),
            'story_source': event.get('story_source'),
            'first_at_known': event.get('first_at_known', True), 'last_at_known': event.get('last_at_known', True),
            'pending_stages': sum(r.get('state') not in ('committed', 'superseded') for r in stage_rows),
            'belief_history': event.get('belief_history') or brain_events.belief_history(committed),
            'related': [{'event_id': r['event_id'], 'title': r.get('title'), 'last_at': r.get('last_at')} for r in related if r and self.visible(r)],
            'revision_sources': refs,
            'stages': [{**s, 'evidence': evidence.get(s.get('stage_id'), [])} for s in committed],
            'versions': [{'at': r.get('at'), 'old_story': r.get('old_story'), 'old_content': r.get('old_content')} for r in versions],
        }

    def timeline(self, event_id, offset=0, limit=None):
        event = self.event(event_id)
        if event is None or is_retired(event) or not self.visible(event):
            return None
        stages = brain_events.ordered_stages(self.read_events('event-stages', event_id, stage_scope='committed'))
        try:
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            offset = 0
        chunk = stages[offset:offset + max(1, int(limit or self.settings['timeline_page']))]
        refs = []
        revision = None
        if offset == 0:
            body, _, revision = self._event_body(event, stages)
            with BrainRead(self.db_path) as reader:
                refs = reader.revision_sources(event_id, event.get("memory_id"))
        evidence = self._evidence_by_stage(chunk)
        memory_id = event.get('memory_id')
        lines = [
            f"{event.get('title') or event_id}",
            *(['memory:' + memory_id] if memory_id else []),
            f"{event.get('status')} · {str(event.get('first_at') or '')[:16]} → {str(event.get('last_at') or '')[:16]}"
            + ('' if event.get('first_at_known', True) and event.get('last_at_known', True) else '（有日期未知的段）'),
            f"requested stages {offset + 1}-{offset + len(chunk)} of {len(stages)}" if chunk else f"stages {len(stages)}", '',
        ]
        body_start = len('\n'.join(lines)) + 1
        if offset == 0:
            lines.extend([body, *refs, ''])
        lines.append('— stages —')
        boundaries, start = [], len('\n'.join(lines)) + 1
        for index, stage in enumerate(chunk, offset):
            first = len(lines)
            stamp = str(stage.get('at'))[:16] if stage.get('at_known', True) else f"日期未知（记于 {str(stage.get('saved_at') or '')[:16]}）"
            lines.append(f"- [{stage.get('stage_id')}] {stamp} {stage.get('text')}")
            if isinstance(src := stage.get('source'), dict) and src:
                span = ' → '.join(str(src[k])[:16] for k in ('from', 'to') if src.get(k))
                aid = f" [{src['activity_id']}]" if isinstance(src.get('activity_id'), str) and src['activity_id'] else ''
                count_note = f" ({src['count']} 条)" if src.get('count') else ''
                span_note = f' {span}' if span else ''
                lines.append(f"  source: {src.get('kind') or 'unknown'}{aid}{span_note}{count_note}")
            if stage.get('why'):
                lines.append(f"  why I remembered: {stage['why']}")
            if stage.get('interpretation'):
                lines.append(f"  his reading: {stage['interpretation']}")
            extra = stage.get('facts') or facts(stage['text'])
            if extra.get('files') or extra.get('numbers'):
                lines.append(f"  facts: {', '.join((extra.get('files') or []) + (extra.get('numbers') or []))[:300]}")
            lines.extend(format_timeline_evidence(p) for p in evidence.get(stage.get('stage_id'), []))
            stop = start + len('\n'.join(lines[first:]))
            boundaries.append((start, stop, index))
            start = stop + 1
        next_offset = offset + len(chunk) if offset + len(chunk) < len(stages) else None
        tail = f'\nnext_offset: {next_offset}' if next_offset is not None else f'\nnext_offset: None\ntotal: {len(stages)}'
        text = '\n'.join(lines)
        result = MemoryToolResult(text + tail, event_id, stage_count=len(stages), complete_read=offset == 0)
        result.read_revision = (memory_id, revision) if revision else None
        result.read_bounds = {memory_id: (body_start, body_start + len(body))} if revision else {}
        result.recall_page, result.recall_tail = boundaries, (len(text), tail)
        return result, next_offset, len(stages)

    # --- provenance & evidence ---
    def _stage_evidence_ledger(self, stage, source, saved_at):
        """Keep chat pointers and completed action receipts. Resolve quotations only on read."""
        source = source or {}
        when = event_clock_time(stage.get('at')) or saved_at
        limit = self.settings['evidence_items']
        path = f'{self.cfg.id}/chat.jsonl'
        ids = set(source.get('message_ids') or ())
        activities = source.get('activity_ids') or ([source['activity_id']] if source.get('activity_id') else [])
        evidence = []
        for aid in activities:
            run = aid.removeprefix('autonomy:')
            evidence.append(dict(kind='autonomy', activity_id=aid, message_id=run, at=run, text=aid))
        for tool in (source.get('completed_tools') or ())[:limit]:
            evidence.append(dict(kind='tool', tool=tool['tool'], state=tool.get('state'), at=tool.get('at') or when.isoformat(),
                                 text=str(tool.get('detail') or '')[:self.settings['evidence_chars']]))
        if ids:
            for msg in visible_chat(self.store.read_incremental(path), ids=ids):
                evidence.append(dict(kind='chat', message_id=msg['id'], role=msg['role'], at=msg['time'].isoformat(), version=msg['version']))
        elif not evidence:
            cutoff = when - timedelta(minutes=max(1, self.settings['evidence_minutes']))
            for msg in visible_chat(self.store.read_tail(path, 20)):
                if cutoff <= msg['time'] <= when:
                    evidence.append(dict(kind='chat', message_id=msg['id'], role=msg['role'], at=msg['time'].isoformat(), version=msg['version']))
            # Nearby actions are clues, never claims about the current operation.
            for kind in ('tools', 'autonomy'):
                rows = self.store.read_tail(f'{self.cfg.id}/{kind}.jsonl', 20)
                if kind == 'autonomy':
                    rows = activity_deliveries(self.store, self.cfg, rows)
                for row in rows:
                    stamp = event_clock_time(row.get('finished_at' if kind == 'autonomy' else 'time'))
                    if not stamp or not cutoff <= stamp <= when:
                        continue
                    if kind == 'tools':
                        name = recorded_tool_name(row)
                        if is_memory_tool_record(row) or (name == 'bubble_up' and row.get('state') == '已暂缓'):
                            continue
                        proof = dict(kind='tool', tool=name, state=row.get('state'), message_id=row.get('call_id') or row.get('id'))
                        text = row.get('tool_target') or row.get('path') or name
                    else:
                        proof = dict(kind='autonomy', message_id=row.get('started_at'))
                        text = row.get('note') or row.get('decision') or row.get('result')
                    if text:
                        evidence.append(dict(proof, at=stamp.isoformat(), text=redact_event_evidence_text(str(text))[:self.settings['evidence_chars']]))
            evidence = [dict(r, clue=True) for r in sorted(evidence, key=lambda r: r['at'])[-limit:]]
        return [('stage-evidence', dict(item, stage_id=stage['stage_id'], saved_at=saved_at.isoformat())) for item in evidence]

    # --- write side ---
    def _duplicate_stage_receipt(self, existing, event_id, title, interpretation):
        if event_id and existing.get('event_id') != event_id:
            raise ProjectionLocked('This stage moved to another experience. Read the timeline before editing.')
        event = self.event(existing.get('event_id')) or {}
        interpretation = ' '.join(interpretation.split())[:300]
        changed = bool(interpretation and existing.get('interpretation') != interpretation)

        if not event or is_retired(event) or not self.visible(event):
            raise ProjectionLocked('This experience is unavailable. Nothing was changed.')
        if changed:
            state, before = self._projection(event)
            revised = dict(existing, interpretation=interpretation)
            body = replace_stage(before, existing, render_stage(revised)) if before and not state else None
            if not body:
                raise ProjectionLocked('Cannot isolate this stage. Read the current memory before revising it.')
            saved = self.memory.brain_authority.commit_event_bundle(
                event={**event, 'belief_history': None, 'updated_at': datetime.now().astimezone().isoformat()},
                stages=[revised], body=body, seen_event=event, seen_body=before,
                operation_reason='修订当时理解', embedder=self._embedder())
        return {'event_id': existing.get('event_id'), 'title': event.get('title') or title, 'memory_id': event.get('memory_id'),
                'updated': changed, 'changed': changed, 'duplicate': True, '_versions': saved['_versions'] if changed else None,
                'stage_id': existing['stage_id'], 'source': existing.get('source')}

    def _save_stage(self, event, current, before, committed, stage, source, guard, *, seed=(), importance=None, pinned=None):
        stage['event_id'] = event['event_id']
        stamp = stage['saved_at']
        event = dict(event, **brain_events.stage_summary([*committed, stage]),
                     story=None, story_source='direct', last_saved_at=stamp, updated_at=stamp,
                     revision=int(event.get('revision') or 0) + 1)
        addition = render_stage(stage) if before or stage.get('interpretation') else stage['text']
        body = '\n\n'.join(filter(None, ((before or '').rstrip(), addition)))
        return self.memory.brain_authority.commit_event_bundle(
            event=event, stages=seed, stage=stage, body=body, title=event.get('title') or 'Event',
            importance=importance, pinned=pinned, embedder=self._embedder(),
            ledger_rows=self._stage_evidence_ledger(stage, source, record_time(stamp)),
            operation_reason='追加经历进展' if before else '新建经历',
            seen_event=current, seen_body=before, if_current=guard)

    @_serialized
    def record(self, text, title='', *, why='', at=None, importance=None, pinned=None,
               interpretation='', event_id=None, memory_id=None, source=None, source_key='', related_memory_id=None):
        saved_at = datetime.now().astimezone()
        occurred = record_time(at)
        text = normalize_paragraphs(text)
        if not text:
            raise ValueError('empty stage')
        source = source or {}
        target = event_id or memory_id or related_memory_id
        source_key = source_key or direct_source_key(source, text)
        stage_id = 's-' + json_fingerprint([target, source_key or uuid.uuid4().hex])[:16]
        owner = self.event_for_memory(memory_id) if memory_id else event_id
        if source_key:
            with BrainRead(self.db_path) as reader:
                match = brain_events.recorded_revision(reader.connection, source_key,
                                                       memory_id=memory_id or related_memory_id, event_id=event_id)
            if match and self.memory.refresh_visibility(match[0]):
                return {'duplicate': True, 'changed': False, 'event_id': match[1], 'memory_id': match[0]}
        matches = self.read_events('event-stages', record_stage=(stage_id, source_key))
        for existing in matches:
            if existing['state'] == 'committed' and (not target or existing['event_id'] == owner or existing['stage_id'] == stage_id):
                return self._duplicate_stage_receipt(existing, owner, title, interpretation)

        occ_iso = occurred.isoformat() if occurred else None
        stage = {
            'stage_id': stage_id, 'state': 'committed',
            'at': occ_iso, 'occurred_at': occ_iso, 'at_known': bool(occurred),
            'saved_at': saved_at.isoformat(), 'text': text, 'why': why,
        }
        if source:
            stage['source'] = {k: v for k, v in source.items() if k not in ('versions', 'completed_tools')}
        if source_key:
            stage['source_key'] = source_key
        if related_memory_id:
            stage['related_memory_id'] = related_memory_id
        if interpretation:
            stage['interpretation'] = ' '.join(interpretation.split())[:300]

        current = before = None
        committed = seed = ()
        if owner:
            with BrainRead(self.db_path) as reader:
                reader.connection.execute('BEGIN')
                current, committed = brain_events.event_snapshot(reader.connection, owner)
            if not current or is_retired(current) or not self.visible(current):
                raise ValueError('unknown event')
            state, before = self._projection(current)
            if state:
                raise ProjectionLocked('This experience is locked or edited on the memory page; nothing was changed.')
            event = reopened(current)
        elif memory_id:
            with BrainRead(self.db_path) as reader:
                reader.connection.execute('BEGIN')
                initial = standalone_event(reader.connection, memory_id)
            if not initial or memory_id in self.memory.replacing_ids:
                raise ProjectionLocked('The target is unavailable, locked or user-edited.')
            event, original, before = initial
            committed = seed = (original,)
        else:
            event = _new_event(stage, title)
        result = self._save_stage(event, current, before, committed, stage, source,
                                  chat_source_guard(self.memory, source.get('versions')),
                                  seed=seed, importance=importance, pinned=pinned)
        if result is None:
            raise UserError('保存期间原消息已改变，未写入旧内容。')
        return {
            'event_id': event['event_id'], 'title': event.get('title') or title,
            'memory_id': result['memory_id'], 'updated': before is not None,
            'changed': result['changed'], 'locked': False, 'index_pending': result['index_pending'], '_versions': result['_versions'],
            'at': stage.get('at'), 'at_known': stage.get('at_known'), 'saved_at': stage.get('saved_at'),
            'source': stage.get('source'), 'stage_id': stage['stage_id'],
        }

    def _merged_source(self, memory_ids, source):
        """A merge inherits the verified citations even if the caller also supplies a turn ID."""
        source = dict(source or {})
        refs = set(source.get('message_ids', ()))
        for card in brain_read.read_dream_memories(self.db_path, memory_ids):
            refs.update(ref[5:] for ref in card['chat_refs'] if ref.startswith('chat:'))
        if refs:
            rows = self.store.read_incremental(f'{self.cfg.id}/chat.jsonl')
            versions = {r['id']: r['version'] for r in visible_chat(rows, ids=refs)}
            if len(versions) != len(refs) or any(versions.get(k) != v for k, v in source.get('versions', {}).items()):
                raise ProjectionConflict('merge source changed')
            ids = list(versions)
            source.update(kind='chat', message_ids=ids, versions=versions, version=chat_source_version(versions, ids))
        return source

    @_serialized
    def revise(self, event_id, text, title='', seen=None, why='整理', *, why_remembered='', merge_sources=None,
               source=None, archive_raw=False, source_key='', if_current=None, expected_revisions=None):
        if source_key:
            with BrainRead(self.db_path) as reader:
                if brain_events.recorded_revision(reader.connection, source_key, event_id=event_id):
                    return 'revised'
        event = self.event(event_id)
        if event is None or is_retired(event):
            return 'closed'
        state, old_body = self._projection(event)
        if state == 'unknown':
            return 'closed'
        for mid in merge_sources or ():
            candidate = self.event_row_for_memory(mid)
            if candidate and candidate['event_id'] != event_id and (is_retired(candidate) or self._projection(candidate)[0]):
                return 'merge_blocked'
        memory_id = event.get('memory_id')
        if state:
            return 'locked'
        if seen is not None and old_body is not None and old_body.strip() != str(seen).strip():
            return 'conflict'
        if not (text := normalize_paragraphs(text)):
            return 'empty'
        revision_id, stamp = 'r-' + uuid.uuid4().hex[:12], datetime.now().astimezone().isoformat()
        explicit_title = title.strip()[:100] if isinstance(title, str) and title.strip() else ''
        if not merge_sources and text == old_body and not why_remembered and (not explicit_title or explicit_title == event.get('title')):
            return 'unchanged'
        updated = {**(reopened(event) if is_finished(event) else dict(event)),
                   'story': None, 'last_story_at': stamp, 'updated_at': stamp,
                   'story_source': 'tidy', 'revision_id': revision_id,
                   'title': (explicit_title or event.get('title') or '')[:100]}
        if explicit_title:
            updated['title_source'] = revision_id
        try:
            if merge_sources:
                source = self._merged_source([memory_id, *merge_sources], source)
            self.memory.brain_authority.commit_event_bundle(
                event=updated, body=text if memory_id else None, title=explicit_title,
                why_remembered=why_remembered,
                if_current=if_current or chat_source_guard(self.memory, (source or {}).get('versions')),
                embedder=self._embedder(), merge_sources=merge_sources,
                archive_raw=archive_raw or bool(explicit_title), operation_reason='经历正文修订',
                seen_body=old_body if memory_id else None, seen_event=event, expected_revisions=expected_revisions,
                ledger_rows=(
                    ('event-revision', {'state': 'done', 'event_id': event_id, 'revision_id': revision_id, 'at': stamp,
                                        **({'merged': True} if merge_sources else {}),
                                        **({'source_key': source_key} if source_key else {}),
                                        'source': {k: v for k, v in (source or {}).items() if k != 'versions'}}),
                    ('event-op', {'at': stamp, 'op': 'revise', 'event_id': event_id, 'why': why,
                                  'before': (old_body or '')[:500], 'after': text[:500]}),
                ))
        except ProjectionLocked:
            return 'locked'
        except (ProjectionConflict, WriteConflict):
            return 'conflict'
        return 'revised'

    @_serialized
    def _regroup(self, stage_ids, why, **destination):
        result = self.memory.brain_authority.write_event_rows(lambda db: regroup_stages(db, stage_ids, why, **destination))
        if result and self.memory.reverify_relationship_evidence:
            self.memory.reverify_relationship_evidence()
        return result

    def move_stage(self, stage_id, to_target_id, why='纠正归组', *, source_id=None):
        return bool(to_target_id and self._regroup([stage_id], why, source_id=source_id, target_id=to_target_id))

    def split_event(self, event_id, stage_ids, title='', why='纠正归组'):
        return self._regroup(stage_ids, why, source_id=event_id, title=title) if event_id else None

    @_serialized
    def close_event(self, event_id, why='', *, if_current=None):
        return self.memory.brain_authority.write_event_rows(lambda db: close_event_tx(db, event_id, why, if_current))

    def retire_chat_drafts(self, message_ids, *, save_chat=None):
        def retire(db):
            drafts = brain_events.chat_drafts(db, message_ids)
            if message_ids is None:
                drafts = stale_chat_drafts(self.memory, drafts)
            changed = withdraw_chat_drafts(db, drafts)
            if save_chat:
                save_chat()
            return changed

        return self.memory.brain_authority.write_event_rows(retire)

    # --- Deterministic zero-LLM startup recovery for interrupted legacy writes ---
    def _replay_pending_stages(self):
        authority, fixed = self.memory.brain_authority, 0
        pending = sorted(self.read_events('event-stages', stage_scope='runnable'),
                         key=lambda r: str(r.get('saved_at') or r.get('at') or ''))
        chosen, older = {}, []
        for stage in pending:
            key = ('source', stage['source_key']) if stage.get('source_key') else ('stage', stage.get('stage_id'))
            if key in chosen:
                older.append(chosen[key]['stage_id'])
            chosen[key] = stage
        if older:
            authority.write_event_rows(lambda db: brain_events.retire_pending(db, older))
        for draft in chosen.values():
            if not isinstance(draft.get('event_row'), dict):
                continue
            try:
                with BrainRead(self.db_path) as reader:
                    reader.connection.execute('BEGIN')
                    owner, current, committed = recover_stage_owner(reader.connection, draft)
                state, before = self._projection(owner)
                if state:
                    continue
                stage = {k: v for k, v in draft.items() if k not in ('event_row', 'direct_entry', 'source_versions')}
                stage['event_id'] = owner['event_id']
                stage['state'] = 'committed'
                legacy_ids = (stage.get('source') or {}).get('message_ids') or ()
                guard = chat_source_guard(self.memory, draft.get('source_versions'), message_ids=legacy_ids, saved_at=stage.get('saved_at'))
                stage['saved_at'] = stage.get('saved_at') or stage.get('at') or datetime.now().astimezone().isoformat()
                event = {k: v for k, v in owner.items() if k not in ('importance', 'pinned')}
                res = self._save_stage(event, current, before, committed, stage, stage.get('source'), guard,
                                       importance=draft['event_row'].get('importance'), pinned=draft['event_row'].get('pinned'))
                fixed += res is not None
            except (ProjectionLocked, ProjectionConflict):
                continue
            except Exception as exc:
                logging.getLogger(__name__).warning('Pending stage recovery skipped (%s)', type(exc).__name__)
        return fixed

    @_serialized
    def recover_interrupted(self):
        with BrainRead(self.db_path) as reader:
            if not brain_events.has_pending_recovery(reader.connection):
                return 0
        fixed = self._replay_pending_stages()
        fixed += self.memory.brain_authority.write_event_rows(repair_duplicate_events)
        return fixed
