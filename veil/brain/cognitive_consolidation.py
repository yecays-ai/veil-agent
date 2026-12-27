"""P6-S6-3: Background cognitive consolidation and experience distillation.

Periodically synthesizes new experiences (shared memories, events, and audited autonomous
activities) with relevant past anchors and current Learned Context, submitting updates strictly
through S3 Profile maintenance (budgets, provenance, version history, and Lan sovereignty).
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from openai import APITimeoutError

from veil import prompts
from veil.brain import dream_profile
from veil.tools.recorded_tools import recorded_tool_name, recorded_target
from veil.brain.consolidation_state import (
    DEFAULTS, DREAM_WINDOW, MAX_COMMIT_ATTEMPTS, POLICY_VERSION, _parse_dt, _redact_run_for_log,
    build_run_record, count_dispatch, inputs_summary_for, load_experience_settings, load_persisted,
    load_state, parse_consolidation_output as parse_consolidation_output,
    record_failure, record_processed, settings_snapshot, update_settings,
)
from veil.brain.content_safety import contains_secret as _contains_secret, redact_text
from veil.brain.event_story import preview
from veil.brain.learned_evidence import _EvidenceBudget, current_chat_evidence
from veil.brain.profile_maintenance import ongoing_entries, relationship_entries
from veil.brain.recall.brain_retrieval import dream_anchors
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.brain_read import read_dream_memories
from veil.brain.storage.primitives import json_fingerprint
from veil.core.agent_types import BudgetExceeded, RequestNotSent, UserError, format_cny, identity_text
from veil.core.budget import UsageUnavailable
from veil.core.facts import (
    CacheUsage, activity_deliveries, activity_note, autonomy_tool_refs, conservative_token_ratio, estimate_request_tokens,
    native_token_limits, request_byte_size,
)
from veil.core.model_settings import SettingsError, request_config

COST_CATEGORY = 'cognitive_consolidation'
PROMPT_ID = 'memory.consolidation.prompt'
TICK_SECONDS = 300
MAX_OUTPUT_TOKENS = 2_048
MAX_PROCESSED_MEMORIES = 4000
MAX_PROCESSED_AUTONOMY = 2000


def _now():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _clip(text, limit=240):
    value = ' '.join(str(text or '').split()).strip()
    return value if len(value) <= limit else value[:max(1, limit - 1)] + '…'


class CognitiveConsolidator(dream_profile.DreamApplyMixin):
    """Role-scoped background cognitive consolidation with S3/S6-1/S6-2 collaboration."""

    def __init__(self, cfg, store, budget, model, *, memory=None, profile=None, now_fn=None):
        self.cfg, self.store, self.budget, self.model = cfg, store, budget, model
        self.memory, self.profile, self._now = memory, profile, now_fn or _now
        self.mutex, self._run_lock, self._scheduler = threading.RLock(), threading.Lock(), None
        self.recover_interrupted()

    # ------------------------------------------------------------------ paths & settings
    def settings_path(self):
        return f'{self.cfg.id}/cognitive-consolidation.json'

    def state_path(self):
        return f'{self.cfg.id}/cognitive-consolidation-state.json'

    def runs_path(self):
        return f'{self.cfg.id}/cognitive-consolidation-runs.jsonl'

    def _db_path(self):
        path = getattr(getattr(self.memory, 'brain_authority', None), 'db_path', None)
        if path:
            return Path(path)
        root = getattr(self.store, 'root', None)
        return Path(root) / self.cfg.id / 'brain.db' if root else None

    def settings(self):
        return {**DEFAULTS, **load_persisted(self.store, self.cfg.id)}

    def update_settings(self, values, *, expected_revision=None):
        with self.mutex, write_lock(self.store, self.cfg.id):
            result, previous_cap = update_settings(self.store, self.cfg.id, values, expected_revision)
            if result['ok'] and result['settings']['daily_budget_cny'] > previous_cap:
                st = self._load_state()
                if st.get('last_status') == 'budget_exhausted' or st.get('budget_exhausted_snapshot'):
                    st.update(cooldown_until='', budget_backoff_streak=0, budget_exhausted_snapshot=None)
                    self._save_state(st, lock=False)
            return result

    # ------------------------------------------------------------------ durable state
    def _load_state(self):
        return load_state(Path(self.store.root) / self.state_path())

    def _save_state(self, state, *, active_memory_ids=None, active_autonomy_ids=None, lock=True):
        for key, cap, live in (('processed_memories', MAX_PROCESSED_MEMORIES, active_memory_ids),
                               ('processed_autonomy', MAX_PROCESSED_AUTONOMY, active_autonomy_ids)):
            entries = state.get(key) or {}
            if live is not None and len(entries) > cap:
                live_set = set(live)
                state[key] = {k: v for k, v in entries.items() if k in live_set}
        with (write_lock(self.store, self.cfg.id) if lock else nullcontext()):
            self.store.replace(self.state_path(), state)

    def _append_run(self, record):
        self.store.append(self.runs_path(), _redact_run_for_log(record))

    def _finish_run(self, state, *, status, reason, finished_at, batch=None, **details):
        """Publish the same outcome to the scheduler, statistics and run history under the caller's lock."""
        record = build_run_record(status=status, reason=reason, finished_at=finished_at, **details)
        state.update(in_flight=None, last_run_at=finished_at, last_run_id=record['run_id'],
                     last_status=status, last_reason=reason)
        if status != 'apply_abandoned':  # The last failed attempt was already counted.
            count = status if status in ('completed', 'budget_exhausted', 'skipped') else 'failed'
            state['totals']['runs'] += 1
            state['totals'][count] += 1
            if count == 'failed':
                record_failure(state, 'consecutive_failures', finished_at, backoff=status != 'pending_commit')
            elif count == 'budget_exhausted':
                record_failure(state, 'budget_backoff_streak', finished_at)
        if status == 'completed':
            self._save_state(state, active_memory_ids=batch.get('active_memory_ids'),
                             active_autonomy_ids=batch.get('active_autonomy_ids'))
        else:
            self._save_state(state, lock=status != 'apply_failed')
        self._append_run(record)
        return dict(record, ok=status == 'completed')

    def recent_runs(self, limit=20):
        try:
            rows = self.store.read_tail(self.runs_path(), max(1, min(100, int(limit or 20))))
        except (OSError, UserError) as exc:
            logging.getLogger(__name__).warning('Dream run history unreadable (%s)', type(exc).__name__)
            return []
        return list(reversed([r for r in rows if isinstance(r, dict)]))

    def recover_interrupted(self):
        """Recover cleanly from an interrupted in-flight run scoped strictly to this role."""
        with self.mutex:
            state = self._load_state()
            in_flight = state['in_flight'] or {}
            req_id, phase = in_flight.get('request_id'), in_flight.get('phase')
            pending = state['pending_commit']
            has_pending = pending is not None
            cost = (pending or {}).get('cost_cny', 0)
            if self.budget is not None and (not in_flight or not has_pending or phase == 'dispatched'):
                try:
                    if phase == 'not_sent' and req_id:
                        self.budget.release_not_sent(req_id)
                    self.budget.reconcile_unsettled({COST_CATEGORY}, character=self.cfg.id,
                                                    request_ids={req_id} if req_id else None)
                    if phase == 'dispatched' and req_id:
                        cost, sent = self.budget.settlement(req_id)
                        if not sent:
                            phase = 'not_sent'
                except (OSError, UserError) as exc:
                    logging.getLogger(__name__).warning('Dream billing recovery blocked (%s)', type(exc).__name__)
                    return False
            if not in_flight:
                return False
            stamp = self._now()
            if phase in ('dispatched', 'applying', 'apply_failed') and not in_flight.get('counted_run'):
                count_dispatch(state, (in_flight.get('period') or in_flight.get('started_at') or stamp)[:10])
            status = 'pending_commit' if has_pending else 'interrupted'
            reason = 'interrupted_during_apply_resumable' if has_pending else f'recovered_after_restart:{phase or "unknown"}'
            self._finish_run(state,
                run_id=str(in_flight.get('run_id') or uuid.uuid4().hex[:12]),
                started_at=str(in_flight.get('started_at') or stamp), finished_at=stamp,
                trigger=str(in_flight.get('trigger') or 'scheduled'), status=status, reason=reason, cost_cny=float(cost),
                batch_key=str(in_flight.get('batch_key') or ''), inputs=in_flight.get('inputs') or {},
            )
            return True

    # ------------------------------------------------------------------ scheduler lifecycle
    def start(self):
        from veil.brain.background_tick import PeriodicBackgroundTick
        with self.mutex:
            if self._scheduler is None:
                self._scheduler = PeriodicBackgroundTick(f'{self.cfg.id}-cognitive-consolidation', TICK_SECONDS, self.tick)
            self._scheduler.start()

    def stop(self):
        with self.mutex:
            sched = self._scheduler
        if sched is not None:
            sched.stop()

    def tick(self, stopped=lambda: False):
        if stopped():
            return None
        try:
            return self.run_once(trigger='scheduled', force=False, stopped=stopped)
        except Exception as exc:
            logging.getLogger(__name__).warning('Scheduled Dream failed (%s)', type(exc).__name__)
            return None

    # ------------------------------------------------------------------ budget helpers
    def _budget_snapshot(self, values=None):
        vals = self.settings() if values is None else values
        cap, used, pending, stamp = Decimal(str(vals['daily_budget_cny'])), Decimal('0'), Decimal('0'), self._now()
        if self.budget is not None:
            try:
                stamp = self.budget.clock()
                used, pending = self.budget.category_totals(self.cfg.id, stamp=stamp, category=COST_CATEGORY)
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    'Dream budget category totals query failed (%s)', type(exc).__name__,
                )
                return {
                    'day': stamp[:10],
                    'daily_cap_cny': format_cny(cap),
                    'spent_cny': None,
                    'pending_cny': None,
                    'remaining_cny': None,
                    'unavailable': True,
                }
        return {'day': stamp[:10], 'daily_cap_cny': format_cny(cap), 'spent_cny': format_cny(used),
                'pending_cny': format_cny(pending), 'remaining_cny': format_cny(max(Decimal('0'), cap - used - pending))}

    def _budget_limits_snapshot(self, values):
        shared = {}
        for key, attr in (('shared_daily', 'daily_limit'), ('shared_monthly', 'monthly_limit')):
            try:
                fn = getattr(self.budget, attr, None)
                shared[key] = str(fn()) if callable(fn) else None
            except Exception:
                shared[key] = None
        return {'day': self._now()[:10], 'cap': str(Decimal(str(values['daily_budget_cny']))), **shared}

    def _free_model(self):
        try:
            cfg = request_config(self.cfg, 'background', 1, ceiling=True)
        except SettingsError:
            return False
        return not self.budget.estimate_reserve_amount(cfg)

    def _budget_recovered(self, state, values, today):
        if self._free_model():
            return True
        snap = state.get('budget_exhausted_snapshot')
        if not isinstance(snap, dict):
            return False
        if snap.get('day') and snap['day'] != today:
            return True
        try:
            if Decimal(str(values['daily_budget_cny'])) > Decimal(str(snap.get('cap') or '0')):
                return True
            for key, attr in (('shared_daily', 'daily_limit'), ('shared_monthly', 'monthly_limit')):
                if snap.get(key) is not None and callable(fn := getattr(self.budget, attr, None)):
                    if fn() > Decimal(str(snap[key])):
                        return True
        except Exception as exc:
            logging.getLogger(__name__).warning(
                'Dream budget recovery check failed (%s)', type(exc).__name__,
            )
        return False

    def _due_check(self, state, values, *, trigger, force):
        if not values['enabled'] and trigger != 'manual':
            return False, 'disabled'
        now_stamp = self._now()
        now_dt, today = _parse_dt(now_stamp), now_stamp[:10]
        cooldown = None if force else _parse_dt(state.get('cooldown_until'))
        waiting = cooldown and now_dt and now_dt < cooldown
        if isinstance(state.get('pending_commit'), dict):
            # Applying an already paid result needs neither a new budget nor another nightly slot.
            return (False, 'failure_backoff') if waiting else (True, '')
        if Decimal(str(values['daily_budget_cny'])) <= 0 and not self._free_model():
            return False, 'budget_cap_zero'
        runs_today = int(state.get('runs_today') or 0) if state.get('day') == today else 0
        if runs_today >= int(values['max_runs_per_day']):
            return False, 'daily_run_limit'
        if waiting and not (state.get('last_status') == 'budget_exhausted' and self._budget_recovered(state, values, today)):
            return False, 'failure_backoff'
        if trigger == 'scheduled' and not force and now_dt is not None:
            boundary = self._night_start(now_dt)
            if now_dt >= boundary + DREAM_WINDOW:
                return False, 'outside_dream_window'
            if (last_dt := _parse_dt(state.get('last_success_at'))) is not None:
                nights = (boundary.date() - self._night_start(last_dt.astimezone(now_dt.tzinfo)).date()).days
                if nights * 24 < float(values['interval_hours']):
                    return False, 'interval_not_elapsed'
        return True, ''

    def _night_start(self, moment):
        experience = (getattr(self.cfg, 'memory', None) or {}).get('experience')
        hour, minute = map(int, load_experience_settings(experience)['day_end'].split(':'))
        boundary = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return boundary - timedelta(days=1) if moment < boundary else boundary

    def _previous_night_note(self, state, batch):
        if (now := _parse_dt(self._now())) is None:
            return None
        previous = self._night_start(now) - timedelta(days=1)
        end = previous + DREAM_WINDOW
        dates = [it.get('created') for it in batch['new_memories']] + [it.get('started_at') for it in batch['autonomy_items']]
        if not any(s is not None and s < end for s in map(_parse_dt, dates)):
            return None
        success = _parse_dt(state.get('last_success_at'))
        if success and previous <= success < end:
            return None
        latest = None
        for run in self.recent_runs(limit=30):  # Newest first.
            started = _parse_dt(run.get('started_at'))
            if not started or not previous <= started < end:
                continue
            if run.get('status') == 'completed':
                return None
            if latest is None:
                latest = run
        if latest is None:
            detail = 'No Dream run was recorded. The reason is not known.'
        elif latest.get('status') == 'budget_exhausted':
            detail = 'A Dream run was skipped because the memory budget was unavailable.'
        else:
            detail = 'A Dream run did not finish successfully.'
        return {'date': previous.date().isoformat(), 'summary': detail}

    # ------------------------------------------------------------------ step 1: incremental batch selection
    def _read_db_memories(self, memory_id=None, *, select=None):
        return read_dream_memories(self._db_path(), memory_id, select=select)

    def _read_autonomy_experiences(self):
        stats = dict.fromkeys(('excluded_unclean', 'excluded_unaudited'), 0)
        rows = self.store.read_incremental(f'{self.cfg.id}/autonomy.jsonl')
        out = []
        for row in activity_deliveries(self.store, self.cfg, rows):
            if not isinstance(row, dict) or not (started := str(row.get('started_at') or '').strip()):
                continue
            # Exclude deleted/retracted wakes and any wake whose output audit reported issues.
            is_retracted = bool(row.get('deleted') or row.get('withdrawn') or row.get('retracted'))
            audit = row.get('output_audit')
            audit_failed = isinstance(audit, dict) and (
                audit.get('clean') is False or bool(isinstance(audit.get('issues'), list) and audit['issues'])
            )
            if is_retracted or audit_failed:
                stats['excluded_unclean'] += 1
                continue
            decision, result = activity_note(row), str(row.get('result') or '').strip()
            focus, next_step = str(row.get('current_focus') or '').strip(), str(row.get('next_step') or '').strip()
            tools = [t for t in row.get('tools') or [] if isinstance(t, dict) and t.get('tool')]
            ok_tools = [{'tool': recorded_tool_name(t), 'path': str(recorded_target(t, t.get('path')) or '')[:80],
                         'state': '成功', **autonomy_tool_refs(t)} for t in tools if t.get('state') == '成功'][:6]
            lab_changed = [str(p)[:100] for p in (row.get('lab_files_changed') or [])[:6]]
            if not (ok_tools or lab_changed or decision or focus):
                stats['excluded_unaudited'] += 1
                continue
            out.append({
                'id': 'autonomy:' + started, 'started_at': started, 'result': result,
                'decision': _clip(decision, 240), 'focus': _clip(focus, 140), 'next_step': _clip(next_step, 140),
                'ok_tools': ok_tools, 'lab_files_changed': lab_changed,
                'fingerprint': json_fingerprint([started, result, decision[:120], len(ok_tools), lab_changed])[:16],
            })
        return out, stats

    def _existing_cognition_snapshot(self):
        snap = {'facts': '', 'growth': '', 'section_capacity': {}, 'lan_text': {}, 'relationship_items': [], 'ongoing_items': []}
        if self.profile is None:
            return snap
        try:
            status = self.profile.status(with_text=True)
        except Exception:
            return snap
        if not isinstance(status, dict) or not status.get('available'):
            return snap
        sections, rel = status.get('sections') or {}, status.get('relationship') or {}
        for sec in ('facts', 'growth'):
            item = sections.get(sec) if isinstance(sections.get(sec), dict) else {}
            snap[sec] = str(item.get('text') or '')
            snap['lan_text'][sec] = list(item.get('lan_text') or [])
            snap['section_capacity'][sec] = {'remaining_bytes': int(item.get('remaining_bytes') or 0), 'degraded': bool(item.get('degraded'))}
        snap['section_capacity']['relationship'] = {'remaining_bytes': int(rel.get('remaining_bytes') or 0), 'degraded': bool(rel.get('degraded'))}
        snap['relationship_items'] = relationship_entries(rel.get('items') or [])
        snap['ongoing_items'] = ongoing_entries((status.get('ongoing') or {}).get('items') or [])
        return snap

    def _source_chats(self, memories):
        """Only expose chat links whose stored quote still matches its visible original."""
        ids = {ref[5:] for m in memories for ref in m.get('chat_quotes', {})}
        saved, limit = {}, None
        if ids and self.profile:
            saved = self.profile.chat_index(self.profile.root / 'chat.jsonl', _EvidenceBudget(self.profile.evidence_budget_ms),
                                            ids=ids, roles=('user', 'assistant')) or {}
            if events := self._dream_events():
                limit = events.settings['evidence_chars']
        sources = {}
        for m in memories:
            quotes = m.pop('chat_quotes', {})
            saved_at = m.pop('revision_at', None) or m.get('created')
            revision_ending = m.pop('revision_ending', False)
            if revision_ending:
                # A missing last line cannot promote an earlier quote to closing evidence.
                m['chat_refs'] = list(reversed(quotes))
                m['source_chat_id'] = next((r[5:] for r in m['chat_refs']
                                            if saved.get(r[5:], {}).get('role') != 'assistant'), None)
            versions = {}
            source = 'chat:' + (m.get('source_chat_id') or '')
            ending = m.get('ending_evidence', {})
            for ref in set(m['chat_refs']) | set(ending) | {source}:
                row, quote = saved.get(ref[5:]), quotes.get(ref)
                if current_chat_evidence(row, quote, saved_at, limit) and not _contains_secret(row['text']):
                    versions[ref] = json_fingerprint(row['text'])
            m['chat_refs'] = [ref for ref in m['chat_refs'] if ref in versions][:6]
            if revision_ending and source in versions:
                ending = {source: ' '.join(saved[source[5:]]['text'].split())}
            m['ending_evidence'] = {ref: q for ref, q in ending.items()
                                    if ref in versions and ' '.join(q.split()) == ' '.join(saved[ref[5:]]['text'].split())}
            m['chat_versions'] = {k: versions[k] for k in set(m['chat_refs']) | set(m['ending_evidence']) | {source} if k in versions}
            if source in versions:
                row = saved[source[5:]]
                sources[m['id']] = {'ref': source, 'text': _clip(row['text'], 400), 'time': row['time']}
        return sources

    @staticmethod
    def _pick_memories(changed, load, limit, now_dt):
        """Fill half by recency, then by value. Load bodies only for candidates we actually examine."""
        def value_rank(m):
            score = float(m['importance']) * 2.0
            if m['event_id']:
                score += 4.0 + min(6.0, float(m['stage_count']) * 1.5)
            if m['meaning'] or m['why_remembered']:
                score += 2.0
            if m['chat_refs']:
                score += 2.0
            if now_dt and (created := _parse_dt(m['created'])):
                score += max(0.0, 3.0 - max(0.0, (now_dt - created).total_seconds() / 86400.0) * 0.2)
            return -score, m['created'], m['id']

        chosen, examined = [], set()

        def take(order, target):
            while order and len(chosen) < target:
                chunk = order[:target - len(chosen)]
                order = order[len(chunk):]
                load(chunk)
                examined.update(m['id'] for m in chunk)
                chosen.extend(m for m in chunk if not _contains_secret(m['title'], m['body'], m['event_story']))

        take(sorted(changed, key=lambda m: (m['created'], m['id']), reverse=True), min(limit, max(1, limit // 2)))
        take(sorted((m for m in changed if m['id'] not in examined), key=value_rank), limit)
        return chosen, examined

    def _select_anchors(self, chosen, pool, activities, sources, limit, completed):
        while pool:
            ranked = dream_anchors(self._db_path(), chosen, pool, activities, sources, limit, completed)
            if not ranked:
                break
            current = {m['id']: m for m in self._read_db_memories([m['id'] for m in ranked])}
            anchors = [m for old in ranked if (m := current.get(old['id'])) and m['fingerprint'] == old['fingerprint']
                       and not _contains_secret(m['title'], m['body'], m['event_story'])]
            if len(anchors) == len(ranked):
                return anchors
            dropped = {m['id'] for m in ranked} - {m['id'] for m in anchors}
            pool = [m for m in pool if m['id'] not in dropped]
        return []

    def select_batch(self, state, values, *, min_items=0, retry_id=None):
        processed_mem = state.get('processed_memories') or {}
        processed_auto = state.get('processed_autonomy') or {}
        blocked = dict(state.get('batch_retry', {}).get('blocked', {}))
        blocked.pop(retry_id, None)
        auto_limit = values['max_autonomy_items']
        memory_limit = values['max_new_memories']
        anchor_limit = 0 if retry_id else int(values['max_anchor_memories'])
        auto_rows, auto_audit_stats = self._read_autonomy_experiences()
        new_auto = [r for r in auto_rows if auto_limit
                    and r['fingerprint'] not in (blocked.get(r['id']), processed_auto.get(r['started_at']))
                    and not _contains_secret(r['decision'], r['focus'], r['next_step'])]
        # A manual retry sends only the requested item. Count the whole backlog for the following night.
        chosen_auto = [r for r in new_auto if r['id'] == retry_id] if retry_id else new_auto[:auto_limit]

        def select(memories, load):
            eligible = [m for m in memories if blocked.get(m['id']) != m['fingerprint']] if blocked else memories
            changed = [m for m in eligible if processed_mem.get(m['id']) != m['fingerprint']]
            requested = [m for m in changed if m['id'] == retry_id] if retry_id else changed
            # The minimum applies to waiting material, before either per-request limit.
            chosen, examined = self._pick_memories(requested, load, max(memory_limit, min_items), _parse_dt(self._now()))
            available = len(chosen) + len(chosen_auto if retry_id else new_auto)
            if available < min_items:
                return {'new_count': available}
            pool = [m for m in eligible if m['id'] not in examined] if anchor_limit else []
            if pool:
                load(pool, preview=True)
            more = len(changed) > len(examined) or len(chosen) > memory_limit
            return chosen[:memory_limit], pool, [m['id'] for m in memories], more, available

        selected = self._read_db_memories(select=select)
        if isinstance(selected, dict):
            return selected
        chosen, pool, active_ids, more, available = selected
        sources = self._source_chats(chosen)
        anchors = self._select_anchors(chosen, pool, chosen_auto, sources, anchor_limit,
                                       int((state.get('totals') or {}).get('completed') or 0))
        self._source_chats(anchors)
        batch = {'new_memories': chosen, 'anchor_memories': anchors, 'autonomy_items': chosen_auto,
                 'existing_cognition': self._existing_cognition_snapshot(), 'source_chats': sources,
                 'autonomy_audit_stats': auto_audit_stats, 'active_memory_ids': active_ids,
                 'active_autonomy_ids': [a['started_at'] for a in auto_rows],
                 'more': more or len(chosen_auto) < len(new_auto)}
        return dict(batch, new_count=available, batch_key=self._batch_key(batch))

    # ------------------------------------------------------------------ step 2: model analysis
    def _build_payload(self, batch, *, excerpt_chars=260):
        def pack_mem(m):
            full = m['event_story'] or m['body']
            item = {
                'ref': 'memory:' + m['id'], 'memory_id': m['id'], 'created': m['created'][:19],
                'importance': m['importance'], 'pinned': m['pinned'], 'title': _clip(m['title'], 100),
                'excerpt': preview(full, excerpt_chars), 'truncated': len(full) > excerpt_chars,
                **({'why_remembered': _clip(m['why_remembered'], 120)} if m['why_remembered'] else {}),
                **({'meaning': _clip(m['meaning'], 120)} if m['meaning'] else {}),
                **({'user_chat_refs': m['chat_refs']} if m['chat_refs'] else {}),
            }
            if m['event_id']:
                item.update(event_ref='event:' + m['event_id'], stage_count=m['stage_count'],
                            status=m.get('event_status'), locked=bool(m.get('locked')),
                            **({'event_first_at': m['event_first_at']} if m.get('event_first_at') else {}))
                # A partial quote cannot prove that an event ended.
                ending = m.get('ending_evidence')
                if ending and all(len(quote) <= excerpt_chars for quote in ending.values()):
                    item['ending_evidence'] = ending
            return item

        existing, source_chats = batch['existing_cognition'], batch.get('source_chats') or {}
        return {
            'as_of': self._now(),
            **({'previous_night': batch['previous_night']} if batch.get('previous_night') else {}),
            'existing_cognition': {
                'facts': existing['facts'], 'growth': existing['growth'],
                'section_capacity': existing.get('section_capacity') or {}, 'lan_text': existing.get('lan_text') or {},
                'relationship': existing['relationship_items'], 'ongoing': existing['ongoing_items'],
            },
            'new_experiences': [{**pack_mem(m), **({'source_chat': source_chats[m['id']]} if m['id'] in source_chats else {})}
                                for m in batch['new_memories']],
            'related_past_anchors': [pack_mem(m) for m in batch['anchor_memories']],
            'autonomous_experiences': [
                {'ref': a['id'], 'started_at': a['started_at'][:19], 'result': a['result'], 'decision': _clip(a['decision'], 180),
                 'focus': _clip(a['focus'], 120), **({'next_step': a['next_step']} if a.get('next_step') else {}),
                 'ok_tools': a['ok_tools'][:4], 'lab_files_changed': a['lab_files_changed'][:4]}
                for a in batch['autonomy_items']
            ],
        }

    @staticmethod
    def _batch_key(batch):
        existing = batch['existing_cognition']
        return json_fingerprint([
            [(m['id'], m['fingerprint']) for m in batch['new_memories']],
            [(m['id'], m['fingerprint'], m.get('ending_evidence')) for m in batch['anchor_memories']],
            [(a['started_at'], a['fingerprint']) for a in batch['autonomy_items']],
            json_fingerprint([existing['facts'], existing['growth'], [r['text'] for r in existing['relationship_items']]])[:12],
        ])[:24]

    @staticmethod
    def _input_sizes(batch):
        new = len(batch['new_memories'])
        anchors = len(batch['anchor_memories'])
        activity = len(batch['autonomy_items'])
        if limit := batch.get('batch_limit'):
            # Split the retry allowance between sources, giving unused places to the other.
            anchors = min(anchors, limit - 1)
            activity = min(activity, max(limit // 2, limit - new))
            new = min(new, limit - activity)

        yield new, anchors, activity, float('inf')
        yield new, anchors, activity, 800
        for excerpt in (260, 180, 120):
            yield new, anchors, activity, excerpt
            # Drop optional anchors first. Keep one item per source until the shortest excerpt.
            keep_new, keep_anchors, keep_activity = new, anchors, activity
            while keep_anchors > 2:
                keep_anchors = max(2, keep_anchors - 2)
                yield new, keep_anchors, activity, excerpt
            while keep_activity > 1:
                keep_activity = max(1, keep_activity - 2)
                yield new, keep_anchors, keep_activity, excerpt
            while keep_new > 1:
                keep_new = max(1, keep_new - 2)
                yield keep_new, keep_anchors, keep_activity, excerpt
        while keep_anchors:
            keep_anchors -= 1
            yield keep_new, keep_anchors, keep_activity, excerpt
        if keep_new and keep_activity:
            yield 1, 0, 0, excerpt

    def _fit_messages(self, system, batch, max_tokens, *, calibration):
        for new, anchors, activity, excerpt in self._input_sizes(batch):
            selected = dict(batch, new_memories=batch['new_memories'][:new],
                            anchor_memories=batch['anchor_memories'][:anchors],
                            autonomy_items=batch['autonomy_items'][:activity])
            payload = self._build_payload(selected, excerpt_chars=excerpt)
            if _contains_secret(payload, system):
                return None, 0, 0, 'sensitive_payload', None
            messages = [{'role': 'system', 'content': system},
                        {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False, allow_nan=False)}]
            tokens = estimate_request_tokens(messages, calibration=calibration)
            if tokens <= max_tokens:
                sent = self._delivery_receipt(selected, payload,
                                              trimmed_new=len(batch['new_memories']) - new,
                                              trimmed_auto=len(batch['autonomy_items']) - activity)
                return messages, tokens, request_byte_size(messages), '', sent
        return None, 0, 0, 'payload_too_large', None

    def _delivery_receipt(self, selected, payload, *, trimmed_new, trimmed_auto):
        refs = {a['ref'] for a in payload['autonomous_experiences']}
        refs.update('ongoing:' + str(x['id']).strip() for x in payload['existing_cognition']['ongoing'] if str(x.get('id') or '').strip())
        receipt = {k: selected.get(k) or [] for k in ('autonomy_items', 'active_memory_ids', 'active_autonomy_ids')}
        for group, wire in (('new_memories', 'new_experiences'), ('anchor_memories', 'related_past_anchors')):
            receipt[group] = []
            for item, shown in zip(selected[group], payload[wire], strict=True):
                receipt[group].append(dict(item, whole=not shown['truncated'], ending_evidence=shown.get('ending_evidence', {})))
                refs.add(shown['ref'])
                refs.update(shown.get('user_chat_refs', ()))
                if 'event_ref' in shown:
                    refs.add(shown['event_ref'])
                if 'source_chat' in shown:
                    refs.add(shown['source_chat']['ref'])
        summary = inputs_summary_for(dict(selected, trimmed_new_count=trimmed_new, trimmed_auto_count=trimmed_auto))
        return dict(receipt, batch_key=self._batch_key(selected), batch_refs=sorted(refs), more=selected.get('more', False),
                    existing_cognition={k: selected['existing_cognition'][k] for k in ('facts', 'growth')}, inputs_summary=summary)

    def _prepare_messages(self, cfg, batch):
        provider = cfg.provider
        max_input = provider['max_input_tokens']
        _, window = native_token_limits(provider)
        if window:
            max_input = min(max_input, window - 1)
        system = identity_text(prompts.text(PROMPT_ID), self.cfg)
        calibration = conservative_token_ratio(self.budget.input_token_ratio(cfg))
        return self._fit_messages(system, batch, max_input, calibration=calibration)

    def _request_dream(self, batch, values, stopped, *, trigger, force):
        if self.model is None:
            return batch, dict(reason='model_unavailable')
        try:
            cfg = request_config(self.cfg, 'background', MAX_OUTPUT_TOKENS, ceiling=True, chat_limit=False)
        except SettingsError:
            return batch, dict(reason='model_unavailable')

        messages, tokens, size, error, prepared = self._prepare_messages(cfg, batch)
        if error:
            return batch, dict(reason=error)
        if stopped():
            return prepared, dict(status='skipped', reason='stopped')

        with self.mutex:
            state = self._load_state()
            current = self.settings()
            if current != values:
                due, reason = self._due_check(state, current, trigger=trigger, force=force)
                if not due:
                    return prepared, dict(status='skipped', reason=reason)
            cap = current['daily_budget_cny']
            try:
                cfg, tokens = self.budget.fit_background(cfg, messages, COST_CATEGORY, cap, input_tokens=tokens)
                reservation = self.budget.reserve(cfg, estimated_input_tokens=tokens, category_daily=cap,
                                                  category=COST_CATEGORY, accounting=COST_CATEGORY)
            except BudgetExceeded:
                return prepared, dict(status='budget_exhausted', reason='budget_exhausted',
                                      limits=self._budget_limits_snapshot(current))
            except UserError:
                return prepared, dict(reason='ledger_unavailable')

            ready = False
            try:
                if stopped():
                    return prepared, dict(status='skipped', reason='stopped')
                inputs = prepared['inputs_summary']
                state['in_flight'].update(
                    request_id=reservation[0], period=self.budget.reservation_period(reservation[0]),
                    phase='dispatched', batch_key=prepared['batch_key'],
                    inputs={k: inputs[k] for k in ('new_memory_ids', 'anchor_memory_ids', 'autonomy_ids')})
                self._save_state(state)
                ready = True
            finally:
                if not ready:
                    self.budget.release_not_sent(reservation[0])

        response = self._dispatch_reserved(cfg, messages, reservation[0], input_bytes=size,
                                           timeout=current['timeout_seconds'], stopped=stopped)
        if response.get('reason') == 'request_not_sent':
            try:
                self.budget.release_not_sent(reservation[0])
            except (OSError, UserError):
                # Keep the known unsent outcome until its reservation can be released.
                with self.mutex:
                    state = self._load_state()
                    state['in_flight']['phase'] = 'not_sent'
                    self._save_state(state)
                raise
        elif response.get('dispatched'):
            if not response.get('ok'):
                self.budget.settle_upper_bound(reservation[0], accounting=f'{COST_CATEGORY}-recovered')
            cost, _ = self.budget.settlement(reservation[0])
            response['cost_cny'] = float(cost)
        return prepared, response

    def _dispatch_reserved(self, cfg, messages, request_id, *, input_bytes, timeout, stopped):
        start = time.monotonic()
        try:
            response, settled = self.budget.dispatch_reserved_model(
                request_id, cfg, self.model, messages, role='background',
                accounting=COST_CATEGORY, category=COST_CATEGORY, input_bytes=input_bytes,
                accept_unknown_usage=False, json_output=True, thinking='prefer_disabled', detail=True, request_timeout=timeout)
            output, prompt, completion, cache, stop_reason = response
        except RequestNotSent:
            return dict(reason='request_not_sent')
        except UsageUnavailable:
            return dict(reason='invalid_usage', dispatched=True)
        except Exception as exc:
            prefix = 'timeout' if isinstance(exc, (TimeoutError, APITimeoutError)) else 'provider_error'
            kind = type(exc).__name__
            try:
                detail = redact_text(exc).strip()
            except Exception:
                detail = ''
            reason = f'{prefix}: {kind}: {detail}'[:240] if detail and detail != kind else f'{prefix}: {kind}'
            return dict(reason=reason, dispatched=True)

        if not isinstance(cache, CacheUsage):
            cache = CacheUsage(cache, 'reported' if cache is not None else 'unreported')
        usage = dict(dispatched=True, prompt_tokens=prompt, completion_tokens=completion,
                     cached_tokens=cache.tokens, cache_status=cache.status)
        if settled is False:
            return dict(usage, reason='settlement_conflict')
        if time.monotonic() - start > timeout:
            return dict(usage, reason='timeout')
        if stopped():
            return dict(usage, reason='stopped')
        if stop_reason != 'stop':
            return dict(usage, reason='output_truncated' if stop_reason == 'length' else 'invalid_response')
        try:
            parsed = parse_consolidation_output(output)
        except (ValueError, RecursionError):
            return dict(usage, reason='invalid_response')
        return dict(usage, ok=True, parsed=parsed)

    def run_once(self, *, trigger='manual', force=False, stopped=lambda: False):
        if not self._run_lock.acquire(blocking=False):
            return dict(ok=False, status='skipped', reason='already_running')
        try:
            values = self.settings()
            with self.mutex:
                state = self._load_state()
                if isinstance(state.get('in_flight'), dict):
                    if not self.recover_interrupted():
                        return dict(ok=False, status='skipped', reason='billing_recovery_unavailable')
                    state = self._load_state()
                pending = isinstance(state.get('pending_commit'), dict)
                due, reason = self._due_check(state, values, trigger=trigger, force=force)
                if not due:
                    return dict(ok=False, status='skipped', reason=reason)
            if pending:
                return self._commit_pending(resumed=True)

            retry = state['batch_retry']
            try:
                paused = self._paused_ids(retry, values)
                retry_id = paused[0] if paused and (trigger == 'manual' or force) else None
                continuing = retry_id or retry.get('limit') or retry.get('continuation')
                minimum = 1 if force or continuing else int(values['min_new_items'])
                batch = self.select_batch(state, values, min_items=minimum, retry_id=retry_id)
            except (OSError, sqlite3.Error, UserError) as exc:
                if stopped():
                    return dict(ok=False, status='skipped', reason='stopped')
                stamp = self._now()
                with self.mutex:
                    return self._finish_run(self._load_state(), run_id='cons-' + uuid.uuid4().hex[:10],
                                            started_at=stamp, finished_at=stamp, trigger=trigger,
                                            status='failed', reason=f'inputs_unavailable:{type(exc).__name__}')
            if batch['new_count'] < minimum:
                reason = 'below_minimum' if batch['new_count'] else 'no_new_material'
                if paused and not batch['new_count']:
                    reason = 'output_truncated_single'
                return dict(ok=True, status='skipped', reason=reason, new_count=batch['new_count'], min_required=minimum)
            if retry.get('limit'):
                batch['batch_limit'] = retry['limit']
            if trigger == 'scheduled' and not force and (note := self._previous_night_note(state, batch)):
                batch = dict(batch, previous_night=note)

            return self._run_batch(batch, values, stopped, trigger=trigger, force=force)
        finally:
            self._run_lock.release()

    def _run_batch(self, batch, values, stopped, *, trigger, force):
        run = dict(run_id='cons-' + uuid.uuid4().hex[:10], started_at=self._now(), trigger=trigger, batch_key=batch['batch_key'])
        start = time.monotonic()
        with self.mutex:
            state = self._load_state()
            state['in_flight'] = dict(run, phase='starting', counted_run=False, inputs=inputs_summary_for(batch))
            self._save_state(state)

        prepared, response = self._request_dream(batch, values, stopped, trigger=trigger, force=force)
        run['batch_key'] = prepared['batch_key']
        inputs = prepared.get('inputs_summary') or inputs_summary_for(prepared)
        finished_at, duration_ms = self._now(), int((time.monotonic() - start) * 1000)
        usage = {k: response.get(k) for k in ('prompt_tokens', 'completion_tokens', 'cached_tokens', 'cache_status')}
        usage['cost_cny'] = round(float(response.get('cost_cny') or 0), 6)

        with self.mutex:
            state = self._load_state()
            if response.get('dispatched'):
                count_dispatch(state, state['in_flight']['period'][:10])
            if not response.get('ok'):
                status = response.get('status') or 'failed'
                reason = response.get('reason') or 'unknown'
                if reason == 'output_truncated':
                    size = len(inputs['new_memory_ids']) + len(inputs['autonomy_ids'])
                    retry = state['batch_retry']
                    retry['limit'] = max(1, size // 2)
                    if size == 1 and not inputs['anchor_memory_ids']:
                        item, = prepared['new_memories'] + prepared['autonomy_items']
                        retry.setdefault('blocked', {})[item['id']] = item['fingerprint']
                if status == 'budget_exhausted':
                    state['budget_exhausted_snapshot'] = response['limits']
                return self._finish_run(state, **run, **usage, status=status, reason=reason,
                                        inputs=inputs, finished_at=finished_at, duration_ms=duration_ms)
            state['pending_commit'] = dict(run, **usage, parsed=response['parsed'], sent_batch=prepared, attempts=0)
            if isinstance(state.get('in_flight'), dict):
                state['in_flight'].update(phase='applying', counted_run=True, batch_key=run['batch_key'], inputs=inputs)
            self._save_state(state)
        return self._commit_pending()

    def _commit_pending(self, *, resumed=False):
        start_mono = time.monotonic()
        with self.mutex:
            state = self._load_state()
            pending = state.get('pending_commit')
            if not isinstance(pending, dict):
                return {'ok': False, 'status': 'skipped', 'reason': 'no_pending_commit'}
            attempts = int(pending.get('attempts') or 0)
            parsed, sent_batch = pending.get('parsed') or {'cognition_updates': []}, pending.get('sent_batch') or {}
            run_id, orig_cost = str(pending.get('run_id') or 'cons-resume'), round(float(pending.get('cost_cny') or 0.0), 6)
            receipt = dict(
                run_id=run_id, started_at=str(pending.get('started_at') or self._now()),
                trigger=str(pending.get('trigger') or 'manual'), batch_key=sent_batch.get('batch_key', ''),
                inputs=sent_batch.get('inputs_summary') or {}, cost_cny=0.0 if resumed else orig_cost,
                original_cost_cny=orig_cost, resumed_from_pending_commit=resumed,
                **{k: pending.get(k) for k in ('prompt_tokens', 'completion_tokens', 'cached_tokens', 'cache_status')},
            )
            if attempts >= MAX_COMMIT_ATTEMPTS:
                state['pending_commit'] = None
                return self._finish_run(state, **receipt, finished_at=self._now(),
                                        status='apply_abandoned', reason='max_commit_attempts_exceeded')
            pending['attempts'] = attempts + 1
            self._save_state(state)
            try:
                result, profile_changed = self._apply_outputs(parsed, sent_batch, state)
            except Exception as exc:
                return self._finish_run(self._load_state(), **receipt, status='apply_failed', reason=type(exc).__name__,
                                        finished_at=self._now(), duration_ms=int((time.monotonic() - start_mono) * 1000))
            else:
                finished_at = self._now()
                if not profile_changed:
                    record_processed(state, sent_batch)
                state.update(pending_commit=None, last_success_at=receipt['started_at'], consecutive_failures=0,
                             cooldown_until='', budget_backoff_streak=0, budget_exhausted_snapshot=None)
                return self._finish_run(state, **receipt, status='completed', reason='', results=result, batch=sent_batch,
                                        finished_at=finished_at, duration_ms=int((time.monotonic() - start_mono) * 1000))

    # ------------------------------------------------------------------ status
    def _paused_ids(self, retry, values):
        if not (blocked := retry.get('blocked')):
            return []
        # Only count the unchanged, still visible versions. Never fetch memory bodies for the overview.
        ids = [key for key in blocked if not key.startswith('autonomy:')]
        memories = self._read_db_memories(ids, select=lambda rows, load: rows) if ids and values['max_new_memories'] else []
        wakes = self._read_autonomy_experiences()[0] if len(ids) < len(blocked) and values['max_autonomy_items'] else []
        return [item['id'] for item in memories + wakes if blocked.get(item['id']) == item['fingerprint']]

    def status(self, *, runs_limit=12, experience_page=1, experience_limit=100):
        with self.mutex:
            persisted, revision = settings_snapshot(self.store, self.cfg.id)
            values, state = {**DEFAULTS, **persisted}, self._load_state()
        budget_info = self._budget_snapshot(values)
        cap, today = Decimal(budget_info['daily_cap_cny']), budget_info['day']
        remaining = None if budget_info.get('remaining_cny') is None else Decimal(budget_info['remaining_cny'])
        runs_today = int(state.get('runs_today') or 0) if state.get('day') == today else 0
        running = self._run_lock.locked()
        nights = max(1, -(-int(values['interval_hours']) // 24))
        free = self._free_model()
        if not values['enabled']:
            eff_code, eff_text = 'disabled', '已关闭（默认关闭）'
        elif cap <= 0 and not free:
            eff_code, eff_text = 'paused_budget_zero', '已开启但日额度为 ¥0（暂停运行）'
        elif remaining is None:
            eff_code, eff_text = 'budget_unavailable', '今日费用账本暂不可读（未统计为 0，发送前仍受预算上限约束）'
        elif remaining <= 0 and not free:
            eff_code, eff_text = 'budget_exhausted', '今日额度已用完（次日自动恢复）'
        elif runs_today >= values['max_runs_per_day']:
            eff_code, eff_text = 'daily_limit_reached', f"今日已达次数上限（{runs_today}/{values['max_runs_per_day']}）"
        elif running:
            eff_code, eff_text = 'running', '后台巩固运行中'
        else:
            eff_code = 'active'
            eff_text = '已启用 · 每晚检查增量' if nights == 1 else f'已启用 · 每 {nights} 晚检查增量'
        if paused := len(self._paused_ids(state['batch_retry'], values)):
            eff_text += f' · {paused} 条材料单独整理时被截断，点「整理一次」优先重试 1 条'
        exps = [dict(r) for r in reversed(state.get('experience_candidates') or []) if isinstance(r, dict)]
        page, limit = max(1, int(experience_page or 1)), max(1, min(500, int(experience_limit or 100)))
        start = (page - 1) * limit
        return {
            'available': True, 'policy_version': POLICY_VERSION, 'persistence_path': self.settings_path(),
            'settings': values, 'settings_revision': revision, 'defaults': dict(DEFAULTS),
            'effective': {
                'code': eff_code, 'status_text': eff_text, 'running': running,
                'runs_today': runs_today, 'max_runs_per_day': int(values['max_runs_per_day']),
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
            'guards': {'default_disabled': True, 'reuses_s3_governance': True,
                       'filters_unclean_and_unaudited_autonomy': True,
                       'respects_lan_locks_and_vetoes': True, 'durable_pending_commit_resume': True},
        }
