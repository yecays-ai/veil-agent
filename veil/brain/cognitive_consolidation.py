"""P6-S6-3: Background cognitive consolidation and experience distillation.

Periodically synthesizes cognitively valuable new experiences (shared chat memories, events,
and audited autonomous activities) together with relevant past anchors and current Learned
Context, producing new or revised cognition submitted strictly through S3
Profile maintenance (enforcing section budgets, evidence provenance,
version history, and Lan lock/correction/veto sovereignty — never a parallel store).

Default disabled (`enabled=False`) for safe gray-scale rollout, with independent scheduling,
daily cost cap in the shared Budget ledger, crash recovery, idempotency, and redacted run logs.
"""
from __future__ import annotations

import json

from veil.brain.storage.brain_read import read_dream_memories
import threading
import time
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from openai import APITimeoutError

from veil import prompts
from veil.brain.event_story import preview
from veil.core.facts import (autonomy_tool_refs, conservative_token_ratio, estimate_request_tokens,
                             native_token_limits, request_byte_size)
from veil.brain.learned_evidence import (
    _EvidenceBudget,
)
from veil.brain import dream_profile
from veil.brain.recall.brain_retrieval import dream_anchors
from veil.brain.profile_maintenance import ongoing_entries, relationship_entries
from veil.brain.consolidation_state import (
    DEFAULTS, POLICY_VERSION, load_persisted, load_state, settings_from, settings_snapshot, update_settings,
    _parse_dt,
    _sha, _redact_run_for_log, build_run_record, inputs_summary_for,
    parse_consolidation_output as parse_consolidation_output,
)
from veil.brain.content_safety import contains_secret as _contains_secret
from veil.brain.storage.brain_lock import write_lock
from veil.core.agent_types import identity_text, BudgetExceeded, UserError, format_cny
COST_CATEGORY = 'cognitive_consolidation'
COST_ACCOUNTING = 'cognitive_consolidation'
PROMPT_ID = 'memory.consolidation.prompt'

TICK_SECONDS = 300
from veil.core.model_settings import SettingsError, request_config
MAX_OUTPUT_TOKENS = 2_048
MAX_PROCESSED_MEMORIES = 4000
MAX_PROCESSED_AUTONOMY = 2000
MAX_PROCESSED_BATCHES = 500
DREAM_WINDOW = timedelta(hours=8)
MAX_COMMIT_ATTEMPTS = 3

def _now():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _clip(text, limit=240):
    value = ' '.join(str(text or '').split()).strip()
    return value if len(value) <= limit else value[:max(1, limit - 1)] + '…'


class CognitiveConsolidator(dream_profile.DreamApplyMixin):
    """Role-scoped background cognitive consolidation with S3/S6-1/S6-2 collaboration."""

    def __init__(self, cfg, store, budget, model, *, memory=None, profile=None, now_fn=None):
        self.cfg = cfg
        self.store = store
        self.budget = budget
        self.model = model
        self.memory = memory
        self.profile = profile
        self._now = now_fn or _now
        self.mutex = threading.RLock()
        self._run_lock = threading.Lock()
        self._scheduler = None
        self.recover_interrupted()

    # ------------------------------------------------------------------ paths & settings
    def settings_path(self):
        return f'{self.cfg.id}/cognitive-consolidation.json'

    def state_path(self):
        return f'{self.cfg.id}/cognitive-consolidation-state.json'

    def runs_path(self):
        return f'{self.cfg.id}/cognitive-consolidation-runs.jsonl'

    def _db_path(self):
        auth = getattr(self.memory, 'brain_authority', None) if self.memory is not None else None
        path = getattr(auth, 'db_path', None) if auth is not None else None
        if path:
            return Path(path)
        root = getattr(self.store, 'root', None)
        return Path(root) / self.cfg.id / 'brain.db' if root else None

    def settings(self):
        return settings_from(load_persisted(self.store, self.cfg.id))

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
        # Bound auxiliary maps without evicting live active memory/autonomy fingerprints.
        for key, cap in (
            ('processed_batches', MAX_PROCESSED_BATCHES),
        ):
            mapping = state.get(key)
            if isinstance(mapping, dict) and len(mapping) > cap:
                keys = list(mapping.keys())[-cap:]
                state[key] = {k: mapping[k] for k in keys}
        pm = state.get('processed_memories')
        if isinstance(pm, dict) and len(pm) > MAX_PROCESSED_MEMORIES and active_memory_ids is not None:
            active_set = set(active_memory_ids)
            state['processed_memories'] = {k: v for k, v in pm.items() if k in active_set}
        pa = state.get('processed_autonomy')
        if isinstance(pa, dict) and len(pa) > MAX_PROCESSED_AUTONOMY and active_autonomy_ids is not None:
            active_set = set(active_autonomy_ids)
            state['processed_autonomy'] = {k: v for k, v in pa.items() if k in active_set}

        if lock:
            with write_lock(self.store, self.cfg.id):
                self._write_state_locked(state)
        else:
            self._write_state_locked(state)

    def _write_state_locked(self, state):
        self.store.replace(self.state_path(), state)

    _build_run_record = staticmethod(build_run_record)

    def _append_run(self, record):
        self.store.append(self.runs_path(), _redact_run_for_log(record))

    def recent_runs(self, limit=20):
        try:
            rows = self.store.read_tail(self.runs_path(), max(1, min(100, int(limit or 20))))
        except Exception:
            return []
        return list(reversed([r for r in rows if isinstance(r, dict)]))

    def _reconcile_role_reservation(self, request_id=''):
        reconcile = getattr(self.budget, 'reconcile_unsettled', None)
        if not callable(reconcile):
            return
        try:
            req_ids = {request_id} if request_id else None
            reconcile({COST_ACCOUNTING}, character=self.cfg.id, request_ids=req_ids)
        except TypeError:
            try:
                reconcile({COST_ACCOUNTING})
            except Exception:
                pass
        except Exception:
            pass

    def recover_interrupted(self):
        """Recover cleanly from an interrupted in-flight run scoped strictly to this role.

        If a durable `pending_commit` checkpoint already captured the completed model output
        before the crash, preserve it so the next run resumes committing at ¥0 without
        re-calling or re-billing the consolidation model.
        """
        with self.mutex:
            state = self._load_state()
            in_flight = state.get('in_flight')
            if not isinstance(in_flight, dict):
                return False
            req_id = str(in_flight.get('request_id') or '').strip()
            phase = str(in_flight.get('phase') or '').strip()
            has_pending = isinstance(state.get('pending_commit'), dict)
            # Only reconcile unsettled reservations when the model call hadn't already settled.
            if not has_pending or phase == 'dispatched':
                self._reconcile_role_reservation(req_id)
            stamp = self._now()
            today = stamp[:10]
            if phase in ('dispatched', 'applying', 'apply_failed') and not in_flight.get('counted_run'):
                if state.get('day') == today:
                    state['runs_today'] = int(state.get('runs_today') or 0) + 1
                else:
                    state['day'] = today
                    state['runs_today'] = 1
            failures = int(state.get('consecutive_failures') or 0) + 1
            state['in_flight'] = None
            state['last_run_at'] = stamp
            state['last_status'] = 'pending_commit' if has_pending else 'interrupted'
            state['last_reason'] = (
                'interrupted_during_apply_resumable' if has_pending
                else f'recovered_after_restart:{phase or "unknown"}'
            )
            state['consecutive_failures'] = failures
            if not has_pending:
                backoff_min = min(120, 15 * (2 ** min(failures - 1, 3)))
                now_dt = _parse_dt(stamp)
                if now_dt is not None:
                    state['cooldown_until'] = (now_dt + timedelta(minutes=backoff_min)).isoformat(timespec='seconds')
            state['totals']['runs'] += 1
            state['totals']['failed'] += 1
            rec = self._build_run_record(
                run_id=str(in_flight.get('run_id') or uuid.uuid4().hex[:12]),
                started_at=str(in_flight.get('started_at') or stamp),
                finished_at=stamp,
                trigger=str(in_flight.get('trigger') or 'scheduled'),
                status=state['last_status'],
                reason=state['last_reason'],
                batch_key=str(in_flight.get('batch_key') or ''),
                inputs=in_flight.get('inputs') or {},
            )
            self._save_state(state)
            self._append_run(rec)
            return True

    # ------------------------------------------------------------------ scheduler lifecycle
    def start(self):
        from veil.brain.background_tick import PeriodicBackgroundTick
        with self.mutex:
            if self._scheduler is None:
                self._scheduler = PeriodicBackgroundTick(
                    f'{self.cfg.id}-cognitive-consolidation', TICK_SECONDS, self.tick,
                )
            self._scheduler.start()

    def stop(self):
        with self.mutex:
            sched = self._scheduler
        if sched is not None:
            sched.stop()

    def tick(self, stopped=lambda: False):
        """Scheduled background entry; never raises and never blocks chat."""
        if stopped():
            return None
        try:
            return self.run_once(trigger='scheduled', force=False, stopped=stopped)
        except Exception:
            return None

    # ------------------------------------------------------------------ budget helpers
    def _budget_snapshot(self, values=None):
        vals = values if values is not None else self.settings()
        cap = Decimal(str(vals['daily_budget_cny']))
        used = Decimal('0')
        pending = Decimal('0')
        stamp = self._now()
        if self.budget is not None:
            try:
                stamp = self.budget.clock()
                used, pending = self.budget.category_totals(
                    self.cfg.id, stamp=stamp, category=COST_CATEGORY,
                )
            except Exception:
                pass
        remaining = max(Decimal('0'), cap - used - pending)
        return {
            'day': stamp[:10],
            'daily_cap_cny': format_cny(cap),
            'spent_cny': format_cny(used),
            'pending_cny': format_cny(pending),
            'remaining_cny': format_cny(remaining),
        }

    def _budget_limits_snapshot(self, values, *, day=''):
        cap = Decimal(str(values['daily_budget_cny']))
        shared_daily = shared_monthly = None
        if self.budget is not None:
            try:
                if callable(getattr(self.budget, 'daily_limit', None)):
                    shared_daily = str(self.budget.daily_limit())
                if callable(getattr(self.budget, 'monthly_limit', None)):
                    shared_monthly = str(self.budget.monthly_limit())
            except Exception:
                pass
        return {
            'day': day or self._now()[:10],
            'cap': str(cap),
            'shared_daily': shared_daily,
            'shared_monthly': shared_monthly,
        }

    def _budget_recovered(self, state, values, today):
        snap = state.get('budget_exhausted_snapshot')
        if not isinstance(snap, dict):
            return False
        if snap.get('day') and snap['day'] != today:
            return True
        try:
            if Decimal(str(values['daily_budget_cny'])) > Decimal(str(snap.get('cap') or '0')):
                return True
        except Exception:
            pass
        if self.budget is not None:
            try:
                if snap.get('shared_daily') is not None and callable(getattr(self.budget, 'daily_limit', None)):
                    if self.budget.daily_limit() > Decimal(str(snap['shared_daily'])):
                        return True
                if snap.get('shared_monthly') is not None and callable(getattr(self.budget, 'monthly_limit', None)):
                    if self.budget.monthly_limit() > Decimal(str(snap['shared_monthly'])):
                        return True
            except Exception:
                pass
        return False

    # ------------------------------------------------------------------ step 1: incremental batch selection
    def _read_db_memories(self, memory_id=None):
        return read_dream_memories(self._db_path(), memory_id)

    def _read_autonomy_experiences(self):
        """Read autonomy history, admitting valid runs while excluding withdrawn or explicitly rejected rows."""
        stats = {'audited_clean': 0, 'excluded_unclean': 0, 'excluded_unaudited': 0}
        try:
            rows = self.store.read_incremental(f'{self.cfg.id}/autonomy.jsonl')
        except Exception:
            return [], stats
        out = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            started = str(row.get('started_at') or '').strip()
            if not started:
                continue
            if row.get('deleted') or row.get('withdrawn') or row.get('retracted'):
                stats['excluded_unclean'] += 1
                continue
            audit = row.get('output_audit')
            if isinstance(audit, dict):
                issues = audit.get('issues')
                if audit.get('clean') is False or (isinstance(issues, list) and bool(issues)):
                    stats['excluded_unclean'] += 1
                    continue
            decision = str(row.get('decision') or '').strip()
            result = str(row.get('result') or '').strip()
            focus = str(row.get('current_focus') or '').strip()
            next_step = str(row.get('next_step') or '').strip()
            ok_tools = [
                {'tool': str(t.get('tool') or ''), 'path': str(t.get('path') or '')[:80], 'state': str(t.get('state') or ''),
                 **autonomy_tool_refs(t)}
                for t in (row.get('tools') or [])[:6] if isinstance(t, dict) and t.get('state') == '成功'
            ]
            lab_changed = [str(p)[:100] for p in (row.get('lab_files_changed') or [])[:6]]
            if not (ok_tools or lab_changed or decision or focus):
                stats['excluded_unaudited'] += 1
                continue
            stats['audited_clean'] += 1
            aid = 'autonomy:' + started
            fp = _sha([started, result, decision[:120], len(ok_tools), lab_changed])[:16]
            out.append({
                'id': aid,
                'started_at': started,
                'audit_status': 'audited_clean' if isinstance(audit, dict) and audit.get('clean') is True else 'verified_run',
                'result': result,
                'decision': _clip(decision, 240),
                'focus': _clip(focus, 140),
                'next_step': _clip(next_step, 140),
                'ok_tools': ok_tools,
                'lab_files_changed': lab_changed,
                'fingerprint': fp,
            })
        return out, stats

    def _existing_cognition_snapshot(self):
        snap = {
            'facts': '',
            'growth': '',
            'section_capacity': {},
            'lan_text': {},
            'relationship_items': [],
            'ongoing_items': [],
        }
        if self.profile is None:
            return snap
        try:
            status = self.profile.status(with_text=True)
        except Exception:
            return snap
        if not isinstance(status, dict) or not status.get('available'):
            return snap
        sections = status.get('sections') or {}
        snap['facts'] = str((sections.get('facts') or {}).get('text') or '')
        snap['growth'] = str((sections.get('growth') or {}).get('text') or '')
        rel = (status.get('relationship') or {})
        for section in ('facts', 'growth'):
            item = sections.get(section) if isinstance(sections.get(section), dict) else {}
            snap['lan_text'][section] = list(item.get('lan_text') or [])
            snap['section_capacity'][section] = {
                'remaining_bytes': int(item.get('remaining_bytes') or 0),
                'degraded': bool(item.get('degraded')),
            }
        snap['section_capacity']['relationship'] = {
            'remaining_bytes': int(rel.get('remaining_bytes') or 0),
            'degraded': bool(rel.get('degraded')),
        }
        snap['relationship_items'] = relationship_entries(rel.get('items') or [])
        ongoing = (status.get('ongoing') or {}).get('items') or []
        snap['ongoing_items'] = ongoing_entries(ongoing)
        return snap

    def _source_chats(self, memories):
        ids = {m['id']: m.get('source_chat_id') for m in memories if m.get('source_chat_id')}
        if not ids or self.profile is None:
            return {}
        saved = self.profile._chat_user_index(_EvidenceBudget(self.profile.evidence_budget_ms)) or {}
        return {mid: {'ref': f'chat:{cid}', 'text': _clip(saved[cid]['text'], 400), 'time': saved[cid]['time']}
                for mid, cid in ids.items() if cid in saved and not _contains_secret(saved[cid]['text'])}

    def select_batch(self, state, values):
        """Incrementally select high-value new experiences + relevant historical anchors."""
        memories = self._read_db_memories()
        processed_mem = state.get('processed_memories') or {}
        processed_auto = state.get('processed_autonomy') or {}

        now_dt = _parse_dt(self._now())

        def value_score(mem):
            score = float(mem['importance']) * 2.0
            if mem['event_id']:
                score += 4.0 + min(6.0, float(mem['stage_count']) * 1.5)
            if mem['meaning'] or mem['why_remembered']:
                score += 2.0
            if mem['chat_refs']:
                score += 2.0
            score += min(5.0, float(mem['deliveries']))
            created_dt = _parse_dt(mem['created'])
            if now_dt and created_dt:
                age_days = max(0.0, (now_dt - created_dt).total_seconds() / 86400.0)
                score += max(0.0, 3.0 - age_days * 0.2)
            return score

        new_mems = []
        old_mems = []
        for mem in memories:
            if _contains_secret(mem['title'], mem['body'], mem['event_story']):
                continue
            if processed_mem.get(mem['id']) == mem['fingerprint']:
                old_mems.append(mem)
            else:
                new_mems.append(mem)

        # Balanced selection: ensure newest unprocessed experiences are always seen promptly
        # (even on a mature 240+ memory database full of high-importance history), while also
        # picking highest cognitive-value unprocessed experiences.
        limit_new = int(values['max_new_memories'])
        recent_quota = max(1, limit_new // 2)
        by_recency = sorted(new_mems, key=lambda m: (m['created'], m['id']), reverse=True)
        chosen_new = list(by_recency[:recent_quota])
        chosen_ids = {m['id'] for m in chosen_new}
        by_value = sorted(new_mems, key=lambda m: (-value_score(m), m['created'], m['id']))
        for mem in by_value:
            if len(chosen_new) >= limit_new:
                break
            if mem['id'] not in chosen_ids:
                chosen_new.append(mem)
                chosen_ids.add(mem['id'])

        auto_rows, auto_audit_stats = self._read_autonomy_experiences()
        new_auto = [
            row for row in auto_rows
            if processed_auto.get(row['started_at']) != row['fingerprint']
            and not _contains_secret(row['decision'], row['focus'], row['next_step'])
        ]
        # Process oldest unprocessed audited autonomy rows first so earlier records never starve.
        limit_auto = int(values['max_autonomy_items'])
        chosen_auto = new_auto[:limit_auto] if limit_auto > 0 else []

        old_mems.extend(m for m in new_mems if m['id'] not in chosen_ids)
        anchor_limit = int(values['max_anchor_memories'])
        sources = self._source_chats(chosen_new) if anchor_limit else {}
        chosen_anchors = dream_anchors(
            self._db_path(), chosen_new, old_mems, chosen_auto, sources, anchor_limit,
            int((state.get('totals') or {}).get('completed') or 0),
        ) if anchor_limit else []

        existing = self._existing_cognition_snapshot()
        return self._build_sent_batch({
            'new_memories': chosen_new,
            'anchor_memories': chosen_anchors,
            'autonomy_items': chosen_auto,
            'existing_cognition': existing,
            'source_chats': sources,
            'new_count': len(chosen_new) + len(chosen_auto),
            'autonomy_audit_stats': auto_audit_stats,
            'active_memory_ids': [m['id'] for m in memories],
            'active_autonomy_ids': [a['started_at'] for a in auto_rows],
        }, len(chosen_new), len(chosen_anchors), len(chosen_auto))

    # ------------------------------------------------------------------ step 2: model analysis
    def _build_payload(self, batch, *, excerpt_chars=260, anchor_limit=None, new_limit=None,
                       auto_limit=None):
        def pack_mem(m):
            item = {
                'ref': 'memory:' + m['id'],
                'memory_id': m['id'],
                'created': m['created'][:19],
                'importance': m['importance'],
                'pinned': m['pinned'],
                'deliveries': m['deliveries'],
                'distinct_days': m['distinct_days'],
                'title': _clip(m['title'], 100),
                'excerpt': preview(m['event_story'] or m['body'], excerpt_chars),
                'truncated': len(m['event_story'] or m['body']) > excerpt_chars,
            }
            if m['why_remembered']:
                item['why_remembered'] = _clip(m['why_remembered'], 120)
            if m['meaning']:
                item['meaning'] = _clip(m['meaning'], 120)
            if m['event_id']:
                item['event_ref'] = 'event:' + m['event_id']
                if m.get('event_first_at'):
                    item['event_first_at'] = m['event_first_at']
                item['stage_count'] = m['stage_count']
                item['status'] = m.get('event_status')
                item['locked'] = bool(m.get('locked'))
                if m.get('ending_evidence'):
                    item['ending_evidence'] = m['ending_evidence']
            if m['chat_refs']:
                item['user_chat_refs'] = m['chat_refs']
            return item

        existing = batch['existing_cognition']
        source_chats = batch.get('source_chats') or {}
        new_slice = batch['new_memories'][:new_limit] if new_limit is not None else batch['new_memories']
        anchor_slice = batch['anchor_memories'][:anchor_limit] if anchor_limit is not None else batch['anchor_memories']
        auto_slice = batch['autonomy_items'][:auto_limit] if auto_limit is not None else batch['autonomy_items']
        return {
            'as_of': self._now(),
            **({'previous_night': batch['previous_night']} if batch.get('previous_night') else {}),
            'existing_cognition': {
                # Rewrites need the complete section that the model saw.
                'facts': existing['facts'],
                'growth': existing['growth'],
                'section_capacity': existing.get('section_capacity') or {},
                'lan_text': existing.get('lan_text') or {},
                'relationship': existing['relationship_items'],
                'ongoing': existing['ongoing_items'],
            },
            'new_experiences': [
                {**pack_mem(m), **({'source_chat': source_chats[m['id']]} if m['id'] in source_chats else {})}
                for m in new_slice
            ],
            'related_past_anchors': [pack_mem(m) for m in anchor_slice],
            'autonomous_experiences': [
                {
                    'ref': a['id'],
                    'started_at': a['started_at'][:19],
                    'result': a['result'],
                    'decision': _clip(a['decision'], 180),
                    'focus': _clip(a['focus'], 120),
                    'ok_tools': a['ok_tools'][:4],
                    'lab_files_changed': a['lab_files_changed'][:4],
                }
                for a in auto_slice
            ],
        }

    @staticmethod
    def _build_sent_batch(batch, cur_new, cur_anc, cur_auto):
        """Rebuild exact batch metadata matching the trimmed subset actually sent to the model."""
        sent_new = list(batch['new_memories'][:cur_new])
        sent_anc = list(batch['anchor_memories'][:cur_anc])
        sent_auto = list(batch['autonomy_items'][:cur_auto])
        existing = batch['existing_cognition']
        batch_refs = set()
        mem_by_id = {}
        for mem in (*sent_new, *sent_anc):
            mem_by_id[mem['id']] = mem
            batch_refs.add('memory:' + mem['id'])
            if mem['event_id']:
                batch_refs.add('event:' + mem['event_id'])
            for cref in mem['chat_refs']:
                batch_refs.add(cref)
        source_chats = batch.get('source_chats') or {}
        batch_refs.update(source_chats[m['id']]['ref'] for m in sent_new if m['id'] in source_chats)
        for auto in sent_auto:
            batch_refs.add(auto['id'])
        for ongoing in existing.get('ongoing_items') or ():
            oid = str(ongoing.get('id') or '').strip()
            if oid:
                batch_refs.add('ongoing:' + oid)
        batch_key = _sha([
            [(m['id'], m['fingerprint']) for m in sent_new],
            [(m['id'], m['fingerprint'], m.get('ending_evidence')) for m in sent_anc],
            [(a['started_at'], a['fingerprint']) for a in sent_auto],
            _sha([existing['facts'], existing['growth'], [r['text'] for r in existing['relationship_items']]])[:12],
        ])[:24]
        return {
            **batch,
            'batch_key': batch_key,
            'new_memories': sent_new,
            'anchor_memories': sent_anc,
            'autonomy_items': sent_auto,
            'batch_refs': batch_refs,
            'mem_by_id': mem_by_id,
            'new_count': len(sent_new) + len(sent_auto),
            'trimmed_new_count': len(batch['new_memories']) - len(sent_new),
            'trimmed_auto_count': len(batch['autonomy_items']) - len(sent_auto),
        }

    def _fit_messages(self, system, batch, max_tokens, *, calibration):
        """Fit the model window in tokens; keep UTF-8 bytes only as a usage measurement."""

        new_n = len(batch['new_memories'])
        anc_n = len(batch['anchor_memories'])
        auto_n = len(batch['autonomy_items'])
        for excerpt_chars in (float('inf'), 800, 260, 180, 120):
            cur_new, cur_anc, cur_auto = new_n, anc_n, auto_n
            for _ in range(16):
                payload = self._build_payload(
                    batch, excerpt_chars=excerpt_chars,
                    new_limit=cur_new, anchor_limit=cur_anc, auto_limit=cur_auto,
                )
                if _contains_secret(payload, system):
                    return None, 0, 0, 'sensitive_payload', None
                body = json.dumps(payload, ensure_ascii=False, allow_nan=False)
                messages = [
                    {'role': 'system', 'content': system},
                    {'role': 'user', 'content': body},
                ]
                input_tokens = estimate_request_tokens(messages, calibration=calibration)
                if input_tokens <= max_tokens:
                    sent_batch = batch
                    if 'mem_by_id' not in batch or (cur_new, cur_anc, cur_auto) != (new_n, anc_n, auto_n):
                        sent_batch = self._build_sent_batch(batch, cur_new, cur_anc, cur_auto)
                    for mem in sent_batch['mem_by_id'].values():
                        mem['whole'] = len(mem['event_story'] or mem['body']) <= excerpt_chars
                    return messages, input_tokens, request_byte_size(messages), '', sent_batch
                if excerpt_chars > 260:
                    break
                if cur_anc > 2:
                    cur_anc = max(2, cur_anc - 2)
                elif cur_auto > 1:
                    cur_auto = max(1, cur_auto - 2)
                elif cur_new > 1:
                    cur_new = max(1, cur_new - 2)
                elif cur_anc > 0:
                    if excerpt_chars > 120:
                        break
                    cur_anc -= 1
                elif cur_auto > 0 and cur_new > 0:
                    cur_auto = 0
                else:
                    break
        return None, 0, 0, 'payload_too_large', None

    @staticmethod
    def _normalize_cache_usage(cached_tok):
        if cached_tok is None:
            return None, 'unreported'
        if hasattr(cached_tok, 'tokens'):
            toks = cached_tok.tokens
            status = str(getattr(cached_tok, 'status', '') or ('reported' if toks is not None else 'unreported'))
            return (toks if type(toks) is int and toks >= 0 else None), status
        if type(cached_tok) is int and cached_tok >= 0:
            return cached_tok, 'reported'
        return None, 'unreported'

    def _call_model(self, batch, cap, timeout, stopped):
        from veil.core.agent_types import RequestNotSent
        from veil.core.budget import UsageUnavailable

        if self.model is None:
            return {'ok': False, 'status': 'failed', 'reason': 'model_unavailable', 'dispatched': False, 'sent_batch': batch}

        system = identity_text(prompts.text(PROMPT_ID), self.cfg)
        try:
            request_cfg = request_config(self.cfg, 'background', MAX_OUTPUT_TOKENS)
        except SettingsError:
            return {'ok': False, 'status': 'failed', 'reason': 'model_unavailable', 'dispatched': False, 'sent_batch': batch}
        provider = request_cfg.provider
        out_tokens = request_cfg.max_output_tokens
        max_input = provider['max_input_tokens']
        _, context_window = native_token_limits(provider)
        if context_window:
            max_input = min(max_input, context_window - 1)
        in_rate = Decimal(str(provider.get('input_cny_per_million', 0) or 0))
        out_rate = Decimal(str(provider.get('output_cny_per_million', 0) or 0))
        if cap > 0 and in_rate > 0:
            out_reserve = Decimal(out_tokens) * out_rate / Decimal(1_000_000)
            avail_in = cap - out_reserve
            if avail_in > 0:
                max_input = min(max_input, int(avail_in * Decimal(1_000_000) / in_rate))
        messages, input_tokens, input_bytes, fit_err, sent_batch = self._fit_messages(
            system, batch, max_input, calibration=conservative_token_ratio(self.budget.input_token_ratio(request_cfg)))
        if fit_err or sent_batch is None:
            return {'ok': False, 'status': 'failed', 'reason': fit_err or 'payload_too_large', 'dispatched': False, 'sent_batch': batch}
        if stopped():
            return {'ok': False, 'status': 'skipped', 'reason': 'stopped', 'dispatched': False, 'sent_batch': sent_batch}
        try:
            request_cfg = self.budget.fit_background(request_cfg, messages, COST_CATEGORY, cap,
                                                     input_tokens=input_tokens)
            reservation = self.budget.reserve(
                request_cfg, estimated_input_tokens=input_tokens, category=COST_CATEGORY,
                accounting=COST_ACCOUNTING, category_daily=cap,
            )
        except BudgetExceeded:
            return {'ok': False, 'status': 'budget_exhausted', 'reason': 'budget_exhausted', 'dispatched': False, 'sent_batch': sent_batch}
        except UserError:
            return {'ok': False, 'status': 'failed', 'reason': 'ledger_unavailable', 'dispatched': False, 'sent_batch': sent_batch}

        request_id, reserved_amount = reservation
        prepared = False
        try:
            if stopped():
                return {'ok': False, 'status': 'skipped', 'reason': 'stopped', 'dispatched': False, 'sent_batch': sent_batch}
            with self.mutex:
                fresh = self._load_state()
                if isinstance(fresh.get('in_flight'), dict):
                    fresh['in_flight']['request_id'] = request_id
                    fresh['in_flight']['phase'] = 'dispatched'
                    fresh['in_flight']['batch_key'] = sent_batch['batch_key']
                    fresh['in_flight']['inputs'] = {
                        'new_memory_ids': [m['id'] for m in sent_batch['new_memories']],
                        'anchor_memory_ids': [m['id'] for m in sent_batch['anchor_memories']],
                        'autonomy_ids': [a['id'] for a in sent_batch['autonomy_items']],
                    }
                    self._save_state(fresh)
            prepared = True
        finally:
            if not prepared:
                self.budget.release_not_sent(request_id)

        def retain_upper(reason):
            return {
                'ok': False, 'status': 'failed', 'reason': reason,
                'dispatched': True, 'sent_batch': sent_batch,
                'cost_cny': float(reserved_amount),
            }

        def format_upstream_error(prefix, exc):
            err_type = type(exc).__name__
            try:
                from veil.brain.content_safety import redact_text
                detail = redact_text(str(exc or '')).strip()
            except Exception:
                detail = ''
            if detail and detail != err_type:
                return f'{prefix}: {err_type}: {detail}'[:240]
            return f'{prefix}: {err_type}'

        start = time.monotonic()
        try:
            response, settled_ok = self.budget.dispatch_reserved_model(
                request_id, request_cfg, self.model, messages, role='background',
                accounting=COST_ACCOUNTING, category=COST_CATEGORY, input_bytes=input_bytes,
                accept_unknown_usage=False, json_output=True, thinking='disabled', detail=True,
                request_timeout=timeout,
            )
            output, prompt_tok, completion_tok, cached_tok, stop_reason = response
        except RequestNotSent:
            return {
                'ok': False, 'status': 'failed', 'reason': 'request_not_sent',
                'dispatched': False, 'sent_batch': sent_batch, 'cost_cny': 0.0,
            }
        except UsageUnavailable:
            return retain_upper('invalid_usage')
        except (TimeoutError, APITimeoutError) as exc:
            return retain_upper(format_upstream_error('timeout', exc))
        except Exception as exc:
            return retain_upper(format_upstream_error('provider_error', exc))

        late = time.monotonic() - start > timeout
        cached_val, cache_status = self._normalize_cache_usage(cached_tok)
        receipt = {'dispatched': True, 'sent_batch': sent_batch, 'prompt_tokens': prompt_tok,
                   'completion_tokens': completion_tok, 'cached_tokens': cached_val, 'cache_status': cache_status}
        failure = {'ok': False, 'status': 'failed'}
        if settled_ok is False:
            return {**receipt, **failure, 'reason': 'settlement_conflict', 'cost_cny': float(reserved_amount)}
        receipt['cost_cny'] = float(self.budget.usage_amount(
            request_cfg.provider, prompt_tok, completion_tok, cached_val or 0))
        if late or stopped():
            return {**receipt, **failure, 'reason': 'timeout' if late else 'stopped'}
        if stop_reason != 'stop':
            return {**receipt, **failure, 'reason': 'invalid_response', 'stop_reason': str(stop_reason)}
        try:
            parsed = parse_consolidation_output(output)
        except (ValueError, RecursionError):
            return {**receipt, **failure, 'reason': 'invalid_response'}
        return {**receipt, 'ok': True, 'parsed': parsed}

    # ------------------------------------------------------------------ step 3: governance & collaboration
    # ------------------------------------------------------------------ P7-S3 L1-L4 evidence & promotion
    def run_once(self, *, trigger='manual', force=False, stopped=lambda: False):
        """Execute at most one bounded, idempotent consolidation pass (resuming pending commits first)."""
        if not self._run_lock.acquire(blocking=False):
            return {'ok': False, 'status': 'skipped', 'reason': 'already_running'}
        try:
            values = self.settings()
            has_pending_commit = False
            with self.mutex:
                state = self._load_state()
                if isinstance(state.get('in_flight'), dict):
                    self.recover_interrupted()
                    state = self._load_state()
                if isinstance(state.get('pending_commit'), dict):
                    if not values['enabled'] and trigger != 'manual':
                        return {'ok': False, 'status': 'skipped', 'reason': 'disabled'}
                    if not force and state.get('cooldown_until'):
                        cd_dt = _parse_dt(state['cooldown_until'])
                        now_dt = _parse_dt(self._now())
                        if cd_dt is not None and now_dt is not None and now_dt < cd_dt:
                            return {'ok': False, 'status': 'skipped', 'reason': 'failure_backoff'}
                    has_pending_commit = True
                else:
                    due, reason = self._due_check(state, values, trigger=trigger, force=force)
                    if not due:
                        return {'ok': False, 'status': 'skipped', 'reason': reason}

            if has_pending_commit:
                return self._commit_pending(values, resumed=True, stopped=stopped)

            batch = self.select_batch(state, values)
            min_items = 1 if force else int(values['min_new_items'])
            if batch['new_count'] < min_items:
                return {
                    'ok': True, 'status': 'skipped', 'reason': 'no_new_material',
                    'new_count': batch['new_count'], 'min_required': min_items,
                }
            if batch['batch_key'] in (state.get('processed_batches') or {}) and not force:
                return {
                    'ok': True, 'status': 'skipped', 'reason': 'duplicate_batch',
                    'batch_key': batch['batch_key'],
                }

            if trigger == 'scheduled' and not force:
                note = self._previous_night_note(state, batch)
                if note:
                    batch = {**batch, 'previous_night': note}

            run_id = 'cons-' + uuid.uuid4().hex[:10]
            started_at = self._now()
            start_mono = time.monotonic()
            initial_inputs = inputs_summary_for(batch)

            with self.mutex:
                fresh = self._load_state()
                fresh['in_flight'] = {
                    'run_id': run_id,
                    'batch_key': batch['batch_key'],
                    'started_at': started_at,
                    'trigger': trigger,
                    'phase': 'starting',
                    'counted_run': False,
                    'inputs': initial_inputs,
                }
                self._save_state(fresh)

            cap = Decimal(str(values['daily_budget_cny']))
            model_res = self._call_model(
                batch, cap, int(values['timeout_seconds']), stopped,
            )
            sent_batch = model_res.get('sent_batch') or batch
            inputs_summary = inputs_summary_for(sent_batch)
            finished_at = self._now()
            duration_ms = int((time.monotonic() - start_mono) * 1000)
            today = finished_at[:10]

            if not model_res.get('ok'):
                fail_status = model_res.get('status') or 'failed'
                fail_reason = model_res.get('reason') or 'unknown'
                with self.mutex:
                    # Reload latest state so concurrent Lan decisions during HTTP call are preserved.
                    state = self._load_state()
                    state['in_flight'] = None
                    state['last_run_at'] = finished_at
                    state['last_run_id'] = run_id
                    state['last_status'] = fail_status
                    state['last_reason'] = fail_reason
                    state['totals']['runs'] += 1
                    if model_res.get('dispatched'):
                        if state.get('day') == today:
                            state['runs_today'] = int(state.get('runs_today') or 0) + 1
                        else:
                            state['day'] = today
                            state['runs_today'] = 1
                    if fail_status == 'budget_exhausted':
                        state['totals']['budget_exhausted'] += 1
                        streak = int(state.get('budget_backoff_streak') or 0) + 1
                        state['budget_backoff_streak'] = streak
                        backoff_min = min(120, 15 * (2 ** min(streak - 1, 3)))
                        now_dt = _parse_dt(finished_at)
                        if now_dt is not None:
                            state['cooldown_until'] = (
                                now_dt + timedelta(minutes=backoff_min)
                            ).isoformat(timespec='seconds')
                        state['budget_exhausted_snapshot'] = self._budget_limits_snapshot(values, day=today)
                    elif fail_status == 'skipped':
                        state['totals']['skipped'] += 1
                    else:
                        state['totals']['failed'] += 1
                        failures = int(state.get('consecutive_failures') or 0) + 1
                        state['consecutive_failures'] = failures
                        backoff_min = min(120, 15 * (2 ** min(failures - 1, 3)))
                        now_dt = _parse_dt(finished_at)
                        if now_dt is not None:
                            state['cooldown_until'] = (
                                now_dt + timedelta(minutes=backoff_min)
                            ).isoformat(timespec='seconds')
                    run_record = self._build_run_record(
                        run_id=run_id, started_at=started_at, finished_at=finished_at,
                        trigger=trigger, status=fail_status, reason=fail_reason,
                        batch_key=sent_batch['batch_key'], inputs=inputs_summary,
                        cost_cny=round(float(model_res.get('cost_cny') or 0.0), 6),
                        prompt_tokens=model_res.get('prompt_tokens'),
                        completion_tokens=model_res.get('completion_tokens'),
                        cached_tokens=model_res.get('cached_tokens'),
                        cache_status=model_res.get('cache_status'),
                        duration_ms=duration_ms,
                    )
                    self._save_state(state)
                    self._append_run(run_record)
                return {'ok': False, **run_record}

            # Durable checkpoint BEFORE applying: persists completed model output so any
            # mid-apply crash or exception resumes applying without re-paying the model!
            with self.mutex:
                state = self._load_state()
                if state.get('day') == today:
                    state['runs_today'] = int(state.get('runs_today') or 0) + 1
                else:
                    state['day'] = today
                    state['runs_today'] = 1
                state['pending_commit'] = {
                    'run_id': run_id,
                    'started_at': started_at,
                    'trigger': trigger,
                    'batch_key': sent_batch['batch_key'],
                    'parsed': model_res['parsed'],
                    'sent_batch': self._serialize_sent_batch(sent_batch),
                    'cost_cny': round(float(model_res.get('cost_cny') or 0.0), 6),
                    'prompt_tokens': model_res.get('prompt_tokens'),
                    'completion_tokens': model_res.get('completion_tokens'),
                    'cached_tokens': model_res.get('cached_tokens'),
                    'cache_status': model_res.get('cache_status'),
                    'counted_run': True,
                    'attempts': 0,
                }
                if isinstance(state.get('in_flight'), dict):
                    state['in_flight']['phase'] = 'applying'
                    state['in_flight']['counted_run'] = True
                    state['in_flight']['batch_key'] = sent_batch['batch_key']
                    state['in_flight']['inputs'] = inputs_summary
                self._save_state(state)

            return self._commit_pending(values, resumed=False, stopped=stopped)
        finally:
            self._run_lock.release()

    # ------------------------------------------------------------------ legacy read-only history
    def status(self, *, runs_limit=12, experience_page=1, experience_limit=100):
        with self.mutex:
            persisted, revision = settings_snapshot(self.store, self.cfg.id)
            values = settings_from(persisted)
            state = self._load_state()
        budget_info = self._budget_snapshot(values)
        cap = Decimal(budget_info['daily_cap_cny'])
        remaining = Decimal(budget_info['remaining_cny'])
        today = budget_info['day']
        runs_today = int(state.get('runs_today') or 0) if state.get('day') == today else 0
        running = self._run_lock.locked()
        if not values['enabled']:
            eff_code = 'disabled'
            eff_text = '已关闭（默认关闭）'
        elif cap <= 0:
            eff_code = 'paused_budget_zero'
            eff_text = '已开启但日额度为 ¥0（暂停运行）'
        elif remaining <= 0:
            eff_code = 'budget_exhausted'
            eff_text = '今日额度已用完（次日自动恢复）'
        elif runs_today >= int(values['max_runs_per_day']):
            eff_code = 'daily_limit_reached'
            eff_text = f"今日已达次数上限（{runs_today}/{values['max_runs_per_day']}）"
        elif running:
            eff_code = 'running'
            eff_text = '后台巩固运行中'
        else:
            eff_code = 'active'
            nights = max(1, -(-int(values['interval_hours']) // 24))
            eff_text = '已启用 · 每晚检查增量' if nights == 1 else f'已启用 · 每 {nights} 晚检查增量'

        exps = [dict(r) for r in reversed(state.get('experience_candidates') or []) if isinstance(r, dict)]
        page = max(1, int(experience_page or 1))
        limit = max(1, min(500, int(experience_limit or 100)))
        start = (page - 1) * limit
        pages = max(1, (len(exps) + limit - 1) // limit)
        shown_runs = self.recent_runs(limit=max(1, min(16, int(runs_limit or 12))))
        return {
            'available': True,
            'policy_version': POLICY_VERSION,
            'persistence_path': self.settings_path(),
            'settings': values,
            'settings_revision': revision,
            'defaults': dict(DEFAULTS),
            'effective': {
                'code': eff_code,
                'status_text': eff_text,
                'running': running,
                'runs_today': runs_today,
                'max_runs_per_day': int(values['max_runs_per_day']),
                'processed_memories': len(state.get('processed_memories') or {}),
                'processed_autonomy': len(state.get('processed_autonomy') or {}),
                'last_run_at': state.get('last_run_at') or '',
                'last_success_at': state.get('last_success_at') or '',
                'last_status': state.get('last_status') or 'never',
                'last_reason': state.get('last_reason') or '',
                'consecutive_failures': int(state.get('consecutive_failures') or 0),
                'cooldown_until': state.get('cooldown_until') or '',
                'has_pending_commit': isinstance(state.get('pending_commit'), dict),
            },
            'budget': budget_info,
            'totals': dict(state.get('totals') or {}),
            'experience_candidates': exps[start:start + limit],
            'experience_paging': {
                'page': page, 'limit': limit,
                'total': len(exps), 'pages': pages,
            },
            'recent_runs': shown_runs,
            'guards': {
                'default_disabled': True,
                'reuses_s3_governance': True,
                'filters_unclean_and_unaudited_autonomy': True,
                'respects_lan_locks_and_vetoes': True,
                'durable_pending_commit_resume': True,
            },
        }
