"""Compose the story of an event from its committed stages."""
from datetime import datetime, timedelta
import json
import logging
import re

from veil import prompts
from veil.brain.content_safety import redact_event_evidence_text
from veil.brain.json_response import parse_json_object
from veil.brain.memory_tool_protocol import is_memory_tool_record
from veil.core.facts import estimate_request_tokens
from veil.brain.storage import brain_events
from veil.brain.storage.brain_read import BrainRead, record_time


def _tokens_for_chars(chars):
    """The module's existing size estimate: about two characters per token."""
    return max(0, int(chars)) // 2

_NUMBER = re.compile(r'(?<![\w.])\d+(?:\.\d+)?(?![\w])(?!\.\d)')

_FILE = re.compile(r'[\w\-. \u4e00-\u9fff]{1,80}\.(?:txt|md|html|svg|png|jpg|json|csv|pdf|py|js|css|docx|xlsx)')

def _extract_date_parts(text):
    """(month, day, year_or_None, span) for every date expression in text.

    Digit boundaries keep a longer number such as ``11-250`` from being read as November 25
    (P6-S2 review); a year written with the date is returned so it can participate in matching.
    """
    text = text or ''
    found = []
    pattern = re.compile(r'(?:(?P<year>\d{4})\s*[-/年]\s*)?'
                         r'(?P<month>\d{1,2})\s*[-/月]\s*(?P<day>\d{1,2})\s*日?')
    for match in pattern.finditer(text):
        start, end = match.span()
        if start and text[start - 1].isdigit():
            continue
        if end < len(text) and text[end].isdigit():
            continue
        month, day = int(match.group('month')), int(match.group('day'))
        if not (1 <= month <= 12 and 1 <= day <= 31):
            continue
        year = int(match.group('year')) if match.group('year') else None
        found.append((month, day, year, (start, end)))
    months = {'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'may': 5, 'jun': 6,
              'jul': 7, 'aug': 8, 'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12}
    for match in re.finditer(r'\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{1,2})\b',
                             text, re.I):
        month = months.get(match.group(1).lower()[:3])
        day = int(match.group(2))
        if month and 1 <= day <= 31:
            found.append((month, day, None, match.span()))
    return found

def facts(text):
    text = text or ''
    dates = [text[start:end].strip() for _m, _d, _y, (start, end) in _extract_date_parts(text)]
    return {'dates': sorted(set(d for d in dates if d)),
            'numbers': sorted(set(_NUMBER.findall(text))),
            'files': sorted(set(match.group(0).strip() for match in _FILE.finditer(text)))}


def preview(text, limit):
    """Show the beginning and latest understanding within a shared character budget."""
    if len(text) <= limit:
        return text
    if limit < 3:
        return ''
    half = limit // 2
    return text[:half] + '…' + text[-(limit - half - 1):]


def format_timeline_evidence(proof):
    text = redact_event_evidence_text(str(proof.get('text') or ''))
    kind = proof.get('kind')
    mid = proof.get('message_id')
    ref = (f' [chat:{mid}]' if kind == 'chat' and text and isinstance(mid, str)
           and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', mid) else '')
    if sender := proof.get('outer_sender'):
        kind = f'{kind}; outer sender: {sender}; quoted authors are separate'
    return f"  evidence ({kind}):{ref} {text[:300]}"


CLOSED_FINISHED = 'finished'


def is_finished(event):
    return bool(event) and event.get('status') == 'closed' and event.get('closed_reason') == CLOSED_FINISHED


def is_retired(event):
    """merged away, or closed because its stages moved elsewhere: no longer a place to write or read."""
    return bool(event) and (event.get('status') == 'merged'
                            or (event.get('status') == 'closed' and not is_finished(event)))


CLOSED_EMPTIED = 'emptied'
_CLOSED_FIELDS = ('closed_at', 'closed_reason', 'closed_why')


def story_edited_after_save(edited_at, event):
    edited, saved = record_time(edited_at), record_time(event.get('last_story_at'))
    return bool(edited and (not saved or edited.astimezone() > saved.astimezone()))


def reopened(event, **fields):
    row = {key: value for key, value in event.items() if key not in _CLOSED_FIELDS}
    row.update(fields)
    row['status'] = 'open'
    return row



def render_stages(stages):
    lines = []
    for stage in stages:
        when = record_time(stage.get('at'))
        if stage.get('at_known') is False:
            stamp = '（日期未知）'
        else:
            stamp = when.strftime('%m-%d %H:%M') if when else ''
        line = f'{stamp} {stage.get("text")}'.strip()
        if stage.get('interpretation'):
            line += f'（他当时理解：{stage["interpretation"]}）'
        lines.append(line)
    return '\n\n'.join(lines)


def story_projection(story, limit):
    text = ' '.join((story or '').split())
    if limit <= 0:
        return text
    limit = max(120, limit)
    if len(text) > limit:
        head = int(limit * 0.65)
        text = text[:head].rstrip() + ' … ' + text[-(limit - head - 3):].lstrip()
    return text[:limit]



def narrative_fields(story, source, pending, stages):
    fields = {'story': story, 'story_source': source, 'story_pending': pending, 'dirty': pending}
    if not pending:
        ids = [row['stage_id'] for row in stages if row.get('stage_id')]
        fields.update(story_coverage=ids, story_through_id=ids[-1] if ids else None,
                      last_story_at=datetime.now().astimezone().isoformat(), pending_review=False)
    return fields


def event_snapshot(db_path, event_id):
    with BrainRead(db_path) as reader:
        db = reader.connection
        db.execute('BEGIN')
        events = brain_events.read_rows(db, 'events', event_id)
        stages = brain_events.read_rows(db, 'event-stages', event_id, stage_scope='committed')
    return next(iter(events), None), brain_events.ordered_stages(stages)


class EventStory:
    def __init__(self, cfg, store, settings, db_path, visible, model, request_model):
        self.cfg, self.store, self.settings = cfg, store, settings
        self.db_path, self.visible = db_path, visible
        self.model, self.request_model = model, request_model

    def read_events(self, table, event_id=None, **filters):
        with BrainRead(self.db_path) as reader:
            return brain_events.read_rows(reader.connection, table, event_id, **filters)

    def read_ledger(self, kind, limit=None, **filters):
        with BrainRead(self.db_path) as reader:
            return brain_events.read_ledger(reader.connection, kind, limit=limit, **filters)

    def event(self, event_id):
        return next(iter(self.read_events('events', event_id)), None) if event_id else None

    def _grouped_stage_evidence(self, stages):
        grouped = {row['stage_id']: [] for row in stages if row.get('stage_id')}
        if grouped:
            for row in self.read_ledger('stage-evidence', stage_ids=list(grouped)):
                grouped[row['stage_id']].append(row)
        return grouped

    def _evidence_by_stage(self, stages):
        return {key: [
            {**{name: row.get(name) for name in ('kind', 'at', 'saved_at', 'message_id', 'text')},
             **({'outer_sender': row['role']} if row.get('kind') == 'chat'
                and row.get('role') in ('user', 'assistant') else {})}
            for row in rows] for key, rows in self._grouped_stage_evidence(stages).items()}

    def detail(self, event_id):
        event = self.event(event_id)
        if event is None or not self.visible(event):
            return None
        stage_rows = self.read_events('event-stages', event_id)
        committed = brain_events.ordered_stages(row for row in stage_rows if row.get('state') == 'committed')
        evidence = self._evidence_by_stage(committed)
        stages = [{**stage, 'evidence': evidence.get(stage.get('stage_id'), [])} for stage in committed]
        with BrainRead(self.db_path) as reader:
            versions = reader.event_versions(event_id, event.get('memory_id'))
        related = [self.event(key) for key in event.get('related_to') or []]
        return {'event_id': event_id, 'memory_id': event.get('memory_id'), 'title': event.get('title'), 'status': event.get('status'),
                'first_at': event.get('first_at'), 'last_at': event.get('last_at'),
                'story': event.get('story') or render_stages(committed), 'confidence': event.get('confidence'),
                'story_source': event.get('story_source'),
                'story_coverage': event.get('story_coverage') or [],
                'story_pending': bool(event.get('story_pending')),
                'dirty': bool(event.get('dirty')),
                'first_at_known': event.get('first_at_known', True),
                'last_at_known': event.get('last_at_known', True),
                'pending_review': bool(event.get('pending_review')),
                'pending_stages': sum(row.get('state') not in ('committed', 'superseded')
                                      for row in stage_rows),
                'belief_history': event.get('belief_history') or brain_events.belief_history(committed),
                'related': [{'event_id': row['event_id'], 'title': row.get('title'), 'last_at': row.get('last_at')}
                            for row in related if row and self.visible(row)],
                'stages': stages,
                'versions': [{'at': row.get('at'), 'old_story': row.get('old_story'),
                              'old_content': row.get('old_content')} for row in versions]}

    def timeline(self, event_id, offset=0, limit=None):
        """The whole story plus one page of stages. offset is a stage index; next_offset is a cursor."""
        event = self.event(event_id)
        if event is None or is_retired(event) or not self.visible(event):
            return None
        stages = brain_events.ordered_stages(self.read_events('event-stages', event_id, stage_scope='committed'))
        try:
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            offset = 0
        page = max(1, int(limit or self.settings['timeline_page']))
        chunk = stages[offset:offset + page]
        story = event.get('story') or render_stages(stages)
        evidence = self._evidence_by_stage(chunk)
        lines = [f"{event.get('title') or event_id}",
                 f"{event.get('status')} · {str(event.get('first_at') or '')[:16]} → {str(event.get('last_at') or '')[:16]}"
                 + ('' if event.get('first_at_known', True) and event.get('last_at_known', True)
                    else '（有日期未知的段）'),
                 f"stages {offset + 1}-{offset + len(chunk)} of {len(stages)}", '']
        if event.get('story_pending'):
            lines += ['（故事还在整理；阶段已经完整保存，稍后会重试。）', '']
        if offset == 0:
            lines += [story, '', '— stages —']
        else:
            lines += ['— stages —']
        for stage in chunk:
            when = stage.get('at')
            stamp = (str(when)[:16] if stage.get('at_known', True)
                     else f"日期未知（记于 {str(stage.get('saved_at') or '')[:16]}）")
            lines.append(f"- [{stage.get('stage_id')}] {stamp} {stage.get('text')}")
            source = stage.get('source') if isinstance(stage.get('source'), dict) else {}
            if source:
                span = ' → '.join(str(source[key])[:16] for key in ('from', 'to') if source.get(key))
                lines.append(f"  source: {source.get('kind') or 'unknown'}"
                             + (f" {span}" if span else '')
                             + (f" ({source['count']} 条)" if source.get('count') else ''))
            if stage.get('why'):
                lines.append(f"  why I remembered: {stage['why']}")
            if stage.get('interpretation'):
                lines.append(f"  his reading: {stage['interpretation']}")
            extra = stage.get('facts') if isinstance(stage.get('facts'), dict) else {}
            if extra.get('files') or extra.get('numbers'):
                lines.append(f"  facts: {', '.join((extra.get('files') or []) + (extra.get('numbers') or []))[:300]}")
            lines.extend(format_timeline_evidence(proof) for proof in evidence.get(stage.get('stage_id'), []))
        next_offset = offset + len(chunk) if offset + len(chunk) < len(stages) else None
        lines.append('' if next_offset is None else f"… 下一段从 offset={next_offset} 继续")
        return '\n'.join(lines), next_offset, len(stages)

    def compose(self, stages, fallback, event=None):
        """Keep the current revision as input even when reviewing all stages."""
        event = event or {}
        existing = event.get('story') or ''
        if not stages or self.model is None:
            if not existing and not event.get('story_pending'):
                return fallback, 'composed', False
            return existing or fallback, event.get('story_source'), True
        review = not existing or event.get('story_pending')
        covered = set(event.get('story_coverage') or ())
        fresh = stages if review else [row for row in stages if row.get('stage_id') not in covered]
        rows = [{**row, '_story_topic': event.get('title')} for row in (fresh or stages)]
        historical = self._grouped_stage_evidence(row for row in rows if '_evidence' not in row)
        for row in rows:
            items = row.pop('_evidence', historical.get(row.get('stage_id'), []))
            row['nearby_records'] = self._story_records(items)
        story = self._merge_many(
            rows, existing, self._story_budget(len(existing)), review=review)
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
        evidence = [item for item in collected if item['kind'] != 'chat']
        evidence.extend(dict(q, kind='chat', role='user') for q in explicit_quotes)
        evidence.extend(item for item in collected if item['kind'] == 'chat')
        return collected, explicit_quotes, evidence

    def _explicit_user_quotes(self, stage):
        source = stage.get('source') if isinstance(stage.get('source'), dict) else {}
        wanted = {item for item in (source.get('message_ids') or [])
                  if isinstance(item, str) and item}
        if not wanted:
            return []
        try:
            rows = self.store.read_incremental(f'{self.cfg.id}/chat.jsonl')
        except Exception:
            return []
        quotes = []
        for row in rows:
            message_id = row.get('message_id') or row.get('id')
            text = row.get('content') or row.get('text')
            if (message_id in wanted and row.get('role') == 'user'
                    and isinstance(text, str) and text.strip()):
                quotes.append({'message_id': message_id, 'speaker': 'user',
                               'text': ' '.join(text.split())})
        return quotes

    def _story_records(self, items):
        records, seen = [], set()
        for item in items:
            kind = item.get('kind')
            text = item.get('text')
            if (not text or kind not in ('chat', 'tool', 'autonomy')
                    or (kind == 'tool' and (not item.get('tool') or is_memory_tool_record(item)))):
                continue
            key = (kind, item.get('message_id') or (item.get('at'), text))
            if key in seen:
                continue
            seen.add(key)
            record = {'kind': kind, 'at': item.get('at'),
                      'text': redact_event_evidence_text(text)[:self.settings['evidence_chars']]}
            if kind == 'chat':
                record['outer_sender'] = item.get('role') or 'unknown'
            elif kind == 'tool':
                record.update(tool=item.get('tool'), state=item.get('state'))
            records.append(record)
            if len(records) >= self.settings['evidence_items']:
                break
        return records

    def _story_budget(self, existing_chars=0):
        budget = int(self.settings.get('story_batch_chars') or 12000)
        max_input = int((self.cfg.provider or {}).get('max_input_tokens') or 0)
        if max_input:
            budget = min(budget, max_input - _tokens_for_chars(existing_chars) - 4000)
        return max(1000, budget)

    def _merge_many(self, stages, previous, budget=None, *, review=False):
        batches = self._story_batches(stages, budget)
        draft_tokens = None
        if review and previous and len(batches) > 1 and (limit := int((self.cfg.provider or {}).get('max_input_tokens') or 0)):
            last = self._story_messages(previous, batches[-1], review=True, earlier_stage_draft=' ')
            middle = (self._story_messages(' ', chunk) for chunk in batches[1:-1])
            room = limit - max(estimate_request_tokens(messages) for messages in (last, *middle))
            # Returned prose is JSON-encoded again as input. Leave room for that expansion.
            draft_tokens = room // 2
            if draft_tokens <= 0:
                return ''
        # Rebuild from retained stages first. Only the last batch can judge the old revision
        # against the retained material instead of dropping a correction before its stage arrives.
        story = '' if review else previous
        for index, chunk in enumerate(batches):
            if review and previous and index == len(batches) - 1:
                story = self._merge_story_chunk(previous, chunk, review=True, earlier_stage_draft=story)
            elif draft_tokens is not None:
                story = self._merge_story_chunk(story, chunk, output_limit=draft_tokens)
            else:
                story = self._merge_story_chunk(story, chunk)
            if not story:
                return ''
        return story

    def _story_batches(self, stages, budget=None):
        """Stage groups small enough for one request. An oversized stage is split at paragraph/sentence
        boundaries and marked with its part number; nothing is dropped and no JSON is ever cut."""
        budget = int(budget or self.settings.get('story_batch_chars') or 12000)
        budget = max(1000, budget)
        pieces = []
        for stage in stages:
            text = str(stage.get('text') or '')
            if len(text) <= budget:
                pieces.append(dict(stage))
                continue
            parts = self._split_text(text, budget)
            for index, part in enumerate(parts):
                piece = {**stage, 'text': part, 'facts': facts(part),
                         'part': f'{index + 1}/{len(parts)}'}
                if index:
                    piece.pop('interpretation', None)
                    piece.pop('nearby_records', None)
                pieces.append(piece)
        batches, current, used = [], [], 0
        for piece in pieces:
            size = len(str(piece.get('text') or ''))
            if piece.get('nearby_records'):
                size += len(json.dumps(piece['nearby_records'], ensure_ascii=False))
            if current and used + size > budget:
                batches.append(current)
                current, used = [], 0
            current.append(piece)
            used += size
        if current:
            batches.append(current)
        return batches

    @staticmethod
    def _split_text(text, budget):
        """Whole paragraphs first, then whole sentences; only a single sentence over budget is cut."""
        parts, current = [], ''
        for block in (text or '').split('\n'):
            block = block.strip()
            if not block:
                continue
            if len(current) + len(block) + 1 <= budget:
                current = f'{current}\n{block}'.strip()
                continue
            if current:
                parts.append(current)
                current = ''
            if len(block) <= budget:
                current = block
                continue
            for sentence in re.split(r'(?<=[。！？.!?])\s*', block):
                if not sentence:
                    continue
                if len(current) + len(sentence) <= budget:
                    current += sentence
                else:
                    if current:
                        parts.append(current)
                    while len(sentence) > budget:
                        parts.append(sentence[:budget])
                        sentence = sentence[budget:]
                    current = sentence
        if current:
            parts.append(current)
        return parts or [text[:budget]]

    def _story_tokens(self, chunk, prior_chars):
        material = prior_chars + sum(len(str(stage.get('text') or '')) for stage in chunk)
        return max(1200, min(8000, _tokens_for_chars(material)))

    def _story_messages(self, previous, chunk, *, review=False, earlier_stage_draft=''):
        prompt_id = 'memory.event.story.merge' if previous else 'memory.event.story'
        payload = {
            **({'memory_topic': chunk[0]['_story_topic']} if chunk and chunk[0].get('_story_topic') else {}),
            'existing_story': previous,
            'review_all_stages': review,
            **({'earlier_stage_draft': earlier_stage_draft} if earlier_stage_draft else {}),
            'stages': [{'at': stage.get('at'), 'text': stage.get('text'),
                        'his_reading': stage.get('interpretation'),
                        **({'nearby_records': stage['nearby_records']} if stage.get('nearby_records') else {}),
                        **({'part': stage['part']} if stage.get('part') else {})} for stage in chunk],
            'beliefs': [{'at': stage.get('at'), 'belief': stage.get('interpretation'),
                         'valid_from': stage.get('at')}
                        for stage in chunk if stage.get('interpretation')],
        }
        persona = str(getattr(self.cfg, 'persona', '') or '')
        messages = [{'role': 'system', 'content': prompts.text(prompt_id)}]
        if persona:
            messages.append({'role': 'system', 'content': persona})
        messages.append({'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)})
        return messages

    def _merge_story_chunk(self, previous, chunk, *, review=False, earlier_stage_draft='', output_limit=None):
        """Let the model narrate one bounded batch; stored stages remain the factual authority."""
        messages = self._story_messages(previous, chunk, review=review, earlier_stage_draft=earlier_stage_draft)
        limit = int((self.cfg.provider or {}).get('max_input_tokens') or 0)
        if limit and estimate_request_tokens(messages) > limit:
            return None
        prior_chars = max(len(previous), len(earlier_stage_draft))
        max_tokens = self._story_tokens(chunk, prior_chars)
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
            result = self.request_model(messages, 'event-story', max_tokens)
            output = result[0]
            return (output.strip() if isinstance(output, str) else ''), result[4] if len(result) > 4 else None
        except Exception:
            return '', None

    def projection(self, story):
        return story_projection(story, self.settings.get('summary_chars') or 0)

    def _evidence_rows(self, kind, filename, limit, now):
        cutoff = now - timedelta(minutes=max(1, self.settings['evidence_minutes']))
        try:
            rows = self.store.read_tail(f'{self.cfg.id}/{filename}.jsonl', limit)
        except Exception as exc:
            if kind == 'autonomy':
                logging.getLogger(__name__).warning('autonomy evidence unreadable (%s)', type(exc).__name__)
            return
        for row in rows:
            stamp = record_time(row.get('finished_at') if kind == 'autonomy' else row.get('time'))
            if stamp is None or not cutoff <= stamp <= now:
                continue
            keys = ('result', 'result_reason', 'note', 'decision') if kind == 'autonomy' else (
                ('content',) if kind == 'chat' else ('detail', 'path', 'text', 'summary'))
            texts = tuple(dict.fromkeys(row[k] for k in keys if isinstance(row.get(k), str) and row[k].strip()))
            if texts:
                yield row, stamp, ' '.join((' '.join(texts) if kind == 'autonomy' else texts[0]).split())

    def evidence_preview(self, now, source=None):
        out = [(stamp, text[:300]) for kind, filename in (('chat', 'chat'), ('autonomy', 'autonomy'), ('tool', 'tools'))
               for row, stamp, text in self._evidence_rows(kind, filename, 20, now)
               if self._in_source(kind, row, source)]
        return [text for _, text in sorted(out, key=lambda entry: entry[0])[-self.settings['evidence_items']:]]

    @staticmethod
    def evidence_ledger(stage, collected, explicit_quotes, saved_at):
        """Store each original citation under the stage; current ownership is resolved on read."""
        stage_id = stage.get('stage_id')
        at = stage.get('at') or (saved_at.isoformat() if saved_at is not None else '')
        rows = [('stage-evidence', {**item, 'stage_id': stage_id})
                for item in collected]
        explicit_ids = ((stage.get('source') or {}).get('message_ids')
                        if isinstance(stage.get('source'), dict) else [])
        if explicit_ids:
            resolved_ids = {item['message_id'] for item in explicit_quotes}
            rows.append(('stage-evidence', {
                'at': at, 'stage_id': stage_id, 'kind': 'chat-message-ids',
                'message_ids': list(dict.fromkeys(explicit_ids)),
                'unresolved_message_ids': [mid for mid in dict.fromkeys(explicit_ids)
                                           if mid not in resolved_ids],
                'text': ''}))
            for quote in explicit_quotes:
                rows.append(('stage-evidence', {
                    'at': at, 'stage_id': stage_id, 'kind': 'chat',
                    'role': 'user', 'message_id': quote['message_id'], 'text': quote['text']}))
        return rows

    @staticmethod
    def _in_source(kind, row, source):
        ids = source.get('message_ids') if isinstance(source, dict) else None
        return not ids or kind != 'chat' or (row.get('message_id') or row.get('id')) in ids

    def _capture_evidence(self, stage):
        now = record_time(stage.get('at')) or record_time(stage.get('saved_at')) or datetime.now().astimezone()
        by_kind = {'chat': [], 'tool': [], 'autonomy': []}
        for kind, filename in (('chat', 'chat'), ('tool', 'tools'), ('autonomy', 'autonomy')):
            for row, stamp, text in self._evidence_rows(kind, filename, 40, now):
                if (kind == 'tool' and is_memory_tool_record(row)) or not self._in_source(kind, row, stage.get('source')):
                    continue
                item = {'kind': kind, 'at': stamp.isoformat(),
                        'saved_at': datetime.now().astimezone().isoformat(),
                        'message_id': row.get('message_id') or row.get('call_id') or row.get('id') or row.get('started_at'),
                        'text': text[:self.settings['evidence_chars']]}
                if kind == 'chat' and isinstance(row.get('role'), str):
                    item['role'] = row['role']
                if kind == 'tool':
                    item.update(tool=row.get('canonical_name') or row.get('tool'), state=row.get('state'))
                by_kind[kind].append(item)
        limit = max(1, self.settings['evidence_items'])
        user_chat = [item for item in by_kind['chat'] if item.get('role') == 'user']
        chat_pick = (user_chat[-3:] if user_chat else by_kind['chat'][-3:])
        seen_keys = set()
        picked = []
        for pool in (chat_pick, by_kind['tool'][-2:], by_kind['autonomy'][-1:]):
            for item in pool:
                key = (item['kind'], item.get('message_id'), item['at'])
                if key not in seen_keys and len(picked) < limit:
                    seen_keys.add(key)
                    picked.append(item)
        rest = sorted(by_kind['chat'] + by_kind['tool'] + by_kind['autonomy'], key=lambda x: x['at'])
        for item in reversed(rest):
            if len(picked) >= limit:
                break
            key = (item['kind'], item.get('message_id'), item['at'])
            if key not in seen_keys:
                seen_keys.add(key)
                picked.append(item)
        return sorted(picked, key=lambda x: x['at'])
