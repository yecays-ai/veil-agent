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
from veil.brain.content_safety import contains_secret
from veil.brain.event_story import preview
from veil.brain.recall.brain_retrieval import SEARCH_SPARE_HITS
from veil.brain.recent_experiences import ExperienceRecoveryMixin, FAILURE_LEDGER, REVIEW_LEDGER
from veil.brain.storage.brain_authority import LocalWriteNotSent, ProjectionLocked, Sidecar
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.brain_read import BrainRead, aware_record_time
from veil.brain.storage.brain_writer import WriteConflict
from veil.brain.storage.primitives import load_json_dict, parse_json_object
from veil.core.agent_types import BudgetExceeded, RequestFailed, UserError, character_name, format_cny, user_name
from veil.core.facts import estimate_request_tokens
from veil.core.model_settings import request_config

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
DEFAULTS = {'enabled': False, 'min_chars': 3000, 'floor_chars': 200, 'idle_minutes': 30,
            'day_end': '23:30', 'day_end_idle_minutes': 10, 'daily_budget_cny': Decimal('1'),
            'recent_days': 3, 'recent_chars': 1500}
CONTEXT_HEADING = prompts.text('memory.experience.heading')


def load_settings(raw):
    """Validated [memory.experience] table; unknown keys are refused."""
    settings = dict(DEFAULTS)
    if raw is None:
        return settings
    if not isinstance(raw, dict) or set(raw) - set(DEFAULTS):
        raise ValueError('memory.experience has unknown keys')
    for key, value in raw.items():
        if key == 'enabled':
            if type(value) is not bool:
                raise ValueError('memory.experience.enabled must be boolean')
        elif key == 'day_end':
            datetime.strptime(value, '%H:%M')
        elif key == 'daily_budget_cny':
            value = Decimal(str(value))
            if not value.is_finite() or value < 0:
                raise ValueError('memory.experience.daily_budget_cny must not be negative')
        elif type(value) is not int or value < 0:
            raise ValueError(f'memory.experience.{key} must be a whole number')
        settings[key] = value
    return settings


def experience_cap(store, path, fallback):
    full = store.root / path
    try:
        state = json.loads(full.read_text(encoding='utf-8'))
        if not isinstance(state, dict):
            return Decimal(0)
        if type(state.get('enabled')) is bool and 'daily_budget_cny' not in state:
            return fallback
        cap = Decimal(str(state['daily_budget_cny']))
        return cap if cap.is_finite() and 0 <= cap <= 1000 else Decimal(0)
    except FileNotFoundError:
        return fallback
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
        return Decimal(0)


class ExperienceMemory(ExperienceRecoveryMixin):
    def __init__(self, cfg, store, budget, model, chat_path, memory, settings):
        self.cfg, self.store, self.budget, self.model = cfg, store, budget, model
        self.chat_path, self.memory, self.settings = chat_path, memory, settings
        self.path, self.switch_path, self.failures_path = f'{cfg.id}/{REVIEW_LEDGER}', f'{cfg.id}/experience-memory.json', f'{cfg.id}/{FAILURE_LEDGER}'
        self._retried, self._failure_context, self._lock = 0, None, threading.Lock()
        self._scheduler = PeriodicBackgroundTick(f'{cfg.id}-experience-memory', TICK_SECONDS, self.tick)
        event_cfg = (cfg.memory or {}).get('events')
        self.events = memory.event_memory(model) if isinstance(event_cfg, dict) and event_cfg.get('enabled') else None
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

    def _visible(self, rows, start=0):
        for index in range(start, len(rows)):
            row = rows[index]
            content = row.get('content') if isinstance(row, dict) else None
            if (row.get('role') not in ('user', 'assistant') or not isinstance(content, str) or not content.strip()
                    or row.get('recalled') or row.get('virtual_card') or row.get('virtual_card_event')):
                continue
            if (stamp := aware_record_time(row.get('time'))) is None:
                continue
            item = {'position': index, 'id': row.get('message_id'), 'time': stamp,
                    'role': row['role'], 'text': ' '.join(content.split())}
            if row.get('autonomy_run_id'):
                origin = row.get('autonomy_origin')
                item['own'] = str(origin) if isinstance(origin, str) and origin else True
            yield item

    def _cursor(self, rows, events):
        for event in reversed(events):
            if event.get('kind') not in ('checkpoint', 'start'):
                continue
            mid = event.get('through_message_id')
            next_id = event.get('next_message_id')
            pos = event.get('through_position')
            if type(pos) is int and 0 <= pos <= len(rows):
                # Trust the saved index only when the surrounding message IDs still match (guards against edits/deletes).
                matches_next = bool(next_id and pos < len(rows) and rows[pos].get('message_id') == next_id)
                matches_prev = bool(mid and pos > 0 and rows[pos - 1].get('message_id') == mid)
                if matches_next or matches_prev:
                    return pos
            for wanted, advance in ((next_id, 0), (mid, 1)):
                if isinstance(wanted, str):
                    for i in range(len(rows) - 1, -1, -1):
                        if rows[i].get('message_id') == wanted:
                            return i + advance
            if anchors := set(event.get('through_anchors') or []):
                end = min(pos, len(rows)) if type(pos) is int and pos >= 0 else len(rows)
                for i in range(end - 1, -1, -1):
                    if rows[i].get('message_id') in anchors:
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
                                      'through_message_id': rows[start - 1].get('message_id') if start else None,
                                      'time': self.budget.clock()})
        return start

    def pending(self, events=None):
        rows = self.store.read_incremental(self.chat_path)
        events = self._events() if events is None else events
        start, progress, out = self._cursor(rows, events), self._chunk_progress(events), []
        for item in self._visible(rows, start):
            chunks = self._message_chunks(item)
            skip = max(0, int(progress.get('next_chunk') or 0)) if (progress and item.get('id') and progress.get('message_id') == item['id']) else 0
            out.extend(chunks[skip:])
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

    def due(self, pending=None):
        pending = self.pending() if pending is None else pending
        if not pending:
            return ''
        now, chars, idle = self._now(), sum(len(it['text']) for it in pending), self._now() - pending[-1]['time']
        if chars >= self.settings['min_chars'] and idle >= timedelta(minutes=self.settings['idle_minutes']):
            return 'volume'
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
        except Exception:
            pass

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
            reason = 'forced' if force and pending else self.due(pending)
            if not reason:
                return 'written' if recovery.get('written') else 'not_due'
            if not force and (retry_at := self.retry_at(events)) is not None and self._now() < retry_at:
                return 'waiting'
            batch, used = [], 0
            for item in pending:
                if batch and used + len(item['text']) > REQUEST_CHARS:
                    break
                batch.append({**item})
                used += len(item['text'])
            try:
                return self._digest(batch, reason, self._events() if recovery['written'] else events)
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
        limit, fitted = int((self.cfg.provider or {}).get('max_input_tokens') or 30000), []
        for item in candidates:
            if estimate_request_tokens(build(fitted + [item])) > limit:
                body = item['text']
                item = dict(item, whole=False, text_truncated=True)
                low, high = 0, len(body)
                while low < high:
                    mid = (low + high + 1) // 2
                    item['text'] = preview(body, mid)
                    if estimate_request_tokens(build(fitted + [item])) <= limit:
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
        return request_config(self.cfg, 'peter', MAX_OUTPUT_TOKENS)

    def _request(self, messages, stage, thinking=None):
        try:
            result = self.budget.request_model(
                self._request_cfg(), self.model, messages, accounting=COST_ACCOUNTING, category=COST_CATEGORY,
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

    def _retry_unusable_reply(self, messages, stage):
        try:
            return self._request(messages, stage, thinking='prefer_disabled')
        except BudgetExceeded as exc:
            raise UserError('整理返回的内容不可用，剩余额度不足以重试；聊天记录不受影响。') from exc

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
        output, finish, used = self._retry_unusable_reply(messages, 'first')
        if usable(output):
            return output
        self._record_failure('first', 'cut_off' if cut and finish == 'length' else 'unreadable',
                             thinking='prefer_disabled', finish_reason=finish, completion_tokens=used,
                             output=output if isinstance(output, str) else '', **({} if cut else {'format_retried': 1}))
        raise UserError('经历整理被截断：思考用完了字数，关掉思考重试也没写出结果；聊天记录不受影响。' if cut
                        else '经历整理返回的格式仍不可用；聊天记录不受影响，稍后重试。')

    @staticmethod
    def _chat_source(batch, refs=None):
        if isinstance(refs, list) and refs and all(type(n) is int and 1 <= n <= len(batch) for n in refs):
            batch = [batch[n - 1] for n in sorted(set(refs))]
        ids = list(dict.fromkeys(r['id'] for r in batch if r.get('id')))
        return {'kind': 'chat', 'from': batch[0]['time'].isoformat(), 'to': batch[-1]['time'].isoformat(),
                'message_ids': ids, 'count': len(ids)}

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

    def _save_entry(self, entry, span, source=None, source_key='', index=0):
        continues, args = entry.get('continues'), {'content': entry['text'], 'title': entry['title']}
        if source_key and self.events is None:
            for row in self._events():
                if row.get('kind') == 'entry' and row.get('source_key') == source_key and row.get('entry_index', 0) == index:
                    return row.get('memory_id')
        if self.events is not None:
            target_event = self.events.event_for_memory(continues) if continues else None
            try:
                saved = self.events.record(entry['text'], entry['title'], why='经历整理', event_id=target_event,
                                           at=(source or {}).get('to'), source=source,
                                           source_key=f'{source_key}:entry:{index}' if source_key else '', resume_batch=True)
            except Exception as exc:
                raise UserError('经历整理的事件没有保存成功；这批消息会重试，不推进游标。') from exc
            if not saved or saved.get('pending'):
                raise UserError('经历整理的事件还在等待恢复，没有推进游标。')
            memory_id, duplicate = saved.get('memory_id'), saved.get('duplicate')
            if not duplicate and continues and not target_event and memory_id:
                try:
                    self.sidecar.link(memory_id, continues)
                except Exception as exc:
                    logging.getLogger(__name__).warning('experience continuation link failed (%s)', type(exc).__name__)
            if not (duplicate and any(r.get('kind') == 'entry' and r.get('stage_id') == saved['stage_id'] for r in self._events())):
                self.store.append(self.path, {'kind': 'entry', 'memory_id': memory_id, 'stage_id': saved['stage_id'], 'time': self.budget.clock()})
            return memory_id
        if continues:
            args['link_to'] = continues
        try:
            saved = self.memory.call('hold', args, via='experience')
        except LocalWriteNotSent as exc:
            if not continues or str(exc) != 'link target no longer available':
                raise
            args.pop('link_to')
            continues = None
            saved = self.memory.call('hold', args, via='experience')
        memory_id = self.memory.created_id(saved)
        self.store.append(self.path, {'kind': 'entry', 'memory_id': memory_id, 'title': entry['title'], 'covers': span,
                                      'continues': continues, 'source_key': source_key, 'entry_index': index,
                                      'source': source, 'time': self.budget.clock()})
        return memory_id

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
        if source_key and self.events and self.events.revision_recorded(source_key):
            if self._alive(memory_id) and not any(r.get('kind') == 'update' and r.get('source_key') == source_key and r.get('memory_id') == memory_id for r in self._events()):
                event = self.events.event_row_for_memory(memory_id)
                self.store.append(self.path, {'kind': 'update', 'memory_id': memory_id, 'time': self.budget.clock(),
                                              'source_key': source_key, 'event_id': event['event_id'] if event else None})
            return 'covered' if recovery else True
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
        if status == 'merged':
            event = None
        if source_key and event is None and any(r.get('kind') == 'update' and r.get('source_key') == source_key and r.get('memory_id') == memory_id for r in self._events()):
            return 'covered' if recovery else True
        if recovery and (not isinstance(seen, str) or not seen.strip()):
            return 'no-version'
        previous = self.memory.content_for(memory_id)
        if previous is None:
            return 'missing' if recovery else False
        if recovery and previous.strip() != seen.strip():
            return 'covered' if previous.strip() == update['text'].strip() else 'changed'
        if not previous or (seen is not None and previous.strip() != seen.strip()):
            return False
        if event:
            event_id = event['event_id']
            res = self.events.revise(event_id, update['text'].strip(), self.memory.title_for(memory_id) or 'Event',
                                     seen=previous, source=source, source_key=source_key, why='经历整理：按后来的变化重写')
            if res != 'revised':
                if res == 'closed' and not recovery:
                    self._preserve_rejected_update(update, seen, source_key, 'event closed')
                return res if res in ('locked', 'closed') else False
            self.store.append(self.path, {'kind': 'update', 'memory_id': memory_id, 'time': self.budget.clock(),
                                          'event_id': event_id, 'source_key': source_key})
            return True
        text = update['text'].strip()
        if text == previous.strip():
            return True
        try:
            self.memory.call('trace', {'bucket_id': memory_id, 'content': text, 'edit_reason': '经历整理：按后来的变化重写',
                                       'expected_sha256': hashlib.sha256(previous.encode('utf-8')).hexdigest()}, via='experience-rewrite')
        except ProjectionLocked:
            return 'locked'
        except WriteConflict:
            return False
        if (stored := self.memory.content_for(memory_id)) is None or stored.strip() != text:
            raise UserError('经历整理的重写没有得到确认；原记忆的旧版本已存档。')
        self.store.append(self.path, {'kind': 'update', 'memory_id': memory_id, 'time': self.budget.clock(), 'source': source,
                                      **({'source_key': source_key} if source_key else {})})
        return True

    def _digest(self, batch, reason, events):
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
        complete = [it for it in batch if int(it.get('chunk') or 0) == int(it.get('chunks') or 1) - 1]
        mark = ({'through_message_id': complete[-1]['id'], 'through_position': complete[-1]['position'] + 1,
                 'through_anchors': [it['id'] for it in complete[-8:] if it.get('id')]} if complete
                else {'through_message_id': None, 'through_position': batch[0]['position'], 'next_message_id': batch[0]['id']})
        mark.update(messages=len(batch), chars=sum(len(it['text']) for it in batch), reason=reason,
                    covers={'from': batch[0]['time'].isoformat(), 'to': last['time'].isoformat()})
        tail = batch[-1]
        progress = ({'message_id': tail['id'], 'next_chunk': int(tail.get('chunk') or 0) + 1}
                    if int(tail.get('chunks') or 1) > 1 and int(tail.get('chunk') or 0) < int(tail.get('chunks') or 1) - 1 else None)
        span = [batch[0]['time'].isoformat(timespec='minutes'), last['time'].isoformat(timespec='minutes')]
        source = self._chat_source(batch)
        message_ids = source['message_ids']
        bits = [it['id'] if int(it.get('chunks') or 1) == 1 else f"{it['id']}#{int(it.get('chunk') or 0)}"
                for it in batch if isinstance(it.get('id'), str) and it['id']]
        source_key = ('chat:' + '|'.join(bits)) if bits else ('chat:' + ':'.join(span))
        self._failure_context = {'source_key': source_key, 'covers': span, 'message_ids': message_ids}
        written = updated = deferred = 0
        failed, rejected = [], []
        try:
            decisions, review, dropped = self._decisions(self._call_model(messages), candidates)
            failed = [{k: r[k] for k in ('title', 'id', 'problem') if k in r} for r in review]
            if review:
                self._save_review(source_key, [
                    {**{k: v for k, v in r.items() if k not in ('text', 'messages')}, 'draft': r['text'],
                     'failure_time': self.budget.clock(), 'model': str((self.cfg.provider or {}).get('model') or ''), 'what': 'unfixed_draft'}
                    for r in review], covers=span, message_ids=message_ids, source=source)
            for item in sorted(decisions, key=lambda it: it['kind'] != 'update'):
                evidence = self._chat_source(batch, item['messages'])
                if item['kind'] == 'entry':
                    written += self._save_entry(item, span, evidence, source_key, item['entry_index']) is not None
                    continue
                mid, seen, update_key = item['id'], item['seen'], f'{source_key}:{item["id"]}'
                result = self._save_update(item, seen, source_key=update_key, source=evidence)
                if result == 'closed':
                    rejected.append({'memory_id': mid, 'reason': 'event closed'})
                elif result == 'locked':
                    if not any(r.get('kind') == 'manual-review' and r.get('source_key') == update_key
                               and any(isinstance(i, dict) and i.get('deferred') for i in r.get('items') or []) for r in events):
                        draft = {'ref': 'deferred', 'kind': 'update', 'id': mid, 'draft': item['text'], 'seen': seen, 'deferred': True}
                        if self._save_review(update_key, [draft], covers=span, message_ids=message_ids, source=evidence):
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
                                          **({'retried_without_thinking': self._retried} if self._retried else {})})
            if not isinstance(exc, UserError):
                self._record_failure('save', 'error', error=type(exc).__name__, detail=str(exc)[:300])
            raise
        self.store.append(self.path, {'kind': 'checkpoint', **mark, 'written': written, 'updated': updated, 'dropped': dropped,
                                      'time': self.budget.clock(), **({'progress': progress} if progress else {}),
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
            pending = self.pending(events)
        except Exception:
            pending = []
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
            'pending_chars': sum(len(it['text']) for it in pending), 'min_chars': self.settings['min_chars'],
            'spent_today': spent, 'daily_budget_cny': format_cny(self._daily_cap()),
            'entries': sum(1 for e in events if e.get('kind') == 'entry'),
        }
