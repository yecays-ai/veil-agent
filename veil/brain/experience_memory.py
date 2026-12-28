"""Role-local experience memory from visible chat, with versioned rewrites and durable recovery."""
import logging
import math
import sqlite3
import threading
from datetime import datetime, timedelta
from decimal import Decimal

from veil import prompts
from veil.brain import experience_batch
from veil.brain.background_tick import PeriodicBackgroundTick
from veil.brain.consolidation_state import experience_cap, load_experience_settings as load_settings
from veil.brain.content_safety import contains_secret, safe_tool_activity_detail
from veil.brain.memory_agent import record_memory, revise_memory
from veil.brain.recall.brain_retrieval import SEARCH_SPARE_HITS
from veil.brain.experience_batch import (
    BACKFILL, MAX_ENTRIES, MAX_OUTPUT_TOKENS, chat_source,
    source_key, recovery_counts, recovery_items, verified_versions, visible_chat,
)
from veil.brain.storage.brain_events import PENDING_DIGEST, experience_entry_key, read_state, write_state
from veil.brain.storage.brain_authority import ProjectionLocked
from veil.brain.storage.brain_lock import event_write_lock, write_lock
from veil.brain.storage.brain_read import BrainRead, aware_record_time
from veil.brain.storage.brain_writer import WriteConflict
from veil.brain.storage.primitives import FAILURE_LEDGER, REVIEW_LEDGER, legacy_failure_ref, load_json_dict, parse_json_object, review_slots
from veil.core.agent_types import BudgetExceeded, RequestFailed, UserError, format_cny, message_id_for
from veil.core.facts import native_token_limits
from veil.core.model_settings import request_config

__all__ = ['COST_CATEGORY', 'ExperienceMemory', 'experience_cap', 'load_settings']
COST_CATEGORY = 'experience_memory'
COST_ACCOUNTING = 'experience-memory'
TICK_SECONDS = 300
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


RECOVERY_ATTEMPTS = 3
RECOVERY_RETRY = timedelta(hours=1)
RECOVERY_BATCH = 3


class ExperienceCutOff(UserError):
    pass


class ExperienceMemory:
    def __init__(self, cfg, store, budget, model, chat_path, memory, settings):
        self.cfg, self.store, self.budget, self.model = cfg, store, budget, model
        self.chat_path, self.memory, self.settings = chat_path, memory, settings
        self.path, self.switch_path, self.failures_path = f'{cfg.id}/{REVIEW_LEDGER}', f'{cfg.id}/experience-memory.json', f'{cfg.id}/{FAILURE_LEDGER}'
        self._lock = threading.Lock()
        self._scheduler = PeriodicBackgroundTick(f'{cfg.id}-experience-memory', TICK_SECONDS, self.tick)
        self.events = memory.event_memory(model) if memory is not None else None
        self.sidecar = memory.sidecar if memory is not None else None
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

    def set_daily_budget(self, amount, *, previous=None):
        try:
            cap = Decimal(str(amount))
        except (ArithmeticError, ValueError):
            raise ValueError('经历整理每日上限要填数字。') from None
        if not cap.is_finite() or not 0 <= cap <= 1000:
            raise ValueError('经历整理每日上限需在 0 到 1000 元之间。')
        with self._lock:
            if previous is not None and previous != format_cny(self._daily_cap()):
                return None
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

    def pending(self, events=None, *, begin=False):
        rows = self.store.read_incremental(self.chat_path)
        events = self._events() if events is None else events
        start = experience_batch.cursor(rows, events, self._now())
        if begin and not any(map(experience_batch.has_cursor, events)):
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
            pending = self.pending(events, begin=True)
            if saved := self._pending_digest():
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
                batch, candidates, messages = experience_batch.prepare_request(
                    pending, resume, cfg=self._request_cfg(), budget=self.budget, now=self._now(),
                    load_earlier=lambda items: self._candidates(events, items))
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

    def _library(self, batch, taken):
        text = '\n'.join(it['text'] for it in batch)
        step = max(LIBRARY_QUERY_CHARS, math.ceil(len(text) / LIBRARY_QUERIES))
        out = []
        for start in range(0, len(text), step):
            query = text[start:start + LIBRARY_QUERY_CHARS].strip()
            if not query:
                continue
            try:
                hits = self.memory.search(query, limit=3 + SEARCH_SPARE_HITS)
            except Exception:
                continue
            out.extend(self._ordered_offers((h['id'] for h in hits), taken, min(3, LIBRARY_HITS - len(out))))
            if len(out) == LIBRARY_HITS:
                break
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

    def _candidates(self, events, batch):
        receipts = {}
        for event in reversed(events):
            if event.get('kind') == 'entry' and isinstance(key := event.get('memory_id'), str):
                receipts.setdefault(key, event)
        taken = set(self.memory.replacing_ids)
        out = self._ordered_offers(receipts, taken, CANDIDATES)
        for item in out:
            item['written'] = item['written'] or str(receipts[item['id']].get('time', ''))[:10]
        if self._daily_cap() > self.spent_today():
            out.extend(self._library(batch, taken))
        return sorted(out, key=lambda c: c.get('written') or '', reverse=True)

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
    def _decisions(batch, payload, candidates):
        slots = {}
        offers = {it['id']: it for it in candidates}
        decisions, review, updates, dropped = [], [], set(), 0
        for kind, field, limit in (('update', 'updates', MAX_UPDATES), ('entry', 'entries', MAX_ENTRIES)):
            rows = payload.get(field, [])
            dropped += max(0, len(rows) - limit)
            for row in rows[:limit]:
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
                    # Reserve before review so skipped entries never renumber their siblings.
                    key = source_key(batch, chat_source(batch, item['messages'])['message_ids'])
                    index = slots.get(key, 0)
                    slots[key] = index + 1
                    item.update(source_key=key, entry_index=index, title=' '.join(row['title'].split())[:TITLE_CHARS],
                                continues=continues if isinstance(continues, str) and continues in offers else None)
                if contains_secret(text, item.get('title')):
                    rejected = {k: item[k] for k in ('kind', 'id', 'source_key', 'entry_index') if k in item}
                    review.append(dict(rejected, ref=f'd{len(review)}', problem='contains secret-like text', draft=text))
                    continue
                if kind == 'update':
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

    def _preserve_rejected_update(self, update, key):
        if any(r.get('kind') == 'update-rejected' and r.get('source_key') == key and r.get('memory_id') == update['id'] for r in self._events()):
            return
        with write_lock(self.store, self.cfg.id):
            if self.memory.refresh_visibility(update['id']):
                self.store.append(self.path, {'kind': 'update-rejected', 'memory_id': update['id'],
                                              'text': str(update.get('text') or ''), 'seen': update['seen'],
                                              'source_key': key, 'reason': 'event closed', 'time': self.budget.clock()})

    def _save_update(self, update, seen, source_key, source=None):
        mid = update['id']
        if any(r.get('kind') == 'update' and r.get('source_key') == source_key
               and r.get('memory_id') == mid for r in self._events()):
            return 'covered'
        card = self.memory.revision_target(mid)
        if card and card.get('delete_pending'):
            return 'delete-pending'
        if self.events and self.events.revision_recorded(source_key):
            # A crash can leave a committed revision without its digest receipt.
            if card:
                event = self.events.event_row_for_memory(mid)
                self.store.append(self.path, {'kind': 'update', 'memory_id': mid, 'time': self.budget.clock(),
                                              'source_key': source_key, 'event_id': event['event_id'] if event else None})
            return 'covered'
        if not card:
            return 'missing'
        if card['locked']:
            return 'locked'
        if not isinstance(seen, str) or not seen.strip():
            return 'no-version'
        previous, text = card['body'], update['text'].strip()
        if previous.strip() != seen.strip():
            return 'covered' if previous.strip() == text else 'changed'
        try:
            result, event_id, _ = revise_memory(self.memory, mid, text, previous, events=self.events,
                                                via='experience-rewrite', reason='经历整理：按后来的变化重写',
                                                source=source, source_key=source_key)
        except ProjectionLocked:
            return 'locked'
        except WriteConflict:
            return 'changed'
        if result == 'revised':
            self.store.append(self.path, {'kind': 'update', 'memory_id': mid, 'time': self.budget.clock(),
                                          'source_key': source_key, **({'event_id': event_id} if event_id else {'source': source})})
        return 'covered' if result == 'unchanged' else result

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
                self._preserve_rejected_update(item, key)
                counts.setdefault('rejected', []).append({'memory_id': mid, 'reason': 'event closed'})
            elif result == 'locked':
                draft = {'ref': 'deferred', 'kind': 'update', 'id': mid, 'draft': item['text'], 'seen': item['seen'], 'deferred': True}
                if key not in deferred and self._save_review(key, [draft], span, evidence):
                    counts['deferred'] = counts.get('deferred', 0) + 1
            elif result == 'revised':
                counts['updated'] += 1
            elif result != 'covered':
                self.store.append(self.path, {'kind': 'update-conflict', 'memory_id': mid, 'source_key': key,
                                              'reason': 'target changed, disappeared, locked, or rejected', 'time': self.budget.clock()})
                self._save_digest({})
                raise UserError('经历整理的更新没有保存；保留当前记忆并等待重试，没有推进游标。')

    def _save_review(self, key, items, covers, source):
        with write_lock(self.store, self.cfg.id):
            alive = [it for it in items if not it.get('id') or self.memory.refresh_visibility(it['id'])]
            if alive:
                self.store.append(self.path, {'kind': 'manual-review', 'source_key': key, 'items': alive, 'covers': covers,
                                              'message_ids': source['message_ids'], 'source': source, 'time': self.budget.clock()})
            return bool(alive)

    def recovery_items(self, rows=None):
        rows = self._events() if rows is None else rows
        return recovery_items(rows)

    def review_queue(self):
        return [it for it in self.recovery_items() if it['status'] in ('needs-review', 'needs-source')]

    def dismiss_review(self, source, ref):
        with self._lock, self.store.mutex:
            if not any(it['source_key'] == source and it['ref'] == ref for it in self.review_queue()):
                return False
            # One old failure can appear under both its original and migrated reference.
            matches, refs = [], {ref}
            for i, row in enumerate(self.store.read(self.failures_path)):
                if (row.get('source_key') or '') != source or not row.get('draft'):
                    continue
                legacy = legacy_failure_ref(row)
                if ref in (row.get('ref'), legacy):
                    matches.append(i)
                    refs.update((legacy, row.get('ref') or legacy))
            if matches:
                self.store.remove_records(self.failures_path, matches)
            stamp = self.budget.clock()
            for index, row in enumerate(self.store.read(self.path)):
                if row.get('kind') != 'manual-review' or (row.get('source_key') or '') != source:
                    continue
                items = list(row.get('items') or [])
                for i, item in review_slots(row):
                    if isinstance(item, dict) and item['ref'] in refs:
                        items[i] = {'ref': item['ref'], 'kind': item.get('kind'), 'id': item.get('id'),
                                    'failure_time': item.get('failure_time'), 'dismissed_at': stamp}
                if items != row.get('items', []):
                    self.store.update_record(self.path, index, {'items': items})
            return True

    def recovery_summary(self, events=None):
        items = self.recovery_items(events)
        clean = [{'ref': it['ref'], 'kind': it['kind'], 'status': it['status'],
                  'title': safe_tool_activity_detail(str(it.get('title') or ''), limit=80),
                  'memory_id': it['memory_id'], 'time': str(it.get('time') or '')[:19],
                  'attempts': it['attempts'], 'chars': len(str(it.get('draft') or '')),
                  'last_error': it['last_error'][:120]} for it in items[:12]]
        return {**recovery_counts(items), 'items': clean}

    def _recover_item(self, item, visible):
        draft = str(item.get('draft') or '').strip()
        if not draft or item.get('problem') or contains_secret(draft, item.get('title')):
            return 'archived', 'draft cannot be verified for automatic recovery', ''
        source_key, ids = item['source_key'], item.get('message_ids') or []
        if source_key.startswith('chat:') and not item.get('deferred'):
            ids = [part.split('#', 1)[0].split('@', 1)[0] for part in source_key[5:].split('|')]
        if not source_key or not ids:
            return 'archived', 'source messages missing or changed', ''
        ids = list(dict.fromkeys(ids))
        source = item['source'] if isinstance(item.get('source'), dict) else {}
        saved_at = item['time']
        if item['ref'].startswith('legacy:') and not item.get('failure_time'):
            # Old imports sometimes stamped the review with the import time.
            saved_at = next((r.get('time') for r in self.failures() if legacy_failure_ref(r) == item['ref']), None)
        versions = verified_versions(visible, ids, source.get('versions'), saved_at)
        if not versions:
            return 'archived', 'source messages missing or changed', ''
        source = {**source, **chat_source([visible[mid] for mid in ids]), 'versions': versions}
        if item['kind'] == 'entry' and item.get('title'):
            mid = self._save_entry({**item, 'text': draft}, source, source_key, item['entry_index'])
            return ('recovered', '', mid) if mid else ('covered', 'already written', '')
        if item['kind'] != 'update':
            return 'archived', 'missing title or unknown recovery kind', ''
        mid = item['memory_id']
        key = source_key if item.get('deferred') else f'{source_key}:{mid}'
        result = self._save_update({'id': mid, 'text': draft}, item.get('seen'), key, source)
        if result == 'revised':
            return 'recovered', '', mid
        status, reason = {
            'delete-pending': ('waiting', 'awaiting deletion decision'),
            'locked': ('pending', 'target locked'), 'closed': ('historical', 'target event merged or closed'),
            'missing': ('historical', 'target missing or hidden'), 'covered': ('covered', 'already in the target experience'),
            'no-version': ('archived', 'missing source version'), 'changed': ('archived', 'target changed since the draft'),
        }.get(result, ('archived', 'target changed or update not saved'))
        return status, reason, ''

    def _recover_pending(self, force=False, rows=None):
        attempted = written = 0
        visible = None
        for item in self.recovery_items(rows):
            if item['status'] not in ('pending', 'needs-source', 'needs-review'):
                continue
            if item.get('deferred') and item.get('memory_id') and self.sidecar.locked(item['memory_id']):
                continue
            if not force and (nr := aware_record_time(item.get('next_retry_at'))) is not None and self._now() < nr:
                continue
            if attempted == RECOVERY_BATCH:
                break
            attempted += 1
            attempts, memory_id = item['attempts'], ''
            try:
                if visible is None:
                    visible = {r['id']: r for r in visible_chat(self.store.read_incremental(self.chat_path))}
                status, reason, memory_id = self._recover_item(item, visible)
                if status == 'waiting':
                    continue
            except Exception as exc:
                attempts += 1
                status, reason = ('pending' if attempts < RECOVERY_ATTEMPTS else 'archived'), type(exc).__name__
            written += status == 'recovered'
            next_at = (self._now() + RECOVERY_RETRY).isoformat(timespec='seconds') if status == 'pending' else ''
            self.store.append(self.path, {
                'kind': 'recovery-state', 'source_key': item['source_key'], 'ref': item['ref'], 'status': status,
                'attempts': attempts, 'last_error': reason[:300], 'memory_id': memory_id or item.get('id') or '',
                'next_retry_at': next_at, 'time': self.budget.clock(),
            })
        return {'attempted': attempted, 'written': written}

    def _pending_digest(self):
        with BrainRead(self.memory.brain_authority.db_path) as reader:
            return read_state(reader.connection, PENDING_DIGEST)

    def _save_digest(self, batch):
        self.memory.brain_authority.write_event_rows(lambda db: write_state(db, PENDING_DIGEST, batch))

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
        self._save_digest({})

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
                decisions, review, dropped = self._decisions(batch, self._call_model(messages, info, counts), candidates)
            rows = self.store.read_incremental(self.chat_path)
            current = visible_chat(rows[batch[0]['position']:batch[-1]['position'] + 1])
            if {r['id']: r['version'] for r in current} != source['versions']:
                return 'skipped'
            if review:
                mark['unfixed'] = [{'ref': item['ref'], 'problem': item['problem']} for item in review]
                self._save_review(info['source_key'], review, info['covers'], source)
            with event_write_lock(self.cfg.id):
                if saved:
                    # Erasure can remove slots after the initial recovery read.
                    current = self._pending_digest()
                    if not current or current['key'] != saved['key'] or current['version'] != saved['version']:
                        raise UserError('待恢复的经历草稿已变化；没有推进游标。')
                    decisions = current['decisions']
                elif decisions:
                    self._save_digest(dict(key=info['source_key'], version=source['version'],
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
        if saved or decisions:
            self._save_digest({})
        return 'written' if counts['written'] or counts['updated'] else 'skipped'

    # --- what the chat and Lan see ------------------------------------------------------------
    def context(self, *, entries=None, read_tool=None):
        if not self.enabled() or self.memory is None or not self.settings['recent_days']:
            return None
        try:
            from veil.brain.recall.recall_rotation import MEMORY_READ_PAGE_CHARS, bookends
            events = self._events()
            cutoff = self._now() - timedelta(days=self.settings['recent_days'])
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
                    snippet = (bookends(text, lambda part: len(' '.join(part.split())) <= body_limit)
                               if read_tool else body[:max(0, body_limit - 1)].rstrip() + '…')
                    if body_limit < 0 or not (snippet or pointer):
                        continue
                    body = ' '.join(snippet.split())
                    line = prefix + (body + pointer).strip()
                lines.append({'id': mid, 'body': body, 'line': line})
                used += sep + len(line)
            lines.reverse()
            if entries is not None:
                entries.extend(lines)
            return {'role': 'system', 'content': '\n'.join((CONTEXT_HEADING, *(item['line'] for item in lines)))} if lines else None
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
