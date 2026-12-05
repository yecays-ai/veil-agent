"""Compose the story of an event from its committed stages."""
from dataclasses import replace
from datetime import datetime
import json
import logging
import re

from veil import prompts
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
        """A natural narrative from the stages, checked against every stage's dates/numbers/files.

        Normally this merges only the stages after `story_through` into the existing story (Graphiti's
        saga watermark). Every eighth stage it re-derives from all stages so an old omission can return.
        Ticket 421: the material is sent in batches instead of slicing one JSON string, so a long event
        cannot lose its second half. Returns (story, source, through, pending): `pending` means the
        narrative is not finished and must be rebuilt later; the stages are already safe on disk.
        """
        self._model_budget_blocked = False
        if self.model is None or not stages:
            return fallback, 'composed', None, False
        existing = str((event or {}).get('story') or '')
        through = str((event or {}).get('story_through') or '')
        through_id = str((event or {}).get('story_through_id') or '')
        ids = [str(stage.get('stage_id') or '') for stage in stages]
        if through_id and through_id in ids:
            # Ticket 421 review: the watermark follows stage identity, so two stages saved in the same
            # minute still advance it (timestamps can be equal).
            fresh = stages[ids.index(through_id) + 1:]
        else:
            fresh = [stage for stage in stages if not through or str(stage.get('at') or '') > through]
        if not fresh:
            fresh = stages
        full_rederive = bool((event or {}).get('story_pending')) or not existing or len(stages) % 8 == 0
        merge = bool(existing) and not full_rederive
        try:
            max_input = int((self.cfg.provider or {}).get('max_input_tokens') or 0)
        except (TypeError, ValueError):
            max_input = 0
        if merge and max_input and max_input - _tokens_for_chars(len(existing)) - 4000 < 2000:
            # The existing story is part of the request; when it leaves no room for a batch, re-derive
            # from the stages instead of sending an oversized request (ticket 421).
            merge = False
        # Count the story already in the prompt against the same token budget as the new batch.
        budget = self._story_budget(len(existing) if merge else 0)
        if merge:
            merged, pending, last_through = self._merge_many(fresh, existing, budget)
            if merged and not pending:
                return merged, 'model+merge', last_through, False
            if merged:
                # Keep the successfully merged prefix for this pass; retry_dirty rebuilds from scratch.
                return merged, 'model+merge+partial', last_through, True
        merged, pending, last_through = self._merge_many(stages, '', budget)
        if merged and not pending:
            return merged, 'model', last_through, False
        if merged:
            return merged, 'model+partial', last_through, True
        return fallback, 'composed', None, True

    def _story_budget(self, existing_chars=0):
        budget = int(self.settings.get('story_batch_chars') or 12000)
        try:
            max_input = int((self.cfg.provider or {}).get('max_input_tokens') or 0)
        except (TypeError, ValueError):
            max_input = 0
        if max_input:
            budget = min(budget, max(1200, max_input - _tokens_for_chars(existing_chars) - 4000))
        return max(1000, budget)

    def _merge_many(self, stages, previous, budget=None):
        """Weave incremental batches into `previous` when present, or build from scratch in batches."""
        story, through = previous, None
        progressed = pending = False
        for chunk in self._story_batches(stages, budget):
            if not chunk:
                continue
            # P6-S2 review: every accepted merge must still carry the facts already accepted in the
            # story so far, not just this batch's facts. Otherwise a later batch can replace the
            # earlier story while the caller treats the result as the complete narrative.
            carried = [{'text': story, 'facts': facts(story)}] if story else []
            merged = self._merge_story_chunk(story, chunk, carried=carried)
            if merged is None:
                pending = True
                break
            story = merged
            progressed = True
            through = chunk[-1].get('at') or chunk[-1].get('saved_at') or through
        return (story if progressed else ''), pending, through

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
                pieces.append(piece)
        batches, current, used = [], [], 0
        for piece in pieces:
            size = len(str(piece.get('text') or ''))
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

    def _story_tokens(self, chunk):
        material = sum(len(str(stage.get('text') or '')) for stage in chunk)
        return max(1200, min(8000, _tokens_for_chars(material)))

    def _merge_story_chunk(self, previous, chunk, carried=None):
        """Let the model narrate one bounded batch; stored stages remain the factual authority."""
        prompt_id = 'memory.event.story.merge' if previous else 'memory.event.story'
        payload = {
            'existing_story': previous,
            'stages': [{'at': stage.get('at'), 'text': stage.get('text'),
                        'his_reading': stage.get('interpretation'),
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
        max_tokens = self._story_tokens(chunk)
        story, finish = self._call_story_model(messages, max_tokens)
        return story if story and finish != 'length' else None

    def _call_story_model(self, messages, max_tokens):
        reservation = amount = None
        try:
            request_cfg = replace(self.cfg, max_output_tokens=max_tokens)
            reservation, amount = self._reserve_model(request_cfg, 'event-story', messages=messages)
            if reservation is not None and callable(getattr(self.budget, 'mark_dispatched', None)):
                self.budget.mark_dispatched(reservation)
            result = self.model(messages, max_tokens=max_tokens, detail=True)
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
