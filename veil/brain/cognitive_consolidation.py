"""Consolidate experiences through the versioned profile writer."""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
import uuid
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path

from openai import APITimeoutError

from veil import prompts
from veil.brain import dream_batch
from veil.brain.consolidation_state import (
    DEFAULTS, DREAM_WINDOW, POLICY_VERSION, _parse_dt, _redact_run_for_log,
    finish_batch, inputs_summary_for, load_experience_settings, load_persisted,
    load_state, parse_consolidation_output as parse_consolidation_output,
    record_failure, settings_snapshot, update_settings,
)
from veil.brain.content_safety import contains_secret as _contains_secret, redact_text
from veil.brain.dream_profile import DreamProfile
from veil.brain.dream_batch import dream_anchors
from veil.brain.recall.brain_retrieval import DEFAULTS as RETRIEVAL_DEFAULTS
from veil.brain.storage.brain_lock import write_lock
from veil.core.agent_types import BudgetExceeded, RequestNotSent, UserError, format_cny, identity_text
from veil.core.budget import UsageUnavailable
from veil.core.facts import native_token_limits, request_byte_size
from veil.core.model_settings import SettingsError, request_config

COST_CATEGORY = 'cognitive_consolidation'
PROMPT_ID = 'memory.consolidation.prompt'
TICK_SECONDS = 300


class CognitiveConsolidator:
    """Schedule, select, dispatch and recover one character’s Dream runs."""

    def __init__(self, chat):
        self.chat, self.cfg, self.store = chat, chat.cfg, chat.store
        self.budget, self.model, self._now = chat.budget, chat.model, chat.budget.clock
        self.state_file = f'{chat.cfg.id}/cognitive-consolidation-state.json'
        self.log_file = f'{chat.cfg.id}/cognitive-consolidation-runs.jsonl'
        self.evidence = DreamProfile(chat.cfg, chat.store, chat.memory, chat.profile)
        self.mutex, self._run_lock, self._scheduler = threading.RLock(), threading.Lock(), None
        self.cancel, self.chat_active = threading.Event(), threading.Event()
        self._manual = self._running_counts = None
        self.recover_interrupted()

    # Paths & settings
    def settings(self):
        return {**DEFAULTS, **load_persisted(self.store, self.cfg.id)}

    def update_settings(self, values, *, expected_revision=None):
        with self.mutex, write_lock(self.store, self.cfg.id):
            result = update_settings(self.store, self.cfg.id, values, expected_revision)
            if result['ok'] and result['updated'].get('enabled') is False:
                self.cancel.set()
            return result

    # Durable state
    def _load_state(self):
        return load_state(Path(self.store.root) / self.state_file)

    def _save_state(self, state, *, active_memory_ids=None, active_autonomy_ids=None, lock=True):
        for key, live in (('processed_memories', active_memory_ids), ('processed_autonomy', active_autonomy_ids)):
            if live is not None:
                ids = set(live)
                state[key] = {k: v for k, v in state[key].items() if k in ids}
        with (write_lock(self.store, self.cfg.id) if lock else nullcontext()):
            self.store.replace(self.state_file, state)

    def _finish_run(self, state, *, status, reason, finished_at, batch=None, **details):
        """Publish the same outcome to the scheduler, statistics and run history under the caller's lock."""
        record = {'policy_version': POLICY_VERSION, 'status': status, 'reason': reason, 'finished_at': finished_at,
                  'inputs': {}, 'results': {}, 'batch_key': '', 'cost_cny': 0.0, **details}
        state.update(in_flight=None, last_run_at=finished_at, last_run_id=record['run_id'],
                     last_status=status, last_reason=reason)
        count = status if status in ('completed', 'budget_exhausted', 'skipped') else 'failed'
        state['totals']['runs'] += 1
        state['totals'][count] += 1
        if count == 'failed':
            record_failure(state, 'consecutive_failures', finished_at)
        if status == 'completed':
            self._save_state(state, active_memory_ids=batch.get('active_memory_ids'),
                             active_autonomy_ids=batch.get('active_autonomy_ids'))
        else:
            self._save_state(state, lock=status != 'apply_failed')
        self.store.append(self.log_file, _redact_run_for_log(record))
        return dict(record, ok=status == 'completed' or reason == 'no_new_material')

    def recent_runs(self, limit=20):
        try:
            rows = self.store.read_tail(self.log_file, max(1, min(100, int(limit or 20))))
        except (OSError, UserError) as exc:
            logging.getLogger(__name__).warning('Dream run history unreadable (%s)', type(exc).__name__)
            return []
        return list(reversed([r for r in rows if isinstance(r, dict)]))

    def recover_interrupted(self):
        """Recover cleanly from an interrupted in-flight run scoped strictly to this role."""
        with self.mutex:
            state = self._load_state()
            in_flight = state['in_flight'] or {}
            req_id = in_flight.get('request_id')
            cost = in_flight.get('previous_cost', 0)
            try:
                if req_id and in_flight.get('phase') == 'not_sent':
                    self.budget.release_not_sent(req_id)
                self.budget.reconcile_unsettled({COST_CATEGORY}, character=self.cfg.id)
                if req_id:
                    cost += float(self.budget.settlement(req_id)[0])
            except (OSError, UserError) as exc:
                logging.getLogger(__name__).warning('Dream billing recovery blocked (%s)', type(exc).__name__)
                return False
            if not in_flight:
                return False
            if state['pending_commit']:
                state['in_flight'] = None
                self._save_state(state)
                return True
            stamp = self._now()
            self._finish_run(state,
                run_id=str(in_flight.get('run_id') or uuid.uuid4().hex[:12]),
                started_at=str(in_flight.get('started_at') or stamp), finished_at=stamp,
                trigger=str(in_flight.get('trigger') or 'scheduled'), status='interrupted', reason='recovered_after_restart', cost_cny=cost,
                batch_key=str(in_flight.get('batch_key') or ''), inputs=in_flight.get('inputs') or {},
            )
            return True

    # Scheduler lifecycle
    def start(self):
        from veil.brain.background_tick import PeriodicBackgroundTick
        with self.mutex:
            if self._scheduler is None:
                self._scheduler = PeriodicBackgroundTick(f'{self.cfg.id}-cognitive-consolidation', TICK_SECONDS, self.tick)
            self._scheduler.start()

    def stop(self):
        self.cancel.set()
        with self.mutex:
            sched = self._scheduler
        if sched is not None:
            sched.stop()

    def control(self, action):
        with self.mutex:
            state = self._load_state()
            if action in ('stop', 'skip'):
                self.cancel.set()
                now = _parse_dt(self._now())
                night = self._night_start(now)
                if now >= night + DREAM_WINDOW:
                    night += timedelta(days=1)
                state['skip_night'] = night.date().isoformat()
                self._save_state(state)
                return dict(ok=True, status='stopped')
            if action != 'start':
                return dict(ok=False, error='未知整理操作')
            if self._run_lock.locked() or (self._manual and self._manual.is_alive()):
                return dict(ok=True, status='already_running')
            state['skip_night'] = ''
            self._save_state(state)
            self.cancel.clear()
            self._manual = threading.Thread(target=self.run_once, kwargs={'force': True}, daemon=True)
            self._manual.start()
            return dict(ok=True, status='running')

    def tick(self, stopped=lambda: False):
        if stopped() or self.chat_active.is_set():
            return None
        try:
            return self.run_once(trigger='scheduled', force=False, stopped=stopped)
        except Exception as exc:
            logging.getLogger(__name__).warning('Scheduled Dream failed (%s)', type(exc).__name__)
            return None

    def _budget_snapshot(self):
        try:
            spent, pending = self.budget.category_totals(self.cfg.id, category=COST_CATEGORY)
            daily, monthly = self.budget.headroom()
            return dict(day=self.budget.clock()[:10], spent_cny=format_cny(spent), pending_cny=format_cny(pending),
                        remaining_cny=format_cny(max(0, min(daily, monthly))))
        except (OSError, UserError) as exc:
            logging.getLogger(__name__).warning('Dream budget category totals query failed (%s)', type(exc).__name__)
            return dict(day=self._now()[:10], unavailable=True, spent_cny=None, remaining_cny=None, pending_cny=None)

    def _due_check(self, state, values, *, trigger, force):
        if not values['enabled'] and trigger != 'manual':
            return False, 'disabled'
        now_dt = _parse_dt(self._now())
        if trigger == 'scheduled' and now_dt and state.get('skip_night') == self._night_start(now_dt).date().isoformat():
            return False, 'skipped_night'
        cooldown = None if force else _parse_dt(state.get('cooldown_until'))
        if cooldown and now_dt and now_dt < cooldown:
            return False, 'failure_backoff'
        if state['pending_commit']:
            return True, ''
        if trigger == 'scheduled' and not force and now_dt is not None:
            boundary = self._night_start(now_dt)
            if now_dt >= boundary + DREAM_WINDOW:
                return False, 'outside_dream_window'
            if last_dt := _parse_dt(state['last_success_at']):
                nights = (boundary.date() - self._night_start(last_dt.astimezone(now_dt.tzinfo)).date()).days
                if 0 < nights * 24 < values['interval_hours']:
                    return False, 'interval_not_elapsed'
        return True, ''

    def _night_start(self, moment):
        experience = (getattr(self.cfg, 'memory', None) or {}).get('experience')
        hour, minute = map(int, load_experience_settings(experience)['day_end'].split(':'))
        boundary = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return boundary - timedelta(days=1) if moment < boundary else boundary

    # Incremental batch selection
    def select_batch(self, state, *, retry=False, counts_only=False):
        memories = self.evidence.memories()
        sources = self.evidence.source_chats(memories)
        wakes, audit = self.evidence.activities()
        blocked = state['paused_items']
        paused, pending, upgrades = [], [], {}
        for group, items, key in (('processed_memories', memories, 'id'), ('processed_autonomy', wakes, 'started_at')):
            waiting = []
            for item in items:
                mid, version = item[key], item['fingerprint']
                old = state.get(group, {}).get(mid)
                if old == item.get('legacy') and old:
                    upgrades.setdefault(group, {})[mid] = version
                elif old != version and not _contains_secret(item):
                    waiting.append(item)
                    if blocked.get(item['id']) in (version, item.get('legacy', '')):
                        paused.append(item['id'])
            pending.append(waiting)
        dates = [m['created'] for m in pending[0]] + [a['started_at'] for a in pending[1]]
        counts = dict(pending_memories=len(pending[0]), pending_autonomy=len(pending[1]),
                      oldest=min(dates, default=''), paused_items=len(paused))
        if counts_only:
            return counts
        self._running_counts = counts
        if upgrades:
            with self.mutex:
                current = self._load_state()
                for group, updates in upgrades.items():
                    current[group].update({k: v for k, v in updates.items() if current[group].get(k) == state[group][k]})
                self._save_state(current)
        retry_id = next((key for key in blocked if key in paused), None) if retry else None

        turn = state.get('totals', {}).get('completed', 0)

        chosen, activity = ([m for m in items if (m['id'] == retry_id if retry_id else m['id'] not in paused)]
                            for items in pending)
        if not chosen and not activity:
            return dict(new_count=0, paused=paused, new_memories=[], anchor_memories=[], autonomy_items=[])
        excluded = {m['id'] for m in chosen} | set(paused)
        pool = [m for m in memories if m['id'] not in excluded and not _contains_secret(m)]
        sources = {m['id']: sources[m['id']] for m in chosen if m['id'] in sources}
        anchors = []
        if pool and not retry_id:
            retrieval = getattr(self.evidence.memory, 'retrieval_settings', RETRIEVAL_DEFAULTS)
            anchors = dream_anchors(self.evidence.db_path, chosen, pool, activity, sources, retrieval['candidate_k'], turn)
        if anchors:
            live = self.evidence.memories([m['id'] for m in anchors])
            self.evidence.source_chats(live)
            versions = {m['id']: m['fingerprint'] for m in live}
            anchors = [m for m in anchors if versions.get(m['id']) == m['fingerprint']]
        batch = dict(oldest_first=turn % 2, new_memories=chosen, anchor_memories=anchors, autonomy_items=activity,
                     existing_cognition=self.evidence.snapshot(), source_chats=sources,
                     autonomy_audit_stats=audit, active_memory_ids=[m['id'] for m in memories],
                     active_autonomy_ids=[a['started_at'] for a in wakes])
        return dict(batch, new_count=len(chosen) + len(activity), batch_key=dream_batch.batch_key(batch))

    # Model request and accounting
    def _request_dream(self, batch, values, stopped, run):
        from veil.chat.tool_turn import ToolTurn
        from veil.core.model_request import prepare_request
        from veil.tools.host_turn import execution_task

        if self.model is None:
            return batch, dict(reason='model_unavailable')
        try:
            cfg = request_config(self.cfg, 'dream', None, chat_limit=False)
        except SettingsError:
            return batch, dict(reason='model_unavailable')
        turn = ToolTurn.dream(self.chat, cfg, run['run_id'], stopped, self.cancel)
        _, window = native_token_limits(cfg.provider)
        limit = min(cfg.provider['max_input_tokens'], window - 1 if window else float('inf'))
        system = identity_text(prompts.text(PROMPT_ID), self.cfg)

        usage = dict(cost_cny=0.0, prompt_tokens=0, completion_tokens=0)
        prepared, messages = batch, None
        for index in turn.steps():
            if stopped():
                break
            tools = turn.offered
            if messages is None:
                messages, _, _, error, prepared = dream_batch.fit_messages(
                    system, batch, limit, as_of=self._now(), calibration=turn.context.calibration, tools=tools)
                if error:
                    return prepared or batch, dict(reason=error)
                turn.messages = turn.context.messages = messages
                turn.context.limit = limit
            while self.chat_active.is_set():
                if stopped():
                    return prepared, dict(usage, status='skipped', reason='stopped')
                self.cancel.wait(0.25)
            size = turn.context.fit_old_tool_results(tools)
            if size > limit:
                return prepared, dict(usage, reason='context_limit')
            error, request = prepare_request(cfg, self.budget, 'dream', messages, tools, is_default=True,
                                             precomputed_tokens=size, media_dir=self.store.root / cfg.id / 'media')
            if error:
                return prepared, dict(usage, reason=error)
            _, _, outbound, size, _ = request
            # A later call in the same batch can shorten or evict an earlier result.
            if turn.context.dream_reads:
                delivered = {id(m) for m in outbound}
                for message, attempt, text, revisions in turn.context.dream_reads:
                    if id(message) in delivered and message['content'] == text:
                        self.evidence.observe(prepared, attempt, text, revisions)
                turn.context.dream_reads.clear()
            models = getattr(self.cfg, 'models', None)
            if self.settings() != values or (models and models.revision != cfg.provider['_settings_revision']):
                return prepared, dict(usage, status='skipped', reason='settings_changed')
            try:
                step, size = self.budget.fit_background(cfg, outbound, COST_CATEGORY, input_tokens=size, tools=tools)
                rid, _ = self.budget.reserve(step, estimated_input_tokens=size, category=COST_CATEGORY, accounting=COST_CATEGORY)
            except BudgetExceeded:
                if not usage['prompt_tokens'] and len(prepared['new_memories'] + prepared['autonomy_items']) > 1:
                    batch['batch_limit'] = len(prepared['new_memories'] + prepared['autonomy_items']) // 2
                    messages = None
                    continue
                return prepared, dict(usage, status='budget_exhausted', reason='budget_exhausted')
            except UserError:
                return prepared, dict(usage, reason='ledger_unavailable')
            try:
                with self.mutex:
                    state = self._load_state()
                    state['in_flight'] = dict(run, request_id=rid, batch_key=prepared['batch_key'],
                                              inputs=prepared['inputs_summary'], previous_cost=usage['cost_cny'])
                    self._save_state(state)
            except BaseException:
                self.budget.release_not_sent(rid)
                raise
            try:
                response, settled = self.budget.dispatch_reserved_model(
                    rid, step, self.model, outbound, role='dream', stopped=stopped, tools=tools,
                    accounting=COST_CATEGORY, category=COST_CATEGORY, input_bytes=request_byte_size(outbound, tools),
                    accept_unknown_usage=False, message_output=True, detail=True)
            except RequestNotSent:
                with self.mutex:
                    state = self._load_state()
                    state['in_flight']['phase'] = 'not_sent'
                    self._save_state(state)
                self.budget.release_not_sent(rid)
                return prepared, dict(usage, reason='request_not_sent')
            except Exception as exc:
                self.budget.settle_upper_bound(rid, accounting=COST_CATEGORY + '-recovered')
                usage['cost_cny'] += float(self.budget.settlement(rid)[0])
                reason = ('invalid_usage' if isinstance(exc, UsageUnavailable) else
                          'timeout' if isinstance(exc, (TimeoutError, APITimeoutError)) else
                          f'provider_error: {type(exc).__name__}: {redact_text(exc)}'[:240])
                return prepared, dict(usage, reason=reason)
            if response is None:
                break
            usage['cost_cny'] += float(self.budget.settlement(rid)[0])
            if settled is False:
                return prepared, dict(usage, reason='settlement_conflict')
            message, prompt, completion, cache, finish = response
            usage.update(prompt_tokens=usage['prompt_tokens'] + prompt,
                         completion_tokens=usage['completion_tokens'] + completion,
                         cached_tokens=getattr(cache, 'tokens', cache), cache_status=getattr(cache, 'status', 'reported'))
            if finish == 'length':
                exhausted = completion and getattr(cache, 'reasoning_tokens', None) == completion
                return prepared, dict(usage, reason='reasoning_exhausted' if exhausted else 'output_truncated')
            calls = getattr(message, 'tool_calls', None)
            if not calls:
                try:
                    if finish != 'stop':
                        raise ValueError
                    parsed = parse_consolidation_output(getattr(message, 'content', message))
                except (ValueError, RecursionError):
                    return prepared, dict(usage, reason='invalid_response')
                return prepared, dict(usage, ok=True, parsed=parsed)
            with execution_task(run['run_id']):
                if not turn.execute_tool_calls(index, message):
                    if stopped():
                        break
                    return prepared, dict(usage, reason=turn.turn.tool_stop_reason or 'tool_failure')
        return prepared, dict(usage, status='skipped', reason='stopped')

    def run_once(self, *, trigger='manual', force=False, stopped=lambda: False):
        if not self._run_lock.acquire(blocking=False):
            return dict(ok=False, status='skipped', reason='already_running')
        try:
            if threading.current_thread() is not self._manual:
                self.cancel.clear()
            external_stop = stopped

            def stopped():
                return self.cancel.is_set() or external_stop()

            values = self.settings()
            with self.mutex:
                state = self._load_state()
                if isinstance(state.get('in_flight'), dict):
                    if not self.recover_interrupted():
                        return dict(ok=False, status='skipped', reason='billing_recovery_unavailable')
                    state = self._load_state()
                due, reason = self._due_check(state, values, trigger=trigger, force=force)
                if not due:
                    return dict(ok=False, status='skipped', reason=reason)
                if state['pending_commit'] is not None:
                    if stopped():
                        return dict(ok=False, status='skipped', reason='stopped')
                    return self._commit_pending(state, resumed=True)

            run = dict(run_id='cons-' + uuid.uuid4().hex[:10], started_at=self._now(), trigger=trigger)
            try:
                batch = self.select_batch(state, retry=trigger == 'manual' or force)
            except (OSError, sqlite3.Error, UserError) as exc:
                if stopped():
                    return dict(ok=False, status='skipped', reason='stopped')
                with self.mutex:
                    return self._finish_run(self._load_state(), **run, finished_at=self._now(),
                                            status='failed', reason=f'inputs_unavailable:{type(exc).__name__}')
            if not batch['new_count']:
                reason = 'material_paused' if batch.get('paused') else 'no_new_material'
                if trigger == 'manual':
                    with self.mutex:
                        return self._finish_run(self._load_state(), **run, status='skipped', reason=reason, finished_at=self._now())
                return dict(ok=True, status='skipped', reason=reason, new_count=0)
            if state['last_reason'] == 'output_truncated':
                batch['batch_limit'] = 1
            return self._run_batch(batch, values, stopped, run)
        finally:
            self._running_counts = None
            self._run_lock.release()

    def _run_batch(self, batch, values, stopped, run):
        start = time.monotonic()
        prepared, response = self._request_dream(batch, values, stopped, run)
        run['batch_key'] = prepared['batch_key']
        inputs = prepared.get('inputs_summary') or inputs_summary_for(prepared)
        finished_at, duration_ms = self._now(), int((time.monotonic() - start) * 1000)
        usage = {k: response.get(k) for k in ('prompt_tokens', 'completion_tokens', 'cached_tokens', 'cache_status')}
        usage['cost_cny'] = round(float(response.get('cost_cny') or 0), 6)

        with self.mutex:
            state = self._load_state()
            if stopped():
                response = dict(status='skipped', reason='stopped')
            if not response.get('ok'):
                status = response.get('status') or 'failed'
                reason = response.get('reason') or 'unknown'
                if reason in ('output_truncated', 'payload_too_large'):
                    items = prepared['new_memories'] + prepared['autonomy_items']
                    if len(items) == 1 and not inputs['anchor_memory_ids']:
                        item, = items
                        state['paused_items'].pop(item['id'], None)
                        state['paused_items'][item['id']] = item['fingerprint']
                return self._finish_run(state, **run, **usage, status=status, reason=reason,
                                        inputs=inputs, finished_at=finished_at, duration_ms=duration_ms)
            state['pending_commit'] = dict(run, **usage, parsed=response['parsed'], sent_batch=prepared)
            state['in_flight'] = None
            self._save_state(state)
            return self._commit_pending(state)

    def _commit_pending(self, state, *, resumed=False):
        # Stop and commit must be serialized under the same lock.
        start_mono = time.monotonic()
        pending = state['pending_commit']
        parsed, sent_batch = pending.get('parsed') or {'cognition_updates': []}, pending.get('sent_batch') or {}
        orig_cost = pending['cost_cny']
        receipt = {k: pending[k] for k in ('run_id', 'started_at', 'trigger', 'batch_key', 'prompt_tokens',
                                           'completion_tokens', 'cached_tokens', 'cache_status') if k in pending}
        receipt.update(inputs=sent_batch.get('inputs_summary', {}), cost_cny=0.0 if resumed else orig_cost,
                       original_cost_cny=orig_cost, resumed_from_pending_commit=resumed)
        try:
            result, profile_changed = self.evidence.apply(parsed, sent_batch, totals=state['totals'])
        except Exception as exc:
            return self._finish_run(self._load_state(), **receipt, status='apply_failed', reason=type(exc).__name__,
                                    finished_at=self._now(), duration_ms=int((time.monotonic() - start_mono) * 1000))
        else:
            finished_at = self._now()
            if not profile_changed:
                finish_batch(state, sent_batch)
            state.update(pending_commit=None, last_success_at=receipt['started_at'], consecutive_failures=0, cooldown_until='')
            return self._finish_run(state, **receipt, status='completed', reason='', results=result, batch=sent_batch,
                                    finished_at=finished_at, duration_ms=int((time.monotonic() - start_mono) * 1000))

    # Status
    def status(self, *, runs_limit=12, experience_page=1, experience_limit=100):
        with self.mutex:
            persisted, revision = settings_snapshot(self.store, self.cfg.id)
            values, state = {**DEFAULTS, **persisted}, self._load_state()
        budget_info = self._budget_snapshot()
        running = self._run_lock.locked() or bool(self._manual and self._manual.is_alive())
        try:
            counts = (running and self._running_counts) or self.select_batch(state, counts_only=True)
        except (OSError, sqlite3.Error, UserError):
            return dict(available=False, error='整理材料暂不可读', budget=budget_info, settings=values,
                        recent_runs=self.recent_runs(runs_limit), effective=dict(last_status=state['last_status'],
                        last_reason=state['last_reason'], consecutive_failures=state['consecutive_failures']))
        try:
            provider = request_config(self.cfg, 'dream', None, chat_limit=False).provider
            options = provider.get('_request_options', {})
            route = dict(model=provider['model'], follow_chat=provider.get('_follow_chat', True),
                         effort=options.get('reasoning_effort') or options.get('extra_body', {}).get('reasoning_effort'))
        except SettingsError:
            route = dict(model='不可用')
        if running:
            eff_code, eff_text = 'running', '正在整理'
        elif not values['enabled']:
            eff_code, eff_text = 'disabled', '已暂停'
        elif state['skip_night'] >= self._night_start(_parse_dt(self._now())).date().isoformat():
            eff_code, eff_text = 'skipped_night', '已跳过本晚'
        elif budget_info.get('unavailable'):
            eff_code, eff_text = 'budget_unavailable', '费用账本暂不可读'
        elif state['last_status'] == 'budget_exhausted':
            eff_code, eff_text = 'budget_exhausted', '上次共享预算不足，下轮重新核算'
        else:
            eff_code, eff_text = 'active', '已启用'
        if paused := counts['paused_items']:
            eff_text += f' · {paused} 条材料已暂停，点「整理一次」优先重试'
        exps = [dict(r) for r in reversed(state.get('experience_candidates') or []) if isinstance(r, dict)]
        page, limit = max(1, int(experience_page or 1)), max(1, min(500, int(experience_limit or 100)))
        start = (page - 1) * limit
        return {
            'available': True, 'policy_version': POLICY_VERSION,
            'settings': values, 'settings_revision': revision, 'defaults': dict(DEFAULTS),
            'effective': {
                'code': eff_code, 'status_text': eff_text, 'running': running,
                **route, **counts,
                'processed_memories': len(state.get('processed_memories') or {}),
                'processed_autonomy': len(state.get('processed_autonomy') or {}),
                'last_run_at': state.get('last_run_at') or '', 'last_success_at': state.get('last_success_at') or '',
                'last_status': state.get('last_status') or 'never', 'last_reason': state.get('last_reason') or '',
                'consecutive_failures': int(state.get('consecutive_failures') or 0),
                'cooldown_until': state.get('cooldown_until') or '',
                'has_pending_commit': isinstance(state.get('pending_commit'), dict),
            },
            'budget': budget_info, 'totals': dict(state.get('totals') or {}),
            'experience_candidates': exps[start:start + limit],
            'experience_paging': {'page': page, 'limit': limit, 'total': len(exps), 'pages': max(1, (len(exps) + limit - 1) // limit)},
            'recent_runs': self.recent_runs(limit=max(1, min(16, int(runs_limit or 12)))),
        }
