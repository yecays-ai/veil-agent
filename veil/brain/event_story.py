"""Compose event stories, capture stage evidence and render timelines."""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta

from veil import prompts
from veil.tools.recorded_tools import recorded_tool_name
from veil.brain.content_safety import redact_event_evidence_text
from veil.brain.learned_evidence import LearnedEvidence, current_chat_evidence
from veil.brain.memory_tool_protocol import is_memory_tool_record
from veil.brain.storage import brain_events
from veil.brain.storage.brain_read import BrainRead
from veil.brain.storage.primitives import (
    is_retired, narrative_parts, parse_json_object,
    event_clock_time, record_time, story_projection,
)
from veil.core.agent_types import character_chat_text, is_shared_chat_message, message_id_for, whisper_payload
from veil.core.facts import activity_deliveries, disable_thinking_for_story, estimate_request_tokens
from veil.core.model_settings import request_config

_NUMBER = re.compile(r'(?<![\w.])\d+(?:\.\d+)?(?![\w])(?!\.\d)')
_FILE = re.compile(r'[\w\-. \u4e00-\u9fff]{1,80}\.(?:txt|md|html|svg|png|jpg|json|csv|pdf|py|js|css|docx|xlsx)')
_DATE_NUM = re.compile(r'(?<!\d)(?:(?P<year>\d{4})\s*[-/年]\s*)?(?P<month>\d{1,2})\s*[-/月]\s*(?P<day>\d{1,2})\s*日?(?!\d)')
_DATE_MON = re.compile(r'\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{1,2})\b', re.I)


def _tokens_for_chars(chars):
    return max(0, int(chars)) // 2


def facts(text):
    text = text or ''
    dates = {m.group().strip() for m in _DATE_NUM.finditer(text)
             if 1 <= int(m['month']) <= 12 and 1 <= int(m['day']) <= 31}
    dates.update(m.group() for m in _DATE_MON.finditer(text) if 1 <= int(m[2]) <= 31)
    return {'dates': sorted(dates), 'numbers': sorted(set(_NUMBER.findall(text))),
            'files': sorted({m.group().strip() for m in _FILE.finditer(text)})}


def preview(text, limit):
    if len(text) <= limit:
        return text
    if limit < 3:
        return ''
    half = limit // 2
    return text[:half] + '…' + text[-(limit - half - 1):]


def format_timeline_evidence(proof):
    text, kind, mid = redact_event_evidence_text(str(proof.get('text') or '')), proof.get('kind'), proof.get('message_id')
    ref = f' [chat:{mid}]' if kind == 'chat' and text and isinstance(mid, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', mid) else ''
    if sender := proof.get('outer_sender'):
        kind = f'{kind}; outer sender: {sender}; quoted authors are separate'
    return f'  evidence ({kind}):{ref} {text[:300]}'


def event_title(text):
    text = ' '.join((text or '').split())
    for idx, ch in enumerate(text):
        if ch in '。！？.!?' and idx >= 4:
            return text[:min(idx + 1, 100)]
    return text[:60]


def render_stages(stages):
    lines = []
    for stage in stages:
        when = record_time(stage.get('at'))
        stamp = '（日期未知）' if stage.get('at_known') is False else (when.strftime('%m-%d %H:%M') if when else '')
        line = f'{stamp} {stage.get("text")}'.strip()
        if stage.get('interpretation'):
            line += f'（他当时理解：{stage["interpretation"]}）'
        lines.append(line)
    return '\n\n'.join(lines)


def narrative_fields(story, source, pending, stages):
    fields = {'story': story, 'story_source': source, 'story_pending': pending, 'dirty': pending}
    if not pending:
        ids = [r['stage_id'] for r in stages if r.get('stage_id')]
        fields.update(story_coverage=ids, story_through_id=ids[-1] if ids else None,
                      last_story_at=datetime.now().astimezone().isoformat(), pending_review=False)
    return fields


def event_snapshot(db_path, event_id, *, recover_for=None):
    with BrainRead(db_path) as reader:
        db = reader.connection
        db.execute('BEGIN')
        event = next(iter(brain_events.read_rows(db, 'events', event_id)), None)
        # Old duplicate repairs moved committed stages only. Never follow a cross-card merge.
        seen = set()
        while recover_for and event and event.get('status') == 'merged' and event.get('memory_id') == recover_for:
            seen.add(event_id)
            target = event.get('merged_from')
            if not target or target in seen:
                break
            owner = next(iter(brain_events.read_rows(db, 'events', target)), None)
            if not owner or owner.get('memory_id') != recover_for:
                break
            event_id, event = target, owner
        stages = brain_events.read_rows(db, 'event-stages', event_id, stage_scope='committed')
    return event, brain_events.ordered_stages(stages)


class EventStory:
    def __init__(self, memory, settings, model=None, *, budget=None, cost_category=None, daily_cap=None):
        self.cfg, self.store, self.settings = memory.cfg, memory.store, settings
        self.db_path = memory.store.root / memory.cfg.id / 'brain.db'
        self.memory, self.model = memory, model if callable(model) else None
        self.budget = budget if budget is not None else getattr(memory, 'budget', None)
        self.cost_category, self.daily_cap = cost_category, daily_cap

    def visible(self, event):
        return not event.get('memory_id') or self.memory.refresh_visibility(event['memory_id'])

    def request_model(self, messages, accounting, default):
        cfg = request_config(self.cfg, 'peter', default, ceiling=True, chat_limit=accounting != 'event-story')
        options = {'thinking': 'disabled'} if (accounting == 'event-story' and disable_thinking_for_story(cfg.provider)) else {}
        return self.budget.request_model(cfg, self.model, messages, accounting=accounting,
                                         category=self.cost_category or accounting, category_daily=self.daily_cap, detail=True, **options)

    def read_events(self, table, event_id=None, **filters):
        with BrainRead(self.db_path) as reader:
            return brain_events.read_rows(reader.connection, table, event_id, **filters)

    def read_ledger(self, kind, limit=None, **filters):
        with BrainRead(self.db_path) as reader:
            return brain_events.read_ledger(reader.connection, kind, limit=limit, **filters)

    def event(self, event_id):
        return next(iter(self.read_events('events', event_id)), None) if event_id else None

    def _grouped_stage_evidence(self, stages):
        grouped = {r['stage_id']: [] for r in stages if r.get('stage_id')}
        rows = self.read_ledger('stage-evidence', stage_ids=list(grouped)) if grouped else []
        ids = {r['message_id'] for r in rows if r.get('kind') == 'chat' and isinstance(r.get('message_id'), str)}
        live = LearnedEvidence.chat_index(self.store.root / self.cfg.id / 'chat.jsonl', ids=ids, roles=('user', 'assistant')) or {}
        for row in rows:
            if row.get('kind') == 'chat':
                original = live.get(str(row.get('message_id')))
                if not current_chat_evidence(original, row.get('text') or '', row.get('saved_at') or row.get('at'),
                                             self.settings['evidence_chars'], role=row.get('role')):
                    continue
            grouped[row['stage_id']].append(row)
        return grouped

    def _evidence_by_stage(self, stages):
        return {k: [{**{n: r.get(n) for n in ('kind', 'at', 'saved_at', 'message_id', 'text')},
                     **({'outer_sender': r['role']} if r.get('kind') == 'chat' and r.get('role') in ('user', 'assistant') else {})}
                    for r in rows] for k, rows in self._grouped_stage_evidence(stages).items()}

    def detail(self, event_id):
        event = self.event(event_id)
        if event is None or event.get('closed_reason') == 'owner_deleted' or not self.visible(event):
            return None
        stage_rows = self.read_events('event-stages', event_id)
        committed = brain_events.ordered_stages(r for r in stage_rows if r.get('state') == 'committed')
        evidence = self._evidence_by_stage(committed)
        with BrainRead(self.db_path) as reader:
            versions = reader.event_versions(event_id, event.get('memory_id'))
        related = [self.event(k) for k in event.get('related_to') or []]
        return {
            'event_id': event_id, 'memory_id': event.get('memory_id'), 'title': event.get('title'), 'status': event.get('status'),
            'first_at': event.get('first_at'), 'last_at': event.get('last_at'),
            'story': event.get('story') or render_stages(committed), 'confidence': event.get('confidence'),
            'story_source': event.get('story_source'), 'story_coverage': event.get('story_coverage') or [],
            'story_pending': bool(event.get('story_pending')), 'dirty': bool(event.get('dirty')),
            'first_at_known': event.get('first_at_known', True), 'last_at_known': event.get('last_at_known', True),
            'pending_review': bool(event.get('pending_review')),
            'pending_stages': sum(r.get('state') not in ('committed', 'superseded') for r in stage_rows),
            'belief_history': event.get('belief_history') or brain_events.belief_history(committed),
            'related': [{'event_id': r['event_id'], 'title': r.get('title'), 'last_at': r.get('last_at')} for r in related if r and self.visible(r)],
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
        story, evidence = event.get('story') or render_stages(stages), self._evidence_by_stage(chunk)
        lines = [
            f"{event.get('title') or event_id}",
            f"{event.get('status')} · {str(event.get('first_at') or '')[:16]} → {str(event.get('last_at') or '')[:16]}"
            + ('' if event.get('first_at_known', True) and event.get('last_at_known', True) else '（有日期未知的段）'),
            f"stages {offset + 1}-{offset + len(chunk)} of {len(stages)}" if chunk else f"stages {len(stages)}", '',
            *(['（故事还在整理；阶段已经完整保存，稍后会重试。）', ''] if event.get('story_pending') else []),
            *([story, '', '— stages —'] if offset == 0 else ['— stages —']),
        ]
        for stage in chunk:
            stamp = str(stage.get('at'))[:16] if stage.get('at_known', True) else f"日期未知（记于 {str(stage.get('saved_at') or '')[:16]}）"
            lines.append(f"- [{stage.get('stage_id')}] {stamp} {stage.get('text')}")
            if isinstance(src := stage.get('source'), dict) and src:
                span = ' → '.join(str(src[k])[:16] for k in ('from', 'to') if src.get(k))
                lines.append(f"  source: {src.get('kind') or 'unknown'}" + (f" {span}" if span else '') + (f" ({src['count']} 条)" if src.get('count') else ''))
            if stage.get('why'):
                lines.append(f"  why I remembered: {stage['why']}")
            if stage.get('interpretation'):
                lines.append(f"  his reading: {stage['interpretation']}")
            extra = stage.get('facts') if isinstance(stage.get('facts'), dict) else {}
            if extra.get('files') or extra.get('numbers'):
                lines.append(f"  facts: {', '.join((extra.get('files') or []) + (extra.get('numbers') or []))[:300]}")
            lines.extend(format_timeline_evidence(p) for p in evidence.get(stage.get('stage_id'), []))
        next_offset = offset + len(chunk) if offset + len(chunk) < len(stages) else None
        lines.append('' if next_offset is None else f"… 下一段从 offset={next_offset} 继续")
        return '\n'.join(lines), next_offset, len(stages)

    def compose(self, stages, fallback, event=None):
        event = event or {}
        existing = event.get('story') or ''
        if not stages or self.model is None:
            # Keep pending=True if an existing story or pending review awaits model synthesis.
            if not existing and not event.get('story_pending'):
                return fallback, 'composed', False
            return existing or fallback, event.get('story_source'), True
        review, covered = not existing or event.get('story_pending'), set(event.get('story_coverage') or ())
        fresh = stages if review else [r for r in stages if r.get('stage_id') not in covered]
        rows = [{**r, '_story_topic': event.get('title')} for r in (fresh or stages)]
        historical = self._grouped_stage_evidence(r for r in rows if '_evidence' not in r)
        for row in rows:
            row['nearby_records'] = self._story_records(row.pop('_evidence', historical.get(row.get('stage_id'), [])))
        story = self._merge_many(rows, existing, self._story_budget(len(existing)), review=review)
        if not story:
            return existing or fallback, event.get('story_source') or 'composed', True
        return story, 'model+merge' if existing else 'model', False

    def stage_evidence(self, stage):
        try:
            collected = self._capture_evidence(stage)
        except Exception:
            collected = []
        explicit_quotes = self._explicit_user_quotes(stage)
        cited = {q['message_id'] for q in explicit_quotes}
        collected = [r for r in collected if r.get('kind') != 'chat' or r.get('message_id') not in cited]
        evidence = ([it for it in collected if it['kind'] != 'chat']
                    + [dict(q, kind='chat', role='user') for q in explicit_quotes]
                    + [it for it in collected if it['kind'] == 'chat'])
        return collected, explicit_quotes, evidence

    def _explicit_user_quotes(self, stage):
        source = stage.get('source') if isinstance(stage.get('source'), dict) else {}
        wanted = {it for it in (source.get('message_ids') or []) if isinstance(it, str) and it}
        live = LearnedEvidence.chat_index(self.store.root / self.cfg.id / 'chat.jsonl', ids=wanted) or {}
        return [{'message_id': mid, 'speaker': 'user', 'text': ' '.join(row['text'].split())}
                for mid, row in live.items()]

    def _story_records(self, items):
        records, seen = [], set()
        for it in items:
            kind, text = it.get('kind'), it.get('text')
            if not text or kind not in ('chat', 'tool', 'autonomy'):
                continue
            if kind == 'tool' and (not it.get('tool') or is_memory_tool_record(it)):
                continue
            key = (kind, it.get('message_id') or (it.get('at'), text))
            if key in seen:
                continue
            seen.add(key)
            rec = {'kind': kind, 'at': it.get('at'), 'text': redact_event_evidence_text(text)[:self.settings['evidence_chars']],
                   **({'outer_sender': it.get('role') or 'unknown'} if kind == 'chat' else {}),
                   **({'tool': recorded_tool_name(it), 'state': it.get('state')} if kind == 'tool' else {})}
            records.append(rec)
            if len(records) >= self.settings['evidence_items']:
                break
        return records

    def _story_budget(self, existing_chars=0):
        budget = int(self.settings.get('story_batch_chars') or 12000)
        if max_input := int((self.cfg.provider or {}).get('max_input_tokens') or 0):
            budget = min(budget, max_input - _tokens_for_chars(existing_chars) - 4000)
        return max(1000, budget)

    def _merge_many(self, stages, previous, budget=None, *, review=False):
        batches = self._story_batches(stages, budget)
        draft_tokens = None
        if review and previous and len(batches) > 1:
            max_input_tokens = int((self.cfg.provider or {}).get('max_input_tokens') or 0)
            if max_input_tokens > 0:
                # Reserve half of the remaining window for intermediate drafts so the final review fits safely.
                last_msgs = self._story_messages(previous, batches[-1], review=True, earlier_stage_draft=' ')
                candidate_msgs = (last_msgs, *(self._story_messages(' ', chunk) for chunk in batches[1:-1]))
                room = max_input_tokens - max(estimate_request_tokens(msgs) for msgs in candidate_msgs)
                draft_tokens = room // 2
                if draft_tokens <= 0:
                    return ''
        story = '' if review else previous
        for idx, chunk in enumerate(batches):
            is_final_review = bool(review and previous and idx == len(batches) - 1)
            if is_final_review:
                story = self._merge_story_chunk(previous, chunk, review=True, earlier_stage_draft=story)
            else:
                story = self._merge_story_chunk(story, chunk, output_limit=draft_tokens)
            if not story:
                return ''
        return story

    def _story_batches(self, stages, budget=None):
        budget, pieces = max(1000, int(budget or self.settings.get('story_batch_chars') or 12000)), []
        for stage in stages:
            text = str(stage.get('text') or '')
            if len(text) <= budget:
                pieces.append(dict(stage))
                continue
            parts = narrative_parts(text, budget)
            for idx, part in enumerate(parts):
                piece = {**stage, 'text': part, 'part': f'{idx + 1}/{len(parts)}'}
                if idx:
                    piece.pop('interpretation', None)
                    piece.pop('nearby_records', None)
                pieces.append(piece)
        batches, current, used = [], [], 0
        for piece in pieces:
            size = len(str(piece.get('text') or '')) + (len(json.dumps(piece['nearby_records'], ensure_ascii=False)) if piece.get('nearby_records') else 0)
            if current and used + size > budget:
                batches.append(current)
                current, used = [], 0
            current.append(piece)
            used += size
        if current:
            batches.append(current)
        return batches

    def _story_tokens(self, chunk, prior_chars):
        return max(1200, min(8000, _tokens_for_chars(prior_chars + sum(len(str(s.get('text') or '')) for s in chunk))))

    def _story_messages(self, previous, chunk, *, review=False, earlier_stage_draft=''):
        payload = {
            **({'memory_topic': chunk[0]['_story_topic']} if chunk and chunk[0].get('_story_topic') else {}),
            'existing_story': previous, 'review_all_stages': review,
            **({'earlier_stage_draft': earlier_stage_draft} if earlier_stage_draft else {}),
            'stages': [{'at': s.get('at'), 'text': s.get('text'), 'his_reading': s.get('interpretation'),
                        **({'nearby_records': s['nearby_records']} if s.get('nearby_records') else {}),
                        **({'part': s['part']} if s.get('part') else {})} for s in chunk],
            'beliefs': [{'at': s.get('at'), 'belief': s.get('interpretation'), 'valid_from': s.get('at')}
                        for s in chunk if s.get('interpretation')],
        }
        persona = str(getattr(self.cfg, 'persona', '') or '')
        return [{'role': 'system', 'content': prompts.text('memory.event.story.merge' if previous else 'memory.event.story')},
                *([{'role': 'system', 'content': persona}] if persona else []),
                {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)}]

    def _merge_story_chunk(self, previous, chunk, *, review=False, earlier_stage_draft='', output_limit=None):
        messages = self._story_messages(previous, chunk, review=review, earlier_stage_draft=earlier_stage_draft)
        if (limit := int((self.cfg.provider or {}).get('max_input_tokens') or 0)) and estimate_request_tokens(messages) > limit:
            return None
        max_tokens = self._story_tokens(chunk, max(len(previous), len(earlier_stage_draft)))
        output, finish = self._call_story_model(messages, min(max_tokens, output_limit or max_tokens))
        if finish not in (None, 'stop'):
            return None
        result = parse_json_object(output)
        if previous and not review and isinstance(result, dict) and 'story' in result and result['story'] is None:
            return previous
        story = result.get('story') if isinstance(result, dict) else None
        return story.strip() if isinstance(story, str) else None

    def _call_story_model(self, messages, max_tokens):
        try:
            res = self.request_model(messages, 'event-story', max_tokens)
            return (res[0].strip() if isinstance(res[0], str) else ''), (res[4] if len(res) > 4 else None)
        except Exception as exc:
            logging.getLogger(__name__).warning('Event story generation failed (%s)', type(exc).__name__)
            return '', None

    def restore_after_withdrawal(self, event, remaining, base, tail, *, manual, replace_title):
        if manual:
            event.update(story_source='panel', story_coverage=[s['stage_id'] for s in remaining],
                         story_through_id=None, story_pending=False, dirty=False)
            changes = {}
        else:
            story = '\n\n'.join(filter(None, (base, render_stages(tail))))
            source = 'tidy' if event.get('revision_id') and not tail else 'composed'
            event.update(narrative_fields(story, source, False, remaining))
            changes = {'body': self.projection(story)}
        if replace_title:
            event['title'] = changes['title'] = event_title(base or tail[0]['text'])
            first_stage = remaining[0]['stage_id'] if remaining else None
            event['title_source'] = 'panel' if manual else event.get('revision_id') or first_stage
        return changes

    def projection(self, story):
        return story_projection(story, self.settings.get('summary_chars') or 0)

    def _evidence_rows(self, kind, filename, limit, now):
        now = event_clock_time(now)
        cutoff = now - timedelta(minutes=max(1, self.settings['evidence_minutes']))
        try:
            rows = self.store.read_tail(f'{self.cfg.id}/{filename}.jsonl', limit)
        except Exception as exc:
            if kind == 'autonomy':
                logging.getLogger(__name__).warning('autonomy evidence unreadable (%s)', type(exc).__name__)
            return
        if kind == 'autonomy':
            rows = activity_deliveries(self.store, self.cfg, rows)
        for row in rows:
            stamp = event_clock_time(row.get('finished_at') if kind == 'autonomy' else row.get('time'))
            if stamp is None or not cutoff <= stamp <= now:
                continue
            if kind == 'chat':
                if not is_shared_chat_message(row):
                    continue
                if whisper_payload(row.get('content')):
                    row = {**row, 'message_id': message_id_for(row)}
                text = character_chat_text(row.get('content'), row.get('message_id'))
            elif kind == 'autonomy':
                parts = (row.get('result'), row.get('result_reason'), row.get('note', row.get('decision')))
                text = ' '.join(dict.fromkeys(part for part in parts if isinstance(part, str) and part.strip()))
            else:
                if row.get('state') == '已暂缓' and recorded_tool_name(row) == 'bubble_up':
                    continue
                fields = (row.get(k) for k in ('detail', 'path', 'text', 'summary'))
                text = next((part for part in fields if isinstance(part, str) and part.strip()), '')
            if isinstance(text, str) and text.strip():
                yield row, stamp, ' '.join(text.split())

    def evidence_preview(self, now, source=None):
        out = [(stamp, text[:300]) for kind, fname in (('chat', 'chat'), ('autonomy', 'autonomy'), ('tool', 'tools'))
               for row, stamp, text in self._evidence_rows(kind, fname, 20, now) if self._in_source(kind, row, source)]
        return [text for _, text in sorted(out, key=lambda e: e[0])[-self.settings['evidence_items']:]]

    @staticmethod
    def evidence_ledger(stage, collected, explicit_quotes, saved_at):
        sid = stage.get('stage_id')
        at = stage.get('at') or (saved_at.isoformat() if saved_at is not None else '')
        rows = [('stage-evidence', {**it, 'stage_id': sid}) for it in collected]
        resolved = {q['message_id'] for q in explicit_quotes}
        ids = (stage.get('source') or {}).get('message_ids') or []
        if missing := [mid for mid in dict.fromkeys(ids) if mid not in resolved]:
            rows.append(('stage-evidence', {'at': at, 'stage_id': sid, 'kind': 'chat-message-ids',
                                            'message_ids': missing, 'unresolved_message_ids': missing, 'text': ''}))
        rows.extend(('stage-evidence', {'at': at, 'stage_id': sid, 'kind': 'chat', 'role': 'user',
                                        'message_id': q['message_id'], 'text': q['text']}) for q in explicit_quotes)
        return rows

    @staticmethod
    def _in_source(kind, row, source):
        ids = source.get('message_ids') if isinstance(source, dict) else None
        return not ids or kind != 'chat' or (row.get('message_id') or row.get('id')) in ids

    def _capture_evidence(self, stage):
        now = record_time(stage.get('at')) or record_time(stage.get('saved_at')) or datetime.now().astimezone()
        by_kind = {'chat': [], 'tool': [], 'autonomy': []}
        for kind, fname in (('chat', 'chat'), ('tool', 'tools'), ('autonomy', 'autonomy')):
            for row, stamp, text in self._evidence_rows(kind, fname, 40, now):
                if (kind == 'tool' and is_memory_tool_record(row)) or not self._in_source(kind, row, stage.get('source')):
                    continue
                by_kind[kind].append({
                    'kind': kind, 'at': stamp.isoformat(), 'saved_at': datetime.now().astimezone().isoformat(),
                    'message_id': row.get('message_id') or row.get('call_id') or row.get('id') or row.get('started_at'),
                    'text': text[:self.settings['evidence_chars']],
                    **({'role': row['role']} if kind == 'chat' and isinstance(row.get('role'), str) else {}),
                    **({'tool': recorded_tool_name(row), 'state': row.get('state')} if kind == 'tool' else {}),
                })
        limit = max(1, self.settings['evidence_items'])
        user_chat = [it for it in by_kind['chat'] if it.get('role') == 'user']
        pools = (user_chat[-3:] if user_chat else by_kind['chat'][-3:], by_kind['tool'][-2:], by_kind['autonomy'][-1:],
                 list(reversed(sorted(by_kind['chat'] + by_kind['tool'] + by_kind['autonomy'], key=lambda x: x['at']))))
        seen_keys, picked = set(), []
        for pool in pools:
            for item in pool:
                key = (item['kind'], item.get('message_id'), item['at'])
                if key not in seen_keys and len(picked) < limit:
                    seen_keys.add(key)
                    picked.append(item)
        return sorted(picked, key=lambda x: x['at'])
