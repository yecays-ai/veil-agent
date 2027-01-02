"""Schedule Dream reviews, supply pending material, run the shared tool loop, and log real changes."""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from openai import APITimeoutError

from veil import prompts
from veil.brain.consolidation_state import (
    DEFAULTS,
    DREAM_WINDOW,
    _parse_dt,
    load_experience_settings,
    load_persisted,
    load_state,
    settings_snapshot,
    update_settings,
)
from veil.brain.content_safety import contains_secret, redact_text
from veil.brain.experience_memory import pending_chat
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.brain_read import read_dream_memories
from veil.brain.storage.primitives import json_fingerprint
from veil.core.agent_types import (
    BudgetExceeded,
    RequestNotSent,
    UserError,
    format_cny,
    identity_text,
)
from veil.core.budget import UsageUnavailable
from veil.core.facts import (
    activity_deliveries,
    activity_evidence,
    estimate_request_tokens,
    minimum_output_tokens,
    native_token_limits,
    request_byte_size,
    short_activity_text,
    visible_activity,
)
from veil.core.model_settings import SettingsError, request_config

COST_CATEGORY = 'cognitive_consolidation'
PROMPT_ID = 'memory.consolidation.prompt'
TICK_SECONDS = 300


class CognitiveConsolidator:
    """Schedule Dream, gather pending memories/activities, run the model with generic tools, and log results."""

    def __init__(self, chat):
        self.chat, self.cfg, self.store = chat, chat.cfg, chat.store
        self.budget, self.model, self._now = chat.budget, chat.model, chat.budget.clock
        self.state_file = f'{chat.cfg.id}/cognitive-consolidation-state.json'
        self.log_file = f'{chat.cfg.id}/cognitive-consolidation-runs.jsonl'
        self.mutex, self._run_lock, self._scheduler = threading.RLock(), threading.Lock(), None
        self.cancel, self.chat_active = threading.Event(), threading.Event()
        self._manual = self._running_counts = None
        try:
            self.budget.reconcile_unsettled({COST_CATEGORY}, character=self.cfg.id)
        except (OSError, UserError) as exc:
            logging.getLogger(__name__).warning('Dream startup billing reconcile skipped (%s)', type(exc).__name__)

    @property
    def _db_path(self):
        auth = getattr(getattr(self.chat, 'memory', None), 'brain_authority', None)
        if auth and getattr(auth, 'db_path', None):
            return Path(auth.db_path)
        return Path(self.store.root) / self.cfg.id / 'brain.db'

    # ---------- Settings & state ----------

    def settings(self):
        return {**DEFAULTS, **load_persisted(self.store, self.cfg.id)}

    def update_settings(self, values, *, expected_revision=None):
        with self.mutex, write_lock(self.store, self.cfg.id):
            result = update_settings(self.store, self.cfg.id, values, expected_revision)
            if result['ok'] and result['updated'].get('enabled') is False:
                self.cancel.set()
            return result

    def _load_state(self):
        return load_state(Path(self.store.root) / self.state_file)

    def _save_state(self, state, *, active_memory_ids=None, active_autonomy_ids=None, active_chat_ids=None):
        for key, live in (('processed_memories', active_memory_ids),
                          ('processed_autonomy', active_autonomy_ids),
                          ('processed_chat', active_chat_ids)):
            if live is not None:
                ids = set(live)
                state[key] = {k: v for k, v in state[key].items() if k in ids}
        with write_lock(self.store, self.cfg.id):
            self.store.replace(self.state_file, state)

    def recent_runs(self, limit=20, *, before='', required=False):
        found = not before

        def earlier(row):
            nonlocal found
            if not isinstance(row, dict):
                return False
            if not found:
                found = row.get('run_id') == before
                return False
            return True

        try:
            return list(reversed(self.store.read_tail(self.log_file, max(1, min(100, int(limit or 20))), where=earlier)))
        except (OSError, UserError) as exc:
            if required:
                raise
            logging.getLogger(__name__).warning('Dream run history unreadable (%s)', type(exc).__name__)
            return []

    # ---------- Scheduler & controls ----------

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
                state['skip_night'] = self._night_start(_parse_dt(self._now()), upcoming=True).date().isoformat()
                self._save_state(state)
                return dict(ok=True, status='stopped')
            if action != 'start':
                return dict(ok=False, error='未知整理操作')
            if self._run_lock.locked() or (self._manual and self._manual.is_alive()):
                return dict(ok=True, status='already_running')
            now = _parse_dt(self._now())
            if now < self._night_start(now) + DREAM_WINDOW:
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

    def _night_start(self, moment, *, upcoming=False):
        experience = (getattr(self.cfg, 'memory', None) or {}).get('experience')
        hour, minute = map(int, load_experience_settings(experience)['day_end'].split(':'))
        boundary = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if moment < boundary:
            boundary -= timedelta(days=1)
        if upcoming and moment >= boundary + DREAM_WINDOW:
            boundary += timedelta(days=1)
        return boundary

    def _due_check(self, state, values, *, trigger, force):
        if not values['enabled'] and trigger != 'manual':
            return False, 'disabled'
        now_dt = _parse_dt(self._now())
        if trigger == 'scheduled' and now_dt and state.get('skip_night') == self._night_start(now_dt).date().isoformat():
            return False, 'skipped_night'
        if trigger == 'scheduled' and not force and now_dt is not None:
            boundary = self._night_start(now_dt)
            if now_dt >= boundary + DREAM_WINDOW:
                return False, 'outside_dream_window'
            if last_dt := _parse_dt(state['last_success_at']):
                nights = (boundary.date() - self._night_start(last_dt.astimezone(now_dt.tzinfo)).date()).days
                if nights * 24 < values['interval_hours']:
                    return False, 'interval_not_elapsed'
        return True, ''

    # ---------- Pending materials ----------

    def _read_activities(self):
        rows = self.store.read_incremental(f'{self.cfg.id}/autonomy.jsonl')
        out = {}
        for row in activity_deliveries(self.store, self.cfg, rows):
            if not isinstance(row, dict) or not str(row.get('started_at') or '').strip() or not visible_activity(row):
                continue
            item = activity_evidence(row)
            if not any(item[k] for k in ('ok_tools', 'lab_files_changed', 'decision', 'focus')):
                continue
            item['fingerprint'] = json_fingerprint(item)[:24]
            out[item['id']] = item
        return list(out.values())

    def _pending_chat(self, state):
        exp = getattr(self.chat, 'experience', None)
        if exp is not None and not exp.enabled():
            return [], None
        return pending_chat(self.store, self.cfg.id, state, _parse_dt(self._now()))

    def _pending_materials(self, state, *, counts_only=False):
        memories = read_dream_memories(self._db_path, metadata_only=True)
        wakes = self._read_activities()
        pending_chat, active_chat_ids = self._pending_chat(state)
        proc_mem = state.get('processed_memories') or {}
        proc_auto = state.get('processed_autonomy') or {}
        pending_mem = [m for m in memories if proc_mem.get(m['id']) != m['fingerprint'] and not m['sensitive']]
        pending_auto = [a for a in wakes if proc_auto.get(a['started_at']) != a['fingerprint'] and not contains_secret(a)]
        dates = ([m['created'] for m in pending_mem if m.get('created')]
                 + [a['started_at'] for a in pending_auto if a.get('started_at')]
                 + [c['time'].isoformat() for c in pending_chat if c.get('time')])
        counts = {'pending_memories': len(pending_mem), 'pending_autonomy': len(pending_auto),
                  'pending_chat': len(pending_chat), 'oldest': min(dates, default='')}
        if counts_only:
            return counts
        pending_mem.sort(key=lambda m: (m.get('created') or '', m['id']))
        pending_auto.sort(key=lambda a: (a.get('started_at') or '', a['id']))
        return {
            'counts': counts,
            'last_success_at': state['last_success_at'],
            'new_memories': pending_mem,
            'autonomy_items': pending_auto,
            'pending_chat': pending_chat,
            'active_memory_ids': [m['id'] for m in memories],
            'active_autonomy_ids': [a['started_at'] for a in wakes],
            'active_chat_ids': active_chat_ids,
        }

    @staticmethod
    def _chat_directory(pending_chat):
        groups = {}
        for item in pending_chat:
            day = item['time'].astimezone().strftime('%Y-%m-%d')
            stamp = item['time'].astimezone().strftime('%H:%M')
            entry = groups.setdefault(day, {'date': day, 'messages': 0, 'first_at': stamp, 'last_at': stamp, 'first_id': item['id']})
            entry['messages'] += 1
            entry['last_at'] = stamp
        return list(groups.values())

    def _build_messages(self, materials, limit, calibration, tools, provider):
        from veil.persona.persona_versions import sync_persona
        head = []
        if persona := sync_persona(self.cfg):
            head.append({'role': 'system', 'content': persona})
        head.append({'role': 'system', 'content': identity_text(prompts.text(PROMPT_ID, self.chat), self.cfg)})
        previous = next((r['note'] for r in self.recent_runs() if r.get('status') == 'completed' and r.get('note')), '')
        payload = {'as_of': self._now(), 'last_success_at': materials['last_success_at'],
                   'last_review': previous, **materials['counts']}
        directory = {
            'new_memories': [{'memory_id': m['id'], 'title': m['title'], 'created': m['created'],
                              **({'event_id': m['event_id']} if m.get('event_id') else {}),
                              **({'locked': True} if m.get('locked') else {})} for m in materials['new_memories']],
            'autonomy_activities': [{'activity_id': a['id'], 'started_at': a['started_at'], 'result': a['result'],
                                     'focus': short_activity_text(a['focus'] or a['decision'], 100)}
                                    for a in materials['autonomy_items']],
            **({'unreviewed_chat_days': self._chat_directory(materials['pending_chat'])} if materials.get('pending_chat') else {}),
        }
        # A directory is a clue, not a batch or an assertion that anything was read.
        # If the index is too large, the ordinary browsing tools remain available.
        msg = lambda content: [*head, {'role': 'user', 'content': json.dumps(content, ensure_ascii=False, allow_nan=False)}]
        fallback = {'directory': 'Use mem_shelf, my_log, or dig_back with pending_only=true to find pending material; omit it to browse older material.'}
        if len(json.dumps(directory, ensure_ascii=False).encode('utf-8')) > (self.cfg.tools or {}).get('max_result_bytes', 8192):
            directory = fallback
        messages = msg({**payload, **directory})
        if estimate_request_tokens(messages, tools, calibration=calibration, provider=provider) > limit:
            payload['last_review'] = ''
            messages = msg({**payload, **directory})
            if estimate_request_tokens(messages, tools, calibration=calibration, provider=provider) > limit:
                messages = msg({**payload, **fallback})
        return messages

    # ---------- Model execution ----------

    def _dispatch_dream_step(self, cfg, window, outbound, tools, size, stopped, usage):
        try:
            tokens, size = self.budget.fit_request(
                cfg,
                cfg.max_output_tokens,
                messages=outbound,
                tools=tools,
                context_window=window,
                estimated_input_tokens=size,
            )
            if tokens < minimum_output_tokens(cfg.provider):
                raise BudgetExceeded('共享预算不足')
            step = replace(cfg, max_output_tokens=tokens)
            rid, _ = self.budget.reserve(
                step, estimated_input_tokens=size, category=COST_CATEGORY, accounting=COST_CATEGORY,
            )
        except BudgetExceeded:
            return None, {**usage, 'status': 'budget_exhausted', 'reason': 'budget_exhausted'}
        except UserError:
            return None, {**usage, 'status': 'failed', 'reason': 'ledger_unavailable'}

        try:
            response, settled = self.budget.dispatch_reserved_model(
                rid, step, self.model, outbound, role='dream', stopped=stopped, tools=tools, max_tokens=tokens,
                accounting=COST_CATEGORY, input_bytes=request_byte_size(outbound, tools, provider=cfg.provider),
                accept_unknown_usage=False, message_output=True, detail=True,
            )
        except RequestNotSent:
            return None, {**usage, 'status': 'failed', 'reason': 'request_not_sent'}
        except Exception as exc:
            self.budget.settle_upper_bound(rid, accounting=COST_CATEGORY + '-recovered')
            usage['cost_cny'] += float(self.budget.settlement(rid)[0])
            reason = (
                'invalid_usage' if isinstance(exc, UsageUnavailable)
                else 'timeout' if isinstance(exc, (TimeoutError, APITimeoutError))
                else f'provider_error: {type(exc).__name__}: {redact_text(str(exc))[:160]}'
            )
            return None, {**usage, 'status': 'failed', 'reason': reason}

        if response is None:
            return None, {**usage, 'status': 'skipped', 'reason': 'stopped'}
        usage['cost_cny'] += float(self.budget.settlement(rid)[0])
        if settled is False:
            return None, {**usage, 'status': 'failed', 'reason': 'settlement_conflict'}
        return response, None

    def _run_model(self, materials, values, stopped, run_id):
        from veil.chat.tool_turn import ToolTurn
        from veil.core.model_request import prepare_request
        from veil.tools.host_turn import execution_task

        if self.model is None:
            return {'status': 'failed', 'reason': 'model_unavailable'}
        try:
            cfg = request_config(self.cfg, 'dream', None, chat_limit=False)
        except SettingsError:
            return {'status': 'failed', 'reason': 'model_unavailable'}

        turn = ToolTurn.dream(self.chat, cfg, run_id, stopped, self.cancel)
        turn.turn.dream_pending = {
            'mem_shelf': frozenset(m['id'] for m in materials['new_memories']),
            'my_log': frozenset(a['started_at'] for a in materials['autonomy_items']),
            'dig_back_versions': {c['id']: c['version'][:16] for c in materials.get('pending_chat') or ()},
        }
        turn.chat_versions.update(turn.turn.dream_pending['dig_back_versions'])
        _, window = native_token_limits(cfg.provider)
        limit = min(cfg.provider['max_input_tokens'], window - 1 if window else float('inf'))
        usage = {
            'cost_cny': 0.0,
            'model_responses': 0,
            'prompt_tokens': 0,
            'completion_tokens': 0,
            'cached_tokens': 0,
            'model': cfg.provider['model'],
            'changes': turn.context.dream_changes,
            'edited_memories': turn.context.dream_edited_memories,
            'read_memories': turn.context.dream_completed_reads,
            'read_activities': turn.context.dream_activity_reads,
            'read_chats': turn.context.dream_chat_reads,
        }
        messages = None

        for index in turn.steps():
            if stopped():
                return {**usage, 'status': 'skipped', 'reason': 'stopped'}
            tools = turn.offered
            if messages is None:
                messages = self._build_messages(materials, limit, turn.context.calibration, tools, cfg.provider)
                turn.messages = turn.context.messages = messages
                turn.context.limit = limit
                turn.context.dream_base = len(messages)

            while self.chat_active.is_set():
                if stopped():
                    return {**usage, 'status': 'skipped', 'reason': 'stopped'}
                self.cancel.wait(0.25)

            base = turn.context.dream_base
            turn.context.history_start, turn.context.history_count = base, len(messages) - base
            turn.context.fit_step(tools)
            size = self.budget.input_tokens(cfg, messages, tools)
            if size > limit:
                return {**usage, 'status': 'failed', 'reason': 'context_limit'}
            error, request = prepare_request(
                cfg, self.budget, 'dream', messages, tools, is_default=True,
                precomputed_tokens=size, media_dir=self.store.root / cfg.id / 'media',
            )
            if error:
                return {**usage, 'status': 'failed', 'reason': error}
            _, _, outbound, size, _ = request
            models = getattr(self.cfg, 'models', None)
            if self.settings() != values or (models and models.revision != cfg.provider['_settings_revision']):
                return {**usage, 'status': 'skipped', 'reason': 'settings_changed'}

            response, early = self._dispatch_dream_step(cfg, window, outbound, tools, size, stopped, usage)
            if early is not None:
                return early
            message, prompt, completion, cache, finish = response
            usage['model_responses'] += 1
            turn.accept_read_receipts(outbound)
            usage['prompt_tokens'] += prompt
            usage['completion_tokens'] += completion
            usage['cached_tokens'] += int(getattr(cache, 'tokens', 0) or 0)
            if stopped():
                return {**usage, 'status': 'skipped', 'reason': 'stopped'}

            if finish == 'length':
                exhausted = completion and getattr(cache, 'reasoning_tokens', None) == completion
                return {**usage, 'status': 'failed', 'reason': 'reasoning_exhausted' if exhausted else 'output_truncated'}
            calls = getattr(message, 'tool_calls', None)
            if not calls:
                note = redact_text(str(getattr(message, 'content', '') or '').strip())
                if not note:
                    return {**usage, 'status': 'failed', 'reason': 'empty_response'}
                return {**usage, 'ok': True, 'status': 'completed', 'reason': '', 'note': note}
            with execution_task(run_id):
                if not turn.execute_tool_calls(index, message):
                    if stopped():
                        return {**usage, 'status': 'skipped', 'reason': 'stopped'}
                    return {**usage, 'status': 'failed', 'reason': turn.turn.tool_stop_reason or 'tool_failure'}
        return {**usage, 'status': 'skipped', 'reason': 'stopped'}

    def run_once(self, *, trigger='manual', force=False, stopped=lambda: False):
        if not self._run_lock.acquire(blocking=False):
            return {'ok': False, 'status': 'skipped', 'reason': 'already_running'}
        try:
            if threading.current_thread() is not self._manual:
                self.cancel.clear()
            external_stop = stopped
            is_stopped = lambda: self.cancel.is_set() or external_stop()

            values = self.settings()
            with self.mutex:
                state = self._load_state()
                due, reason = self._due_check(state, values, trigger=trigger, force=force)
                if not due:
                    return {'ok': False, 'status': 'skipped', 'reason': reason}

            run_id, started_at, start_mono = 'cons-' + uuid.uuid4().hex[:10], self._now(), time.monotonic()
            try:
                materials = self._pending_materials(state)
            except (OSError, sqlite3.Error, UserError) as exc:
                return self._finish(run_id, started_at, trigger, 'failed', f'inputs_unavailable:{type(exc).__name__}')
            self._running_counts = materials['counts']
            if trigger != 'manual' and not materials['new_memories'] and not materials['autonomy_items'] and not materials.get('pending_chat'):
                return self._finish(run_id, started_at, trigger, 'skipped', 'no_new_material')

            if hasattr(getattr(self.chat, 'profile', None), 'reverify_relationship_evidence'):
                try:
                    self.chat.profile.reverify_relationship_evidence()
                except Exception as exc:
                    logging.getLogger(__name__).warning('Dream relationship reverify skipped (%s)', type(exc).__name__)

            with prompts.scoped(self.chat):
                outcome = self._run_model(materials, values, is_stopped, run_id)
            duration_ms = int((time.monotonic() - start_mono) * 1000)
            return self._record_outcome(run_id, started_at, trigger, materials, outcome, duration_ms)
        finally:
            self._running_counts = None
            self._run_lock.release()

    def _finish(self, run_id, started_at, trigger, status, reason, *, extra=None, advance=None, active=None):
        finished_at = self._now()
        record = {
            'run_id': run_id, 'started_at': started_at, 'finished_at': finished_at,
            'trigger': trigger, 'status': status, 'reason': reason,
            'inputs': {}, 'changes': [], 'cost_cny': 0.0, **(extra or {}),
        }
        with self.mutex:
            state = self._load_state()
            if not state['chat_started_at']:
                state['chat_started_at'] = started_at
            state.update(last_run_at=finished_at, last_run_id=run_id, last_status=status, last_reason=reason)
            if status in ('failed', 'budget_exhausted') or reason == 'no_new_material':
                started = _parse_dt(started_at)
                night = self._night_start(started)
                if started < night + DREAM_WINDOW:
                    state['skip_night'] = max(state['skip_night'], night.date().isoformat())
            if status == 'completed':
                state['last_success_at'] = started_at
                if advance:
                    state['processed_memories'].update(advance['memories'])
                    state['processed_autonomy'].update(advance['autonomy'])
                    state['processed_chat'].update(advance.get('chat') or {})
                self._save_state(state, active_memory_ids=(active or {}).get('memories'),
                                 active_autonomy_ids=(active or {}).get('autonomy'),
                                 active_chat_ids=(active or {}).get('chat'))
            else:
                self._save_state(state)
        self.store.append(self.log_file, record)
        return dict(record, ok=status == 'completed' or reason == 'no_new_material')

    def _record_outcome(self, run_id, started_at, trigger, materials, outcome, duration_ms):
        reads = outcome.get('read_memories') or {}
        activities = outcome.get('read_activities') or {}
        chats = outcome.get('read_chats') or {}
        sent_mem = [m for m in materials['new_memories'] if reads.get(m['id']) == m['read_revision']]
        sent_auto = [a for a in materials['autonomy_items'] if activities.get(a['started_at']) == a['fingerprint']]
        sent_chat = [c for c in (materials.get('pending_chat') or ()) if chats.get(c['id']) == c['version'][:16]]
        status = outcome.get('status') or 'failed'
        reason = outcome.get('reason') or ''
        advance = None
        edited = outcome.get('edited_memories') or {}
        if status == 'completed':
            mem_marks = {m['id']: m['fingerprint'] for m in sent_mem}
            pending_ids = {m['id'] for m in materials['new_memories']}
            # Writing a continuation doesn't show the model the rest of an unread memory.
            mem_marks.update((mid, version) for mid, version in edited.items()
                             if mid not in pending_ids or mid in mem_marks)
            auto_marks = {a['started_at']: a['fingerprint'] for a in sent_auto}
            chat_marks = {c['id']: c['version'][:16] for c in sent_chat}
            advance = {'memories': mem_marks, 'autonomy': auto_marks, 'chat': chat_marks}
            if trigger == 'scheduled' and not (sent_mem or sent_auto or sent_chat):
                reason = 'no_pending_progress'
        extra = {
            'model': outcome.get('model') or '',
            'inputs': {'new_memory_ids': [m['id'] for m in sent_mem],
                       'autonomy_ids': [a['id'] for a in sent_auto],
                       'chat_ids': [c['id'] for c in sent_chat]},
            'changes': list(outcome.get('changes') or []),
            'note': outcome.get('note') or '',
            'cost_cny': round(float(outcome.get('cost_cny') or 0.0), 6),
            'model_responses': outcome.get('model_responses') or 0,
            'prompt_tokens': outcome.get('prompt_tokens') or 0,
            'completion_tokens': outcome.get('completion_tokens') or 0,
            'cached_tokens': outcome.get('cached_tokens') or 0,
            'duration_ms': duration_ms,
        }
        active = {'memories': [*materials['active_memory_ids'], *edited],
                  'autonomy': materials['active_autonomy_ids'],
                  'chat': materials.get('active_chat_ids')}
        return self._finish(run_id, started_at, trigger, status, reason, extra=extra, advance=advance, active=active)

    # ---------- Status & budget ----------

    def _budget_snapshot(self):
        try:
            spent, pending = self.budget.category_totals(self.cfg.id, category=COST_CATEGORY)
            daily, monthly = self.budget.headroom()
            return dict(day=self.budget.clock()[:10], spent_cny=format_cny(spent), pending_cny=format_cny(pending),
                        remaining_cny=format_cny(max(0, min(daily, monthly))))
        except (OSError, UserError) as exc:
            logging.getLogger(__name__).warning('Dream budget category totals query failed (%s)', type(exc).__name__)
            return dict(day=self._now()[:10], unavailable=True, spent_cny=None, remaining_cny=None, pending_cny=None)

    def history(self, *, before=''):
        runs = self.recent_runs(13, before=before, required=True)
        page = {'available': True, 'recent_runs': runs[:12],
                'next_before': runs[11]['run_id'] if len(runs) > 12 else ''}
        if not before:
            saved = self._load_state().get('experience_candidates') or []
            fields = ('id', 'trigger_condition', 'experience_type', 'guidance', 'reason', 'evidence_refs')
            page['experience_candidates'] = [{k: row[k] for k in fields if k in row}
                                             for row in reversed(saved) if isinstance(row, dict)]
        return page

    def status(self, *, runs_limit=12):
        with self.mutex:
            persisted, revision = settings_snapshot(self.store, self.cfg.id)
            values, state = {**DEFAULTS, **persisted}, self._load_state()
        budget_info = self._budget_snapshot()
        running = self._run_lock.locked() or bool(self._manual and self._manual.is_alive())
        try:
            counts = (running and self._running_counts) or self._pending_materials(state, counts_only=True)
        except (OSError, sqlite3.Error, UserError):
            return dict(available=False, error='整理材料暂不可读', budget=budget_info, settings=values,
                        recent_runs=self.recent_runs(runs_limit),
                        effective={'last_status': state['last_status'], 'last_reason': state['last_reason']})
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
        elif state['skip_night'] == self._night_start(_parse_dt(self._now()), upcoming=True).date().isoformat():
            if state['last_status'] == 'budget_exhausted':
                eff_code, eff_text = 'budget_exhausted', '共享预算不足，本晚暂停自动整理，可手动继续'
            else:
                eff_code, eff_text = 'skipped_night', ('整理失败，本晚暂停自动重试，可手动继续'
                                                        if state['last_status'] == 'failed' else '已跳过本晚')
                if state['last_reason'] == 'no_new_material':
                    eff_text = '本晚没有待整理材料，等待下次'
        elif budget_info.get('unavailable'):
            eff_code, eff_text = 'budget_unavailable', '费用账本暂不可读'
        elif state['last_status'] == 'budget_exhausted':
            eff_code, eff_text = 'budget_exhausted', '上次共享预算不足，下轮重新核算'
        elif self._due_check(state, values, trigger='scheduled', force=False)[1] == 'interval_not_elapsed':
            eff_code, eff_text = 'interval_not_elapsed', '本次自动整理已结束，等待下次'
        else:
            eff_code, eff_text = 'active', '已启用'
        return {
            'available': True,
            'settings': values, 'settings_revision': revision, 'defaults': dict(DEFAULTS),
            'effective': {
                'code': eff_code, 'status_text': eff_text, 'running': running,
                **route, **counts,
                'processed_memories': len(state.get('processed_memories') or {}),
                'processed_autonomy': len(state.get('processed_autonomy') or {}),
                'processed_chat': len(state.get('processed_chat') or {}),
                'last_run_at': state.get('last_run_at') or '', 'last_success_at': state.get('last_success_at') or '',
                'last_status': state.get('last_status') or 'never', 'last_reason': state.get('last_reason') or '',
            },
            'budget': budget_info,
            'recent_runs': self.recent_runs(limit=max(1, min(16, int(runs_limit or 12)))),
        }
