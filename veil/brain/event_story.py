"""Compose the story of an event from its committed stages."""
from dataclasses import replace
from datetime import datetime
import json
import logging
import re

from veil import prompts
from veil.brain.content_safety import redact_event_evidence_text
from veil.brain.json_response import parse_json_object
from veil.brain.memory_tool_protocol import is_memory_tool_record
from veil.core.facts import estimate_request_tokens
from veil.brain.storage import brain_events
from veil.core.agent_types import UserError


def _tokens_for_chars(chars):
    """The module's existing size estimate: about two characters per token."""
    return max(0, int(chars)) // 2

_NUMBER = re.compile(r'(?<![\w.])\d+(?:\.\d+)?(?![\w])(?!\.\d)')

_FILE = re.compile(r'[\w\-. \u4e00-\u9fff]{1,80}\.(?:txt|md|html|svg|png|jpg|json|csv|pdf|py|js|css|docx|xlsx)')

def _when(value):
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None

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


class EventStory:
    def _story(self, event_id, extra=None):
        lines = []
        for stage in self.stages(event_id) + ([extra] if extra else []):
            when = _when(stage.get('at'))
            if stage.get('at_known') is False:
                stamp = '（日期未知）'
            else:
                stamp = when.strftime('%m-%d %H:%M') if when else ''
            line = f'{stamp} {stage.get("text")}'.strip()
            if stage.get('interpretation'):
                line += f'（他当时理解：{stage["interpretation"]}）'
            lines.append(line)
        return '\n\n'.join(lines)

    def _write_story(self, stages, fallback, event=None):
        """Keep the current revision as input even when reviewing all stages."""
        self._model_budget_blocked = False
        event = event or {}
        existing = event.get('story') or ''
        if not stages or self.model is None:
            if not existing and not event.get('story_pending'):
                return fallback, 'composed', None, False
            return existing or fallback, event.get('story_source'), event.get('story_through'), True
        review = not existing or event.get('story_pending')
        covered = set(event.get('story_coverage') or ())
        fresh = stages if review else [row for row in stages if row.get('stage_id') not in covered]
        rows = [{**row, '_story_topic': event.get('title')} for row in (fresh or stages)]
        historical = {row['stage_id']: [] for row in rows if '_evidence' not in row and row.get('stage_id')}
        if historical:
            for item in self.store.read(self.evidence_path):
                if item.get('stage_id') in historical:
                    historical[item['stage_id']].append(item)
        for row in rows:
            items = row.pop('_evidence', historical.get(row.get('stage_id'), []))
            row['nearby_records'] = self._story_records(items)
        story, pending, through = self._merge_many(
            rows, existing, self._story_budget(len(existing)), review=review)
        if pending or not story:
            return existing or fallback, event.get('story_source') or 'composed', event.get('story_through'), True
        return story, 'model+merge' if existing else 'model', through, False

    def _story_evidence_for_stage(self, stage):
        try:
            collected = self._capture_evidence(stage, persist=False)
        except Exception:
            collected = []
        explicit_quotes = self._explicit_user_quotes(stage)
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
            rows = self.store.read(f'{self.cfg.id}/chat.jsonl')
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
                return '', True, None
        # Rebuild from retained stages first. Only the last batch can judge the old revision
        # against the retained material instead of dropping a correction before its stage arrives.
        story, through = ('' if review else previous), None
        for index, chunk in enumerate(batches):
            if review and previous and index == len(batches) - 1:
                story = self._merge_story_chunk(previous, chunk, review=True, earlier_stage_draft=story)
            elif draft_tokens is not None:
                story = self._merge_story_chunk(story, chunk, output_limit=draft_tokens)
            else:
                story = self._merge_story_chunk(story, chunk)
            if not story:
                return '', True, None
            through = chunk[-1].get('at') or chunk[-1].get('saved_at') or through
        return story, False, through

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
                         'valid_from': stage.get('at'), 'invalid_at': stage.get('invalid_at')}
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
        reservation = amount = None
        try:
            request_cfg = replace(self.cfg, max_output_tokens=max_tokens)
            reservation, amount = self._reserve_model(request_cfg, 'event-story', messages=messages)
            if reservation is not None and callable(getattr(self.budget, 'mark_dispatched', None)):
                self.budget.mark_dispatched(reservation)
            provider = request_cfg.provider
            thinking = ({'thinking': 'disabled'} if provider.get('model') == 'deepseek-flash'
                        and (provider.get('base_url') or '').rstrip('/') in
                        ('https://api.deepseek.com', 'https://api.deepseek.com/v1') else {})
            result = self.model(messages, max_tokens=max_tokens, detail=True, **thinking)
            output = result[0] if isinstance(result, tuple) else result
            finish = result[4] if isinstance(result, tuple) and len(result) > 4 else None
            if reservation is not None:
                try:
                    prompt_tokens = int(result[1]) if isinstance(result, tuple) and len(result) > 1 else 0
                    completion_tokens = int(result[2]) if isinstance(result, tuple) and len(result) > 2 else 0
                    # Same fix as event grouping: pass the provider's CacheUsage / None through;
                    # Budget.settle normalises both and keeps the reservation consistent.
                    cached_tokens = result[3] if isinstance(result, tuple) and len(result) > 3 else None
                    self.budget.settle(reservation, request_cfg, prompt_tokens, completion_tokens,
                                       cached_tokens, accounting='event-story',
                                       category=self.cost_category or 'event-story')
                except UserError:
                    if callable(getattr(self.budget, 'settle_estimate', None)):
                        try:
                            self.budget.settle_estimate((reservation, amount),
                                                        accounting='event-story-usage-invalid')
                        except Exception as exc:
                            logging.getLogger(__name__).warning(
                                'event story usage-invalid accounting failed (%s)', type(exc).__name__)
                except Exception as exc:
                    logging.getLogger(__name__).warning('event story cost settlement failed (%s)', type(exc).__name__)
            return ((output or '').strip() if isinstance(output, str) else ''), finish
        except Exception as exc:
            # Same settlement as _model_choose: a request that may have been dispatched must not leave
            # its reservation unsettled when the call raises.
            from veil.core.agent_types import RequestNotSent
            if reservation is not None:
                if isinstance(exc, RequestNotSent) and callable(getattr(self.budget, 'release_not_sent', None)):
                    try:
                        self.budget.release_not_sent(reservation)
                    except Exception as rel_exc:
                        logging.getLogger(__name__).warning(
                            'event story release_not_sent failed (%s)', type(rel_exc).__name__)
                elif callable(getattr(self.budget, 'settle_estimate', None)):
                    try:
                        self.budget.settle_estimate((reservation, amount), accounting='event-story-failed')
                    except Exception as settle_exc:
                        logging.getLogger(__name__).warning(
                            'event story failure accounting failed (%s)', type(settle_exc).__name__)
            return '', None

    def _belief_history(self, event_id, extra=None):
        return brain_events.belief_history(self.stages(event_id) + ([extra] if extra else []))

    def _related_events(self, event_id):
        event = self.events().get(event_id) or {}
        mine = set(event.get('entities') or [])
        scored = []
        for other in self.events().values():
            if other.get('event_id') == event_id or other.get('status') == 'merged' or not self._visible(other):
                continue
            shared = len(mine & set(other.get('entities') or []))
            if shared:
                scored.append((shared, other['event_id']))
        scored.sort(reverse=True)
        return [key for _, key in scored[:3]]

    def _projection(self, story):
        text = ' '.join((story or '').split())
        limit = int(self.settings.get('summary_chars') or 0)
        if limit <= 0:
            return text
        limit = max(120, limit)
        if len(text) > limit:
            head = int(limit * 0.65)
            text = text[:head].rstrip() + ' … ' + text[-(limit - head - 3):].lstrip()
        return text[:limit]
