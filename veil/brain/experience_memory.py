"""Role-local experience memory from visible chat, with versioned rewrites and durable recovery."""
import hashlib
import json
import logging
import sqlite3
import threading
from datetime import datetime, timedelta
from decimal import Decimal

from veil import prompts
from veil.brain import experience_batch
from veil.brain.experience_batch import BACKFILL, MAX_OUTPUT_TOKENS, chat_source, source_key
from veil.brain.background_tick import PeriodicBackgroundTick
from veil.brain.consolidation_state import experience_cap, load_experience_settings as load_settings
from veil.brain.content_safety import contains_secret
from veil.brain.event_story import preview
from veil.brain.memory_agent import record_memory, revise_memory
from veil.brain.recall.brain_retrieval import SEARCH_SPARE_HITS
from veil.brain.recent_experiences import (
    FAILURE_LEDGER, PENDING_DIGEST, REVIEW_LEDGER, ExperienceRecoveryMixin, experience_entry_key, visible_chat,
)
from veil.brain.storage.brain_authority import ProjectionLocked, Sidecar
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.brain_read import BrainRead, aware_record_time
from veil.brain.storage.brain_writer import WriteConflict
from veil.brain.storage.primitives import is_finished, load_json_dict, parse_json_object
from veil.core.agent_types import BudgetExceeded, RequestFailed, UserError, character_name, format_cny, message_id_for, user_name
from veil.core.facts import native_token_limits
from veil.core.model_settings import request_config

__all__ = ['COST_CATEGORY', 'ExperienceMemory', 'experience_cap', 'load_settings']
COST_CATEGORY = 'experience_memory'
COST_ACCOUNTING = 'experience-memory'
TICK_SECONDS = 300
MAX_ENTRIES = 2
MAX_UPDATES = 3
TITLE_CHARS = 60
FAILURES_KEPT = 20
FAILURE_CHARS = 4000
BACKOFF = (timedelta(minutes=30), timedelta(hours=2))
CANDIDATES = 12
LIBRARY_QUERIES = 4
LIBRARY_QUERY_CHARS = 800
LIBRARY_HITS = 6
STAGE_HITS = 4
OWN_SAVES = 3
CONTEXT_HEADING = prompts.text('memory.experience.heading')


class ExperienceCutOff(UserError):
    pass


class ExperienceMemory(ExperienceRecoveryMixin):
    def __init__(self, cfg, store, budget, model, chat_path, memory, settings):
        self.cfg, self.store, self.budget, self.model = cfg, store, budget, model
        self.chat_path, self.memory, self.settings = chat_path, memory, settings
        self.path, self.switch_path, self.failures_path = f'{cfg.id}/{REVIEW_LEDGER}', f'{cfg.id}/experience-memory.json', f'{cfg.id}/{FAILURE_LEDGER}'
        self._unfinished = self.store.root / cfg.id / PENDING_DIGEST
        self._lock = threading.Lock()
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

    def pending(self, events=None):
        rows = self.store.read_incremental(self.chat_path)
        events = self._events() if events is None else events
        start = experience_batch.cursor(rows, events, self._now())
        if not any(map(experience_batch.has_cursor, events)):
            self.store.append(self.path, {'kind': 'start', 'through_position': start,
                                          'through_message_id': message_id_for(rows[start - 1]) if start else None,
                                          'time': self.budget.clock()})
        return experience_batch.pending(rows, events, start)

    def due(self, pending=None, *, continuation=0):
        if pending is None:
            events = self._events()
            pending, continuation = self.pending(events), experience_batch.batch_resume(events).get('next_batch_limit', 0)
        if not pending:
            return ''
        now = self._now()
        chars, idle = sum(len(it['text']) for it in pending), now - pending[-1]['time']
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
            if experience_batch.has_cursor(event):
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
            self.store.append(self.failures_path, {
                'time': self.budget.clock(), 'stage': stage, 'what': what,
                **fields})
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
            events = self._events()
            recovered = self._recover_pending(force=force, rows=events)['written']
            pending = self.pending(events)
            if saved := load_json_dict(self._unfinished):
                restored = self._resume_digest(pending, events, saved)
                if restored and not saved['mark'].get('progress'):
                    return restored
                events = self._events()
                pending = self.pending(events)
                recovered = recovered or restored == 'written'
            resume = experience_batch.batch_resume(events)
            continuation = resume.get('next_batch_limit', 0)
            reason = 'forced' if force and pending else self.due(pending, continuation=continuation)
            if not reason:
                return 'written' if recovered else 'not_due'
            if not force and (retry_at := self.retry_at(events)) is not None and self._now() < retry_at:
                return 'waiting'
            if recovered:
                events = self._events()
            try:
                batch, candidates, messages = self._prepare_request(pending, resume, events)
            except UserError as exc:
                self.store.append(self.path, {'kind': 'error', 'reason': type(exc).__name__,
                                              'detail': str(exc)[:300], 'time': self.budget.clock()})
                raise
            more = len(batch) < len(pending) or batch[-1].get('partial')
            mark = experience_batch.checkpoint(batch, reason, more=more, resume=resume)
            result = self._digest(batch, events, candidates, messages, mark)
            return 'written' if recovered and result == 'skipped' else result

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

    def _fit_candidates(self, candidates, build, fits):
        fitted = []
        for item in candidates:
            if not fits(build(fitted + [item])):
                body = item['text']
                item = dict(item, whole=False, text_truncated=True)
                low, high = 0, len(body)
                while low < high:
                    mid = (low + high + 1) // 2
                    item['text'] = preview(body, mid)
                    if fits(build(fitted + [item])):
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

    def _request(self, messages, info, thinking=None):
        try:
            cfg = self._request_cfg()
            info['model'] = cfg.provider['model']
            result = self.budget.request_model(
                cfg, self.model, messages, accounting=COST_ACCOUNTING, category=COST_CATEGORY,
                context_window=cfg.provider['max_input_tokens'],
                category_daily=self._daily_cap, detail=True, **({'thinking': thinking} if thinking else {}))
            return result[0], result[4] if len(result) > 4 else None, result[2]
        except BudgetExceeded:
            raise
        except Exception as exc:
            self._record_failure('first', 'request_failed', **info, thinking=thinking or 'as_set',
                                 error=type(exc).__name__, detail=str(exc)[:300])
            if isinstance(exc, UserError):
                raise
            raise RequestFailed('经历整理请求失败；聊天记录不受影响，稍后再试。') from exc

    def _format_repair_messages(self, messages, output):
        raw, parts = str(output or '').strip(), list(messages)
        parts.append({'role': 'user', 'content': prompts.text('memory.experience.format_repair') + '\nRequired top-level JSON key(s): entries, updates.'})
        if raw and not contains_secret(raw):
            parts.insert(-1, {'role': 'user', 'content': 'Previous invalid reply:\n' + raw[:2000]})
            cfg = self._request_cfg()
            _, window = native_token_limits(cfg.provider)
            limit = cfg.provider['max_input_tokens']
            if self.budget.input_tokens(cfg, parts) > min(limit, (window or limit) - 1):
                parts.pop(-2)
        return parts

    def _call_model(self, messages, info, counts):
        cut = False
        for thinking in (None, 'prefer_disabled'):
            try:
                output, finish, used = self._request(messages, info, thinking)
            except BudgetExceeded as exc:
                if not thinking:
                    raise
                error = ExperienceCutOff if cut else UserError
                raise error('整理返回的内容不可用，剩余额度不足以重试；聊天记录不受影响。') from exc
            if finish != 'length' and (payload := self._parse_decisions(output)) is not None:
                return payload
            detail = {'thinking': thinking} if thinking else {}
            if thinking and not cut:
                detail['format_retried'] = 1
            self._record_failure('first', 'cut_off' if finish == 'length' else 'unreadable',
                                 finish_reason=finish, completion_tokens=used,
                                 output=output if isinstance(output, str) else '', **info, **detail)
            cut = cut or finish == 'length'
            if not thinking:
                if cut:
                    counts['retried_without_thinking'] = 1
                else:
                    messages = self._format_repair_messages(messages, output)
        if cut:
            raise ExperienceCutOff('经历整理被截断：输出字数用完，保留聊天记录，缩小批次后重试。')
        raise UserError('经历整理返回的格式仍不可用；聊天记录不受影响，稍后重试。')

    @staticmethod
    def _parse_decisions(output):
        payload = parse_json_object(output)
        if not isinstance(payload, dict) or not {'entries', 'updates'}.intersection(payload):
            return None
        for field, key in (('entries', 'title'), ('updates', 'id')):
            rows = payload.get(field, [])
            if not isinstance(rows, list):
                return None
            for row in rows:
                if not isinstance(row, dict) or not all(isinstance(row.get(k), str) and row[k].strip() for k in (key, 'text')):
                    return None
        return payload

    @staticmethod
    def _decisions(payload, candidates):
        offers = {it['id']: it for it in candidates}
        decisions, review, updates, dropped = [], [], set(), 0
        for kind, field, limit in (('update', 'updates', MAX_UPDATES), ('entry', 'entries', MAX_ENTRIES)):
            rows = payload.get(field, [])
            dropped += max(0, len(rows) - limit)
            for idx, row in enumerate(rows[:limit]):
                text = row['text'].strip()
                item = {'kind': kind, 'text': text, 'messages': row.get('messages')}
                if kind == 'update':
                    target = offers.get(row['id'])
                    if not target or not target.get('whole', True):
                        dropped += 1
                        continue
                    item.update(id=row['id'], seen=target['text'])
                else:
                    continues = row.get('continues')
                    item.update(entry_index=idx, title=' '.join(row['title'].split())[:TITLE_CHARS],
                                continues=continues if isinstance(continues, str) and continues in offers else None)
                if contains_secret(text, item.get('title')):
                    item.update(ref=f'd{len(review)}', problem='contains secret-like text')
                    review.append(item)
                elif kind == 'update':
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
        if prior and not self.memory.refresh_visibility(prior.get('memory_id')):
            stages = self.events.story.read_events('event-stages', record_stage=(prior['stage_id'], '')) if prior.get('stage_id') else []
            if not stages or stages[0]['state'] != 'superseded':
                return None
        receipt = dict(source_key=source_key, entry_index=index)
        saved = record_memory(self.memory, {'content': entry['text'], 'title': entry['title'],
                                          'link_to': entry.get('continues')},
                              events=self.events, via='experience', source=source,
                              source_key=experience_entry_key(source_key, index))
        if saved.get('pending'):
            raise UserError('经历整理的事件还在等待恢复，没有推进游标。')
        memory_id, stage_id = saved['memory_id'], saved['stage_id']
        if not prior or prior.get('stage_id') != stage_id:
            self.store.append(self.path, dict(receipt, kind='entry', memory_id=memory_id, stage_id=stage_id,
                                              time=self.budget.clock()))
        return None if prior and saved.get('duplicate') else memory_id

    def _preserve_rejected_update(self, update, seen, source_key, reason):
        key = source_key or f'rejected:{update["id"]}:{hashlib.sha1(str(update.get("text") or "").encode("utf-8")).hexdigest()[:10]}'
        if any(r.get('kind') == 'update-rejected' and r.get('source_key') == key and r.get('memory_id') == update['id'] for r in self._events()):
            return
        with write_lock(self.store, self.cfg.id):
            if self.memory.refresh_visibility(update['id']):
                self.store.append(self.path, {'kind': 'update-rejected', 'memory_id': update['id'],
                                              'text': str(update.get('text') or ''), 'seen': seen if isinstance(seen, str) else None,
                                              'source_key': key, 'reason': reason, 'time': self.budget.clock()})

    def _save_update(self, update, seen=None, source_key='', source=None, *, recovery=False):
        memory_id = update['id']
        reported = source_key and any(r.get('kind') == 'update' and r.get('source_key') == source_key
                                      and r.get('memory_id') == memory_id for r in self._events())
        if source_key and self.events and self.events.revision_recorded(source_key):
            if self.memory.refresh_visibility(memory_id) and not reported:
                event = self.events.event_row_for_memory(memory_id)
                self.store.append(self.path, {'kind': 'update', 'memory_id': memory_id, 'time': self.budget.clock(),
                                              'source_key': source_key, 'event_id': event['event_id'] if event else None})
            return 'covered' if recovery or (reported and (source or {}).get('version')) else True
        if not memory_id or not self.memory.refresh_visibility(memory_id):
            return 'missing' if recovery else False
        if self.sidecar.locked(memory_id):
            return 'locked'
        event = self.events.event_row_for_memory(memory_id) if self.events else None
        if event and event.get('status') == 'closed' and not is_finished(event):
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

    def _prepare_request(self, pending, resume, events):
        cfg = self._request_cfg()
        cap = min(MAX_OUTPUT_TOKENS, cfg.max_output_tokens)
        batch = experience_batch.next_batch(pending, resume, cap)
        first_day, user = batch[0]['time'], user_name(self.cfg)
        prompt = prompts.text('memory.experience.prompt').format(
            entry_chars=0, update_chars=0, max_entries=MAX_ENTRIES, user_name=user, character_name=character_name(self.cfg),
            example_date=f'{first_day.strftime("%b")} {first_day.day} or {first_day.month}月{first_day.day}日')

        now = self._now().astimezone(first_day.tzinfo).strftime('%Y-%m-%d %H:%M')

        def build(cands, items):
            messages = []
            for n, row in enumerate(items, 1):
                author = user if row['role'] == 'user' else self.cfg.name
                item = {'n': n, 'time': row['time'].strftime('%Y-%m-%d %H:%M'), 'from': author, 'text': row['text']}
                if own := row.get('own'):
                    item['sent_on_your_own'] = 'after: ' + own if isinstance(own, str) else 'during one of your autonomous wakes'
                messages.append(item)
            earlier = [c if c['whole'] else dict(c, too_long_to_rewrite=True) for c in cands]
            data = {'local_time_now': now, 'earlier_entries': earlier, 'messages': messages}
            return [{'role': 'system', 'content': self.cfg.persona}, {'role': 'system', 'content': prompt},
                    {'role': 'user', 'content': json.dumps(data, ensure_ascii=False, separators=(',', ':'))}]

        max_input = cfg.provider['max_input_tokens']
        _, window = native_token_limits(cfg.provider)
        window = window or max_input
        overhead = self.budget.input_tokens(cfg, build([], []))
        space = min(max_input, window - min(cap, max(1, (window - overhead) // 2)))

        def fits(messages):
            return self.budget.input_tokens(cfg, messages) <= space

        while not fits(build([], batch)):
            if len(batch) > 1:
                batch = batch[:len(batch) // 2]
                continue
            first = batch[0]
            if len(first['text']) <= 1:
                raise UserError('经历整理的模型上下文放不下提示和一条消息，聊天记录已保留。')
            batch = [dict(first, text=first['text'][:len(first['text']) // 2], partial=True)]

        candidates = self._candidates(events)
        if self._daily_cap() > self.spent_today():
            candidates += self._library(batch, {c['id'] for c in candidates})
        candidates.sort(key=lambda c: c.get('written') or '', reverse=True)
        candidates = self._fit_candidates(candidates, lambda earlier: build(earlier, batch), fits)
        return batch, candidates, build(candidates, batch)

    @staticmethod
    def _assign_slots(batch, decisions):
        # Assign before filtering so a rejected or erased entry never renumbers its sibling.
        slots = {}
        for item in decisions:
            if item['kind'] == 'entry':
                key = source_key(batch, chat_source(batch, item['messages'])['message_ids'])
                index = slots.get(key, 0)
                slots[key] = index + 1
                item.update(source_key=key, entry_index=index)
        return [item for item in decisions if 'problem' not in item]

    def _apply_decisions(self, batch, events, decisions, info, counts):
        batch_key, span = info['source_key'], info['covers']
        deferred = {r.get('source_key') for r in events if r.get('kind') == 'manual-review'
                    and any(i.get('deferred') for i in (r.get('items') or ()) if isinstance(i, dict))}
        for item in decisions:
            evidence = chat_source(batch, item['messages'])
            if item['kind'] == 'entry':
                if self._save_entry(item, evidence, item['source_key'], item['entry_index']) is not None:
                    counts['written'] += 1
                continue
            mid = item['id']
            key = f'{batch_key}:{mid}:{evidence["version"]}'
            result = self._save_update(item, item['seen'], source_key=key, source=evidence)
            if result == 'closed':
                counts.setdefault('rejected', []).append({'memory_id': mid, 'reason': 'event closed'})
            elif result == 'locked':
                draft = {'ref': 'deferred', 'kind': 'update', 'id': mid, 'draft': item['text'], 'seen': item['seen'], 'deferred': True}
                if key not in deferred and self._save_review(key, [draft], covers=span, message_ids=evidence['message_ids'], source=evidence):
                    counts['deferred'] = counts.get('deferred', 0) + 1
            elif not result:
                self.store.append(self.path, {'kind': 'update-conflict', 'memory_id': mid, 'source_key': key,
                                              'reason': 'target changed, disappeared, locked, or rejected', 'time': self.budget.clock()})
                self._unfinished.unlink(missing_ok=True)
                raise UserError('经历整理的更新没有保存；保留当前记忆并等待重试，没有推进游标。')
            elif result != 'covered':
                counts['updated'] += 1

    def _resume_digest(self, pending, events, saved):
        # Recover the original slots and exact slice even if tonight's model window changed.
        mark = saved['mark']
        limits = dict(next_batch_limit=mark['messages'], next_batch_chars=mark['chars'])
        batch = experience_batch.next_batch(pending, limits, MAX_OUTPUT_TOKENS)
        if batch:
            source = chat_source(batch)
            if (source['version'] == saved['version']
                    and source_key(batch, source['message_ids']) == saved['key']):
                return self._digest(batch, events, None, None, mark, saved=saved)
        self._unfinished.unlink(missing_ok=True)

    def _digest(self, batch, events, candidates, messages, mark, *, saved=None):
        source = chat_source(batch)
        ids = source['message_ids']
        info = {'source_key': source_key(batch, ids), 'message_ids': ids,
                'covers': [r['time'].isoformat(timespec='minutes') for r in (batch[0], batch[-1])]}
        counts = {'written': 0, 'updated': 0}
        try:
            if saved:
                decisions, review, dropped = saved['decisions'], [], saved['dropped']
            else:
                decisions, review, dropped = self._decisions(self._call_model(messages, info, counts), candidates)
            rows = self.store.read_incremental(self.chat_path)
            current = visible_chat(rows[batch[0]['position']:batch[-1]['position'] + 1])
            if {r['id']: r['version'] for r in current} != source['versions']:
                return 'skipped'
            if review:
                mark['unfixed'] = [{k: r[k] for k in ('title', 'id', 'problem') if k in r} for r in review]
                drafts = [{**{k: v for k, v in r.items() if k not in ('text', 'messages')}, 'draft': r['text'],
                           'failure_time': self.budget.clock(), 'model': info.get('model', ''), 'what': 'unfixed_draft'}
                          for r in review]
                self._save_review(info['source_key'], drafts, covers=info['covers'],
                                  message_ids=ids, source=source)
            if not saved:
                decisions = self._assign_slots(batch, decisions)
                if decisions:
                    self.store.replace(self._unfinished, dict(key=info['source_key'], version=source['version'],
                                                             mark=mark, decisions=decisions, dropped=dropped))
            self._apply_decisions(batch, events, decisions, info, counts)
        except BudgetExceeded:
            today = self.budget.clock()[:10]
            if not any(e.get('kind') == 'budget' and str(e.get('time', ''))[:10] == today for e in events):
                self.store.append(self.path, {'kind': 'budget', 'time': self.budget.clock(), 'cap': str(self._daily_cap())})
            return 'budget'
        except Exception as exc:
            error = {'kind': 'error', 'reason': type(exc).__name__, 'detail': str(exc)[:300] if isinstance(exc, UserError) else ''}
            if isinstance(exc, ExperienceCutOff):
                error.update(retry_through=ids[-1], next_batch_limit=max(1, len(batch) // 2),
                             next_batch_chars=max(1, mark['chars'] // 2))
            self.store.append(self.path, {**error, **counts, 'time': self.budget.clock()})
            if not isinstance(exc, UserError):
                self._record_failure('save', 'error', **info, error=type(exc).__name__, detail=str(exc)[:300])
            raise
        self.store.append(self.path, {'kind': 'checkpoint', **mark, **counts, 'dropped': dropped,
                                      'time': self.budget.clock()})
        self._unfinished.unlink(missing_ok=True)
        return 'written' if counts['written'] or counts['updated'] else 'skipped'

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
            budget = int(self.settings['recent_chars'])
            recent = [e for e in reversed(events) if e.get('kind') in ('entry', 'update')
                      and (stamp := aware_record_time(e.get('time'))) and stamp >= cutoff]
            cards = self.memory.visible_records(e['memory_id'] for e in recent if e.get('memory_id'))
            for event in recent:
                mid = event.get('memory_id')
                origin = titles.get(mid) or {}
                if mid in seen or origin.get('merged'):
                    continue
                seen.add(mid)
                if not (card := cards.get(mid)) or not (text := card['body']):
                    continue
                title = card.get('title') or card.get('name') or origin.get('title') or ''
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
        except Exception as exc:
            logging.getLogger(__name__).warning('Experience context unavailable (%s)', type(exc).__name__)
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
