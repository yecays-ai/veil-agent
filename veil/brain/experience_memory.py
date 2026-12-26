"""Role-local experience memory from visible chat, with versioned rewrites and durable recovery."""
import hashlib
import json
import logging
import sqlite3
import threading
from datetime import datetime, timedelta
from decimal import Decimal

from veil import prompts
from veil.brain.background_tick import PeriodicBackgroundTick
from veil.brain.consolidation_state import _sha, experience_cap, load_experience_settings as load_settings
from veil.brain.content_safety import contains_secret
from veil.brain.event_story import preview
from veil.brain.memory_agent import record_memory, revise_memory
from veil.brain.recall.brain_retrieval import SEARCH_SPARE_HITS
from veil.brain.recent_experiences import ExperienceRecoveryMixin, FAILURE_LEDGER, REVIEW_LEDGER, visible_chat
from veil.brain.storage.brain_authority import ProjectionLocked, Sidecar
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.brain_read import BrainRead, aware_record_time
from veil.brain.storage.brain_writer import WriteConflict
from veil.brain.storage.primitives import load_json_dict, parse_json_object
from veil.core.agent_types import BudgetExceeded, RequestFailed, UserError, character_name, format_cny, message_id_for, user_name
from veil.core.facts import conservative_token_ratio, estimate_request_tokens, native_token_limits
from veil.core.model_settings import request_config

__all__ = ['COST_CATEGORY', 'ExperienceMemory', 'experience_cap', 'load_settings']
COST_CATEGORY = 'experience_memory'
COST_ACCOUNTING = 'experience-memory'
TICK_SECONDS = 300
MAX_ENTRIES = 2
MAX_UPDATES = 3
TITLE_CHARS = 60
MESSAGE_CHARS = 1500
REQUEST_CHARS = 12000
MAX_OUTPUT_TOKENS = 8000
FAILURES_KEPT = 20
FAILURE_CHARS = 4000
BACKOFF = (timedelta(minutes=30), timedelta(hours=2))
CANDIDATES = 12
LIBRARY_QUERIES = 4
LIBRARY_QUERY_CHARS = 800
LIBRARY_HITS = 6
STAGE_HITS = 4
OWN_SAVES = 3
BACKFILL = timedelta(days=3)
CONTEXT_HEADING = prompts.text('memory.experience.heading')


class ExperienceCutOff(UserError):
    pass


class ExperienceMemory(ExperienceRecoveryMixin):
    def __init__(self, cfg, store, budget, model, chat_path, memory, settings):
        self.cfg, self.store, self.budget, self.model = cfg, store, budget, model
        self.chat_path, self.memory, self.settings = chat_path, memory, settings
        self.path, self.switch_path, self.failures_path = f'{cfg.id}/{REVIEW_LEDGER}', f'{cfg.id}/experience-memory.json', f'{cfg.id}/{FAILURE_LEDGER}'
        self._retried, self._failure_context, self._lock = 0, None, threading.Lock()
        self._scheduler = PeriodicBackgroundTick(f'{cfg.id}-experience-memory', TICK_SECONDS, self.tick)
        self.events = memory.event_memory(model) if memory is not None else None
        self.sidecar = self.events.sidecar if self.events is not None else Sidecar(store, cfg.id, budget.clock)
        if getattr(self.budget, 'reconcile_unsettled', None):
            self.budget.reconcile_unsettled({COST_ACCOUNTING}, character=cfg.id)

    # --- Lan's switch -------------------------------------------------------------------------
    def enabled(self):
        state = load_json_dict(self.store.root / self.switch_path)
        return state['enabled'] if state and type(state.get('enabled')) is bool else bool(self.settings['enabled'])

    def set_enabled(self, enabled):
        with self._lock:
            self.store.replace(self.switch_path, {'enabled': bool(enabled), 'daily_budget_cny': str(self._daily_cap())})
            return self.enabled()

    def set_daily_budget(self, amount):
        try:
            cap = Decimal(str(amount))
        except (ArithmeticError, ValueError):
            raise ValueError('经历整理每日上限要填数字。') from None
        if not cap.is_finite() or not 0 <= cap <= 1000:
            raise ValueError('经历整理每日上限需在 0 到 1000 元之间。')
        with self._lock:
            self.store.replace(self.switch_path, {'enabled': self.enabled(), 'daily_budget_cny': format_cny(cap)})
            self.settings['daily_budget_cny'] = cap
        return cap

    def _daily_cap(self):
        return experience_cap(self.store, self.switch_path, Decimal(str(self.settings['daily_budget_cny'])))

    def start(self):
        self._scheduler.start()

    def stop(self):
        self._scheduler.stop()

    def tick(self, stopped=lambda: False):
        if stopped():
            return
        started = self._now()
        try:
            self.run_if_due()
        except Exception as exc:
            try:
                last = next((r for r in reversed(self._events()) if r.get('kind') == 'error'), {})
                if (aware_record_time(last.get('time')) or started - timedelta(seconds=1)) < started.replace(microsecond=0):
                    self.store.append(self.path, {'kind': 'error', 'reason': type(exc).__name__,
                                                  'detail': '后台循环未完成', 'time': self.budget.clock()})
            except Exception:
                logging.getLogger(__name__).exception('Experience maintenance fault could not be recorded')

    def _event_maintenance(self):
        try:
            return self.events.dream_pass('tidy') if self.events else 0
        except (OSError, sqlite3.Error, UserError, ValueError) as exc:
            logging.getLogger(__name__).warning('Event maintenance failed (%s)', type(exc).__name__)
            return 0

    def _now(self):
        return aware_record_time(self.budget.clock()) or datetime.now().astimezone()

    def _events(self):
        return self.store.read_incremental(self.path)

    def _cursor(self, rows, events):
        for event in reversed(events):
            if event.get('kind') not in ('checkpoint', 'start'):
                continue
            mid = event.get('through_message_id')
            next_id = event.get('next_message_id')
            pos = event.get('through_position')
            if type(pos) is int and 0 <= pos <= len(rows):
                # Trust the saved index only when the surrounding message IDs still match (guards against edits/deletes).
                matches_next = bool(next_id and pos < len(rows) and message_id_for(rows[pos]) == next_id)
                matches_prev = bool(mid and pos > 0 and message_id_for(rows[pos - 1]) == mid)
                if matches_next or matches_prev:
                    return pos
            for wanted, advance in ((next_id, 0), (mid, 1)):
                if isinstance(wanted, str):
                    for i in range(len(rows) - 1, -1, -1):
                        if message_id_for(rows[i]) == wanted:
                            return i + advance
            if anchors := set(event.get('through_anchors') or []):
                end = min(pos, len(rows)) if type(pos) is int and pos >= 0 else len(rows)
                for i in range(end - 1, -1, -1):
                    if message_id_for(rows[i]) in anchors:
                        return i + 1
            if event.get('kind') == 'start':
                if (started := aware_record_time(event.get('time'))) is None:
                    return 0
                cutoff = started - BACKFILL
                return next((i for i, r in enumerate(rows) if (s := aware_record_time(r.get('time'))) is None or s >= cutoff), len(rows))
        if events and any(e.get('kind') == 'checkpoint' for e in events):
            return 0
        cutoff, start = self._now() - BACKFILL, len(rows)
        for i in range(len(rows) - 1, -1, -1):
            if (stamp := aware_record_time(rows[i].get('time'))) is not None and stamp < cutoff:
                break
            start = i
        self.store.append(self.path, {'kind': 'start', 'through_position': start,
                                      'through_message_id': message_id_for(rows[start - 1]) if start else None,
                                      'time': self.budget.clock()})
        return start

    def pending(self, events=None):
        rows = self.store.read_incremental(self.chat_path)
        events = self._events() if events is None else events
        start, progress, out = self._cursor(rows, events), self._chunk_progress(events), []
        for item in visible_chat(rows, start):
            chunks = self._message_chunks(item)
            if (progress and progress.get('message_id') == item['id']
                    and progress.get('version', item['version']) == item['version']):
                chunks = chunks[max(0, int(progress.get('next_chunk') or 0)):]
                if chunks and 0 < (offset := int(progress.get('offset') or 0)) < len(chunks[0]['text']):
                    chunks[0] = dict(chunks[0], text=chunks[0]['text'][offset:], offset=offset)
            out.extend(chunks)
        return out

    def _chunk_progress(self, events):
        for event in reversed(events):
            if event.get('kind') == 'chunk-progress':
                return event
            if event.get('kind') in ('checkpoint', 'start'):
                return event.get('progress')
        return None

    @staticmethod
    def _split_message(text, limit):
        text = str(text or '')
        if len(text) <= limit:
            return [text]
        pieces, rest = [], text
        while len(rest) > limit:
            cut = max([rest.rfind('\n', 0, limit + 1), *(rest.rfind(m, 0, limit + 1) + 1 for m in '。！？.!?')])
            if cut < limit // 3:
                cut = limit
            pieces.append(rest[:cut].rstrip() or rest[:cut])
            rest = rest[cut:].lstrip('\n')
        if rest:
            pieces.append(rest)
        return pieces or [text]

    def _message_chunks(self, item):
        limit = max(200, MESSAGE_CHARS)
        parts = self._split_message(item['text'], limit)
        if len(parts) == 1 and len(item['text']) <= limit:
            return [dict(item, chunk=0, chunks=1)]
        return [{**item, 'text': part, 'chunk': i, 'chunks': len(parts)} for i, part in enumerate(parts)]

    @staticmethod
    def _batch_resume(events):
        return next((e for e in reversed(events)
                     if e.get('kind') in ('checkpoint', 'start') or 'next_batch_limit' in e), {})

    def due(self, pending=None, *, continuation=0):
        if pending is None:
            events = self._events()
            pending, continuation = self.pending(events), self._batch_resume(events).get('next_batch_limit', 0)
        if not pending:
            return ''
        now, chars, idle = self._now(), sum(len(it['text']) for it in pending), self._now() - pending[-1]['time']
        if (chars >= self.settings['min_chars'] or continuation) and idle >= timedelta(minutes=self.settings['idle_minutes']):
            return 'volume' if chars >= self.settings['min_chars'] else 'continuation'
        if chars < self.settings['floor_chars']:
            return ''
        end = datetime.strptime(self.settings['day_end'], '%H:%M').time()
        local_now, last = now.astimezone(pending[-1]['time'].tzinfo), pending[-1]['time']
        if (local_now.date() > last.date() or local_now.time() >= end) and idle >= timedelta(minutes=self.settings['day_end_idle_minutes']):
            return 'day_end'
        return ''

    def retry_at(self, events=None):
        failures = []
        for event in reversed(self._events() if events is None else events):
            if event.get('kind') in ('checkpoint', 'start'):
                break
            if event.get('kind') == 'error':
                failures.append(event)
        last = aware_record_time(failures[0].get('time')) if failures else None
        if last is None:
            return None
        if len(failures) <= len(BACKOFF):
            return last + BACKOFF[len(failures) - 1]
        local = last.astimezone(self._now().tzinfo)
        return datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), tzinfo=local.tzinfo)

    def _record_failure(self, stage, what, **fields):
        try:
            for k in ('output', 'draft'):
                if isinstance(fields.get(k), str):
                    fields[k] = fields[k][:FAILURE_CHARS]
            ctx = ({k: self._failure_context[k] for k in ('source_key', 'covers', 'message_ids') if self._failure_context.get(k)}
                   if isinstance(self._failure_context, dict) else {})
            self.store.append(self.failures_path, {
                'time': self.budget.clock(), 'stage': stage, 'what': what,
                'model': str((self.cfg.provider or {}).get('model') or ''), **ctx, **fields})
            rows = self.store.read(self.failures_path)
            if len(rows) > FAILURES_KEPT:
                self.store.remove_records(self.failures_path, range(len(rows) - FAILURES_KEPT))
        except Exception as exc:
            logging.getLogger(__name__).warning('Experience failure ledger could not be updated (%s)', type(exc).__name__)

    def failures(self):
        try:
            return self.store.read(self.failures_path)
        except Exception:
            return []

    def spent_today(self):
        day, waiting = self.budget.category_totals(self.cfg.id, None, COST_CATEGORY)
        return day + waiting

    def run_if_due(self, force=False):
        if self.memory is None or not self.enabled():
            return 'off'
        self._event_maintenance()
        with self._lock:
            if not self.enabled():
                return 'off'
            events, self._failure_context = self._events(), None
            recovery = self._recover_pending(force=force, rows=events)
            pending = self.pending(events)
            resume = self._batch_resume(events)
            continuation = resume.get('next_batch_limit', 0)
            reason = 'forced' if force and pending else self.due(pending, continuation=continuation)
            if not reason:
                return 'written' if recovery.get('written') else 'not_due'
            if not force and (retry_at := self.retry_at(events)) is not None and self._now() < retry_at:
                return 'waiting'
            cap = min(MAX_OUTPUT_TOKENS, self._request_cfg().max_output_tokens)
            # Small output windows need smaller input batches, even when messages are individually short.
            char_limit = min(resume.get('next_batch_chars', REQUEST_CHARS),
                             max(1, REQUEST_CHARS * cap // MAX_OUTPUT_TOKENS))
            limit = min(continuation or len(pending), max(1, cap // 64))
            batch, used = [], 0
            for item in pending[:limit]:
                if used + len(item['text']) > char_limit:
                    if not batch:
                        # Keep the original chunk index; its partial progress is a character offset.
                        batch.append(dict(item, text=item['text'][:char_limit], partial=True)
                                     if item.get('id') else dict(item))
                    break
                batch.append(dict(item))
                used += len(item['text'])
            more = len(batch) < len(pending) or batch[-1].get('partial')
            try:
                return self._digest(batch, reason, self._events() if recovery['written'] else events,
                                    resume={'next_batch_limit': limit, 'next_batch_chars': char_limit} if more else {})
            finally:
                self._failure_context = None

    def _alive(self, memory_id):
        return self.memory.refresh_visibility(memory_id)

    @staticmethod
    def _event_status(event):
        from veil.brain.event_story import is_finished
        return '' if is_finished(event) else str((event or {}).get('status') or '')

    def _own_saves(self):
        stamp = aware_record_time(self.budget.clock())
        if stamp is None:
            return []
        with BrainRead(self.sidecar.db) as reader:
            return reader.experience_own_saves(stamp - BACKFILL, events=self.events is not None)

    def _search_ids(self, query):
        try:
            hits = self.memory.search(query, limit=3 + SEARCH_SPARE_HITS, rows=True)
            return [key for key, _ in self.memory.context_visible([(h['id'], '') for h in hits])[:3]]
        except Exception:
            return []

    def _library(self, batch, skip):
        text = '\n'.join(it['text'] for it in batch)
        step, found = max(LIBRARY_QUERY_CHARS, -(-len(text) // LIBRARY_QUERIES)), []
        for start in range(0, len(text), step):
            if query := text[start:start + LIBRARY_QUERY_CHARS].strip():
                found.extend(mid for mid in self._search_ids(query) if mid not in skip and mid not in found)
        taken = set(skip)
        out = self._ordered_offers(found, taken, LIBRARY_HITS)
        out.extend(self._ordered_offers([s['id'] for it in out for s in it['stages']], taken, STAGE_HITS))
        out.extend(self._ordered_offers(self._own_saves(), taken, OWN_SAVES))
        return out

    def _ordered_offers(self, keys, taken, limit):
        keys, result = [k for k in dict.fromkeys(keys) if k not in taken], []
        for start in range(0, len(keys), CANDIDATES * 2):
            part = keys[start:start + CANDIDATES * 2]
            offers = self.memory.experience_candidates(part, events=self.events is not None)
            for key in part:
                taken.add(key)
                if key in offers:
                    result.append(offers[key])
                    if len(result) == limit:
                        return result
        return result

    def _fit_candidates(self, candidates, build):
        cfg = self._request_cfg()
        input_limit = cfg.provider['max_input_tokens']
        _, window = native_token_limits(cfg.provider)
        calibration = conservative_token_ratio(self.budget.input_token_ratio(cfg))
        limit, fitted = min(input_limit, max(0, (window or input_limit) - cfg.max_output_tokens)), []
        for item in candidates:
            if estimate_request_tokens(build(fitted + [item]), calibration=calibration) > limit:
                body = item['text']
                item = dict(item, whole=False, text_truncated=True)
                low, high = 0, len(body)
                while low < high:
                    mid = (low + high + 1) // 2
                    item['text'] = preview(body, mid)
                    if estimate_request_tokens(build(fitted + [item]), calibration=calibration) <= limit:
                        low = mid
                    else:
                        high = mid - 1
                item['text'] = preview(body, low)
                if not item['text']:
                    break
            fitted.append(item)
        return fitted

    def _candidates(self, events):
        receipts = {}
        for event in reversed(events):
            if event.get('kind') == 'entry' and isinstance(key := event.get('memory_id'), str):
                receipts.setdefault(key, event)
        out = self._ordered_offers(receipts, set(), CANDIDATES)
        for item in out:
            item['written'] = item['written'] or str(receipts[item['id']].get('time', ''))[:10]
        return out

    def _request_cfg(self):
        return request_config(self.cfg, 'peter', MAX_OUTPUT_TOKENS, chat_limit=False)

    def _request(self, messages, stage, thinking=None):
        try:
            cfg = self._request_cfg()
            result = self.budget.request_model(
                cfg, self.model, messages, accounting=COST_ACCOUNTING, category=COST_CATEGORY,
                context_window=cfg.provider['max_input_tokens'],
                category_daily=self._daily_cap, detail=True, **({'thinking': thinking} if thinking else {}))
            return result[0], result[4] if len(result) > 4 else None, result[2]
        except BudgetExceeded:
            raise
        except Exception as exc:
            self._record_failure(stage, 'request_failed', thinking=thinking or 'as_set', error=type(exc).__name__, detail=str(exc)[:300])
            if isinstance(exc, UserError):
                raise
            raise RequestFailed('经历整理请求失败；聊天记录不受影响，稍后再试。') from exc

    def _format_repair_messages(self, messages, output):
        raw, parts = str(output or '').strip(), list(messages)
        parts.append({'role': 'user', 'content': prompts.text('memory.experience.format_repair') + '\nRequired top-level JSON key(s): entries, updates.'})
        if raw and not contains_secret(raw):
            parts.insert(-1, {'role': 'user', 'content': 'Previous invalid reply:\n' + raw[:2000]})
            limit = int(self.cfg.provider.get('max_input_tokens') or 0)
            if limit and estimate_request_tokens(parts) > limit:
                parts.pop(-2)
        return parts

    def _retry_unusable_reply(self, messages, stage, *, cut=False):
        try:
            return self._request(messages, stage, thinking='prefer_disabled')
        except BudgetExceeded as exc:
            raise (ExperienceCutOff if cut else UserError)('整理返回的内容不可用，剩余额度不足以重试；聊天记录不受影响。') from exc

    def _call_model(self, messages):
        usable = lambda text: isinstance(p := parse_json_object(text), dict) and bool({'entries', 'updates'} & p.keys())
        output, finish, used = self._request(messages, 'first')
        if usable(output):
            return output
        cut = finish == 'length'
        self._record_failure('first', 'cut_off' if cut else 'unreadable', finish_reason=finish,
                             completion_tokens=used, output=output if isinstance(output, str) else '')
        if cut:
            self._retried = 1
        else:
            messages = self._format_repair_messages(messages, output)
        output, finish, used = self._retry_unusable_reply(messages, 'first', cut=cut)
        if usable(output):
            return output
        self._record_failure('first', 'cut_off' if finish == 'length' else 'unreadable',
                             thinking='prefer_disabled', finish_reason=finish, completion_tokens=used,
                             output=output if isinstance(output, str) else '', **({} if cut else {'format_retried': 1}))
        if cut or finish == 'length':
            raise ExperienceCutOff('经历整理被截断：输出字数用完，保留聊天记录，缩小批次后重试。')
        raise UserError('经历整理返回的格式仍不可用；聊天记录不受影响，稍后重试。')

    @staticmethod
    def _chat_source(batch, refs=None):
        # The whole batch informed the draft. Only the cited lines are evidence.
        versions = {r['id']: r['version'] for r in batch}
        if isinstance(refs, list) and refs and all(type(n) is int and 1 <= n <= len(batch) for n in refs):
            batch = [batch[n - 1] for n in sorted(set(refs))]
        ids = list(dict.fromkeys(r['id'] for r in batch))
        return {'kind': 'chat', 'from': batch[0]['time'].isoformat(), 'to': batch[-1]['time'].isoformat(),
                'message_ids': ids, 'count': len(ids), 'versions': versions,
                'version': _sha([versions[mid] for mid in ids])[:16]}

    def _decisions(self, output, candidates):
        payload = parse_json_object(output)
        if not isinstance(payload, dict) or not ({'entries', 'updates'} & payload.keys()):
            raise UserError('经历整理没有返回可用的结果；聊天记录不受影响，稍后重试。')
        offers, accepted, review, dropped = {it['id']: it for it in candidates}, [], [], 0
        for kind, field, limit in (('update', 'updates', MAX_UPDATES), ('entry', 'entries', MAX_ENTRIES)):
            rows = payload.get(field) or []
            if not isinstance(rows, list):
                raise UserError('经历整理结果格式无效；聊天记录不受影响，稍后重试。')
            dropped += max(0, len(rows) - limit)
            for idx, row in enumerate(rows[:limit]):
                item = dict(row) if isinstance(row, dict) else {}
                text = item.get('text').strip() if isinstance(item.get('text'), str) else ''
                if kind == 'update':
                    mid = item.get('id')
                    target = offers.get(mid) if isinstance(mid, str) else None
                    valid = bool(target and target.get('whole', True))
                    item = {'id': mid, 'seen': (target or {}).get('text'), 'messages': item.get('messages')}
                else:
                    title = ' '.join(str(item.get('title') or '').split())[:TITLE_CHARS]
                    continues = item.get('continues')
                    valid = bool(title)
                    item = {'entry_index': idx, 'title': title, 'messages': item.get('messages'),
                            'continues': continues if isinstance(continues, str) and continues in offers else None}
                if not text or not valid:
                    dropped += 1
                    continue
                item.update(kind=kind, text=text)
                if contains_secret(text, item.get('title')):
                    review.append(dict(item, ref=f'd{len(review)}', problem='contains secret-like text'))
                else:
                    accepted.append(item)
        updates, decisions = set(), []
        for item in accepted:
            if item['kind'] == 'update':
                if item['id'] in updates:
                    dropped += 1
                    continue
                updates.add(item['id'])
            decisions.append(item)
        return decisions, review, dropped + len(review)

    def _save_entry(self, entry, source, source_key, index):
        rows = self._events()
        # A batch can cross an upgrade after a standalone entry was stored, but before the cursor advanced.
        prior = source_key and next((r for r in reversed(rows) if r.get('kind') == 'entry' and r.get('source_key') == source_key
                                     and r.get('entry_index', 0) == index), None)
        if prior and not (source or {}).get('version'):
            return prior.get('memory_id')
        if prior and not self._alive(prior.get('memory_id')):
            stages = self.events.story.read_events('event-stages', record_stage=(prior['stage_id'], '')) if prior.get('stage_id') else []
            if not stages or stages[0]['state'] != 'superseded':
                return None
        saved = record_memory(self.memory, {'content': entry['text'], 'title': entry['title'],
                                          'link_to': entry.get('continues')},
                              events=self.events, via='experience', source=source,
                              source_key=f'{source_key}:entry:{index}' if source_key else '')
        if saved.get('pending'):
            raise UserError('经历整理的事件还在等待恢复，没有推进游标。')
        memory_id, stage_id = saved['memory_id'], saved['stage_id']
        if not prior or prior.get('stage_id') != stage_id:
            self.store.append(self.path, {'kind': 'entry', 'memory_id': memory_id, 'stage_id': stage_id, 'source_key': source_key, 'entry_index': index, 'time': self.budget.clock()})
        return None if prior and saved.get('duplicate') else memory_id

    def _preserve_rejected_update(self, update, seen, source_key, reason):
        key = source_key or f'rejected:{update["id"]}:{hashlib.sha1(str(update.get("text") or "").encode("utf-8")).hexdigest()[:10]}'
        if any(r.get('kind') == 'update-rejected' and r.get('source_key') == key and r.get('memory_id') == update['id'] for r in self._events()):
            return
        with write_lock(self.store, self.cfg.id):
            if self._alive(update['id']):
                self.store.append(self.path, {'kind': 'update-rejected', 'memory_id': update['id'],
                                              'text': str(update.get('text') or ''), 'seen': seen if isinstance(seen, str) else None,
                                              'source_key': key, 'reason': reason, 'time': self.budget.clock()})

    def _save_update(self, update, seen=None, source_key='', source=None, *, recovery=False):
        memory_id = update['id']
        reported = source_key and any(r.get('kind') == 'update' and r.get('source_key') == source_key
                                      and r.get('memory_id') == memory_id for r in self._events())
        if source_key and self.events and self.events.revision_recorded(source_key):
            if self._alive(memory_id) and not reported:
                event = self.events.event_row_for_memory(memory_id)
                self.store.append(self.path, {'kind': 'update', 'memory_id': memory_id, 'time': self.budget.clock(),
                                              'source_key': source_key, 'event_id': event['event_id'] if event else None})
            return 'covered' if recovery or (reported and (source or {}).get('version')) else True
        if not memory_id or not self._alive(memory_id):
            return 'missing' if recovery else False
        if self.sidecar.locked(memory_id):
            return 'locked'
        event = self.events.event_row_for_memory(memory_id) if self.events else None
        status = self._event_status(event)
        if status == 'closed':
            if not recovery:
                self._preserve_rejected_update(update, seen, source_key, 'event closed')
            return 'closed'
        if reported:
            return 'covered' if recovery or (source or {}).get('version') else True
        if recovery and (not isinstance(seen, str) or not seen.strip()):
            return 'no-version'
        previous = self.memory.content_for(memory_id)
        if previous is None:
            return 'missing' if recovery else False
        if recovery and previous.strip() != seen.strip():
            return 'covered' if previous.strip() == update['text'].strip() else 'changed'
        if not previous or (seen is not None and previous.strip() != seen.strip()):
            return False
        text = update['text'].strip()
        try:
            result, event_id, _ = revise_memory(self.memory, memory_id, text, previous, events=self.events,
                                                via='experience-rewrite', reason='经历整理：按后来的变化重写',
                                                source=source, source_key=source_key)
        except ProjectionLocked:
            return 'locked'
        except WriteConflict:
            return False
        if result == 'unchanged':
            return True
        if result != 'revised':
            if result == 'closed' and not recovery:
                self._preserve_rejected_update(update, seen, source_key, 'event closed')
            return result if result in ('locked', 'closed') else False
        self.store.append(self.path, {'kind': 'update', 'memory_id': memory_id, 'time': self.budget.clock(),
                                      **({'event_id': event_id} if event_id else {'source': source}),
                                      **({'source_key': source_key} if source_key or event_id else {})})
        return True

    def _digest(self, batch, reason, events, *, resume):
        last, candidates = batch[-1], self._candidates(events)
        if self._daily_cap() > self.spent_today():
            candidates += self._library(batch, {c['id'] for c in candidates})
        zone, first_day = last['time'].tzinfo, batch[0]['time']
        prompt = prompts.text('memory.experience.prompt').format(
            entry_chars=0, update_chars=0, max_entries=MAX_ENTRIES, user_name=user_name(self.cfg), character_name=character_name(self.cfg),
            example_date=f'{first_day.strftime("%b")} {first_day.day} or {first_day.month}月{first_day.day}日')

        def build(cands):
            data = {
                'local_time_now': self._now().astimezone(zone).strftime('%Y-%m-%d %H:%M'),
                'earlier_entries': [{**c, **({'too_long_to_rewrite': True} if not c['whole'] else {})} for c in cands],
                'messages': [{'n': n, 'time': it['time'].strftime('%Y-%m-%d %H:%M'),
                              'from': user_name(self.cfg) if it['role'] == 'user' else self.cfg.name, 'text': it['text'],
                              **({'sent_on_your_own': ('after: ' + it['own']) if isinstance(it['own'], str)
                                  else 'during one of your autonomous wakes'} if it.get('own') else {})}
                             for n, it in enumerate(batch, 1)],
            }
            return [{'role': 'system', 'content': self.cfg.persona}, {'role': 'system', 'content': prompt},
                    {'role': 'user', 'content': json.dumps(data, ensure_ascii=False, separators=(',', ':'))}]

        candidates.sort(key=lambda c: c.get('written') or '', reverse=True)
        candidates = self._fit_candidates(candidates, build)
        messages, self._retried = build(candidates), 0
        complete = [it for it in batch if not it.get('partial') and it['chunk'] == it['chunks'] - 1]
        mark = ({'through_message_id': complete[-1]['id'], 'through_position': complete[-1]['position'] + 1,
                 'through_anchors': [it['id'] for it in complete[-8:] if it.get('id')]} if complete
                else {'through_message_id': None, 'through_position': batch[0]['position'], 'next_message_id': batch[0]['id']})
        mark.update(messages=len(batch), chars=sum(len(it['text']) for it in batch), reason=reason,
                    covers={'from': batch[0]['time'].isoformat(), 'to': last['time'].isoformat()})
        tail = batch[-1]
        progress = ({'message_id': tail['id'], 'next_chunk': tail['chunk'] + 1}
                    if tail['chunk'] < tail['chunks'] - 1 else None)
        if tail.get('partial'):
            progress = {'message_id': tail['id'], 'next_chunk': tail['chunk'],
                        'offset': tail.get('offset', 0) + len(tail['text'])}
        if progress:
            progress['version'] = tail['version']
        span = [batch[0]['time'].isoformat(timespec='minutes'), last['time'].isoformat(timespec='minutes')]
        source = self._chat_source(batch)
        message_ids = source['message_ids']
        bits = []
        for it in batch:
            # The first fragment keeps its identity even when an edit makes it fit in one piece.
            key = it['id'] if not it['chunk'] else f"{it['id']}#{it['chunk']}"
            if it.get('offset'):
                key += f"@{it['offset']}"
            bits.append(key)
        source_key = 'chat:' + '|'.join(bits)
        self._failure_context = {'source_key': source_key, 'covers': span, 'message_ids': message_ids}
        written = updated = deferred = 0
        failed, rejected = [], []
        try:
            decisions, review, dropped = self._decisions(self._call_model(messages), candidates)
            rows = self.store.read_incremental(self.chat_path)
            current = visible_chat(rows[batch[0]['position']:last['position'] + 1])
            if {r['id']: r['version'] for r in current} != source['versions']:
                return 'skipped'  # The next tick must see the revised messages, without advancing this cursor.
            failed = [{k: r[k] for k in ('title', 'id', 'problem') if k in r} for r in review]
            if review:
                self._save_review(source_key, [
                    {**{k: v for k, v in r.items() if k not in ('text', 'messages')}, 'draft': r['text'],
                     'failure_time': self.budget.clock(), 'model': str((self.cfg.provider or {}).get('model') or ''), 'what': 'unfixed_draft'}
                    for r in review], covers=span, message_ids=message_ids, source=source)
            entry_counts = {}
            # Rejected drafts still occupy their slot within the same set of cited messages.
            for item in sorted((*decisions, *review), key=lambda it: it.get('entry_index', -1)):
                evidence = self._chat_source(batch, item['messages'])
                if item['kind'] == 'entry':
                    key = 'chat:' + '|'.join(bit for bit, row in zip(bits, batch) if row['id'] in evidence['message_ids'])
                    index = entry_counts.get(key, 0)
                    entry_counts[key] = index + 1
                    if 'problem' not in item:
                        written += self._save_entry(item, evidence, key, index) is not None
                    continue
                if 'problem' in item:
                    continue
                mid, seen, update_key = item['id'], item['seen'], f'{source_key}:{item["id"]}:{evidence["version"]}'
                result = self._save_update(item, seen, source_key=update_key, source=evidence)
                if result == 'covered':
                    continue
                if result == 'closed':
                    rejected.append({'memory_id': mid, 'reason': 'event closed'})
                elif result == 'locked':
                    if not any(r.get('kind') == 'manual-review' and r.get('source_key') == update_key
                               and any(isinstance(i, dict) and i.get('deferred') for i in r.get('items') or []) for r in events):
                        draft = {'ref': 'deferred', 'kind': 'update', 'id': mid, 'draft': item['text'], 'seen': seen, 'deferred': True}
                        if self._save_review(update_key, [draft], covers=span, message_ids=evidence['message_ids'], source=evidence):
                            deferred += 1
                elif result:
                    updated += 1
                else:
                    self.store.append(self.path, {'kind': 'update-conflict', 'memory_id': mid, 'source_key': update_key,
                                                  'reason': 'target changed, disappeared, locked, or rejected', 'time': self.budget.clock()})
                    raise UserError('经历整理的更新没有保存；保留当前记忆并等待重试，没有推进游标。')
        except BudgetExceeded:
            today = self.budget.clock()[:10]
            if not any(e.get('kind') == 'budget' and str(e.get('time', ''))[:10] == today for e in events):
                self.store.append(self.path, {'kind': 'budget', 'time': self.budget.clock(), 'cap': str(self._daily_cap())})
            return 'budget'
        except Exception as exc:
            self.store.append(self.path, {'kind': 'error', 'reason': type(exc).__name__,
                                          'detail': str(exc)[:300] if isinstance(exc, UserError) else '',
                                          'written': written, 'updated': updated, 'time': self.budget.clock(),
                                          **({'retried_without_thinking': self._retried} if self._retried else {}),
                                           **({'next_batch_limit': max(1, len(batch) // 2),
                                                'next_batch_chars': max(1, mark['chars'] // 2)}
                                               if isinstance(exc, ExperienceCutOff) else {})})
            if not isinstance(exc, UserError):
                self._record_failure('save', 'error', error=type(exc).__name__, detail=str(exc)[:300])
            raise
        self.store.append(self.path, {'kind': 'checkpoint', **mark, 'written': written, 'updated': updated, 'dropped': dropped,
                                      'time': self.budget.clock(), **({'progress': progress} if progress else {}),
                                       **resume,
                                      **({'unfixed': failed} if failed else {}), **({'rejected': rejected} if rejected else {}),
                                      **({'deferred': deferred} if deferred else {}),
                                      **({'retried_without_thinking': self._retried} if self._retried else {})})
        return 'written' if written or updated else 'skipped'

    # --- what the chat and Lan see ------------------------------------------------------------
    def context(self, *, entries=None, read_tool=None):
        if not self.enabled() or self.memory is None or not self.settings['recent_days']:
            return None
        try:
            from veil.brain.recall.recall_rotation import MEMORY_READ_PAGE_CHARS, bookends
            events = self._events()
            cutoff, pending = self._now() - timedelta(days=self.settings['recent_days']), getattr(self.memory, '_pending_recall', None) or {}
            lines, used, seen = [], 0, set()
            titles = {e.get('memory_id'): e for e in events if e.get('kind') == 'entry'}
            budget, title_lookup = int(self.settings['recent_chars']), getattr(self.memory, 'title_for', None)
            for event in reversed(events):
                mid, stamp, origin = event.get('memory_id'), aware_record_time(event.get('time')), titles.get(event.get('memory_id'))
                if event.get('kind') not in ('entry', 'update') or mid in seen or stamp is None or stamp < cutoff or (origin and origin.get('merged')):
                    continue
                seen.add(mid)
                if not self._alive(mid) or not (text := self.memory.content_for(mid)):
                    continue
                title = (title_lookup(mid) if callable(title_lookup) else '') or (origin.get('title') if origin else '') or ''
                sep = 1 if lines else 0
                remaining = budget - used - sep
                if remaining <= 0:
                    break
                prefix, body, pointer = (f'- {title}: ' if title else '- '), ' '.join(text.split()), ''
                line = f'{prefix}{body}'
                if len(line) > remaining or (read_tool and len(body) > MEMORY_READ_PAGE_CHARS):
                    entry_cap = min(remaining, max(min(budget, 480), budget // 2))
                    pointer = f' ({read_tool} with memory_id "{mid}")' if read_tool else ''
                    body_limit = min(MEMORY_READ_PAGE_CHARS, entry_cap - len(prefix) - len(pointer)) if read_tool else entry_cap - len(prefix)
                    story = next((b['text'].partition('\n')[2] for b in pending.get('blocks', ()) if b['id'] == mid), '')
                    if story and ' '.join(story.split()) == body:
                        text = story
                    snippet = (bookends(text, lambda part: len(' '.join(part.split())) <= body_limit)
                               if read_tool else body[:max(0, body_limit - 1)].rstrip() + '…')
                    if body_limit < 0 or not (snippet or pointer):
                        continue
                    body = ' '.join(snippet.split())
                    line = prefix + (body + pointer).strip()
                lines.append((mid, body, line, pointer))
                used += sep + len(line)
            lines.reverse()
            if entries is not None:
                entries.extend(lines)
            return {'role': 'system', 'content': '\n'.join((CONTEXT_HEADING, *(l for _, _, l, _ in lines)))} if lines else None
        except Exception:
            return None

    def status(self):
        events = self._events()
        last = next((e for e in reversed(events) if e.get('kind') in ('checkpoint', 'error', 'budget')), None)
        try:
            pending_chars = sum(len(it['text']) for it in self.pending(events))
        except Exception as exc:
            logging.getLogger(__name__).warning('Experience pending count unavailable: %s', type(exc).__name__)
            pending_chars = None
        try:
            spent = format_cny(self.spent_today())
        except Exception:
            spent = None
        failures, deferred = self.failures(), (last or {}).get('deferred')
        at = self.retry_at(events)
        return {
            'enabled': self.enabled(), 'available': self.memory is not None,
            'last': ({'kind': last['kind'], 'time': last.get('time'), 'written': last.get('written', 0),
                      'updated': last.get('updated', 0), 'detail': last.get('detail', ''), 'covers': last.get('covers'),
                      'retried_without_thinking': last.get('retried_without_thinking', 0),
                      'unfixed': len(last.get('unfixed') or []), 'rejected': len(last.get('rejected') or []),
                      'deferred': deferred if isinstance(deferred, int) else len(deferred or [])} if last else None),
            'retry_at': at.isoformat(timespec='minutes') if at else None,
            'failures_kept': len(failures), 'drafts_kept': sum(1 for r in failures if r.get('draft')),
            'recovery': self.recovery_summary(events), 'worker_exited': self._scheduler.exited(),
            'pending_chars': pending_chars, 'min_chars': self.settings['min_chars'],
            'spent_today': spent, 'daily_budget_cny': format_cny(self._daily_cap()),
            'entries': sum(1 for e in events if e.get('kind') == 'entry'),
        }
