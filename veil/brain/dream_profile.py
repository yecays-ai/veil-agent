"""Dream's view of the profile and its one atomic relationship edit.

The payload keeps the entries Peter would see in profile_manifest: ids, exact text, author,
lock and the original sources. A revision may carry ids to retire, so a merge is one save.
"""


from datetime import timedelta
from decimal import Decimal
import time

from veil.brain.consolidation_state import (
    DREAM_WINDOW, MAX_COMMIT_ATTEMPTS, _parse_dt, _sha, inputs_summary_for,
)
from veil.brain.content_safety import contains_secret as _contains_secret
from veil.brain.learned_evidence import SOURCE_REF, _EvidenceBudget, _norm_text


def parse_updates(raw_updates, max_updates, valid_sections):
    updates = []
    for row in raw_updates[:max_updates]:
        if not isinstance(row, dict):
            continue
        kind = str(row.get('kind') or 'new').strip()
        section = str(row.get('section') or '').strip()
        body = str(row.get('text') or '').strip()
        reason = str(row.get('reason') or '').strip()
        refs = row.get('evidence_refs')
        if (kind not in ('new', 'revision', 'rewrite') or section not in valid_sections
                or (section in ('facts', 'growth') and kind != 'rewrite')
                or (section == 'relationship' and kind not in ('new', 'revision')) or not body or not reason):
            continue
        if not isinstance(refs, list) or not all(isinstance(ref, str) and ref.strip() for ref in refs):
            continue
        claim_status = str(row.get('claim_status') or 'uncertain').strip()
        if claim_status not in ('evidence_backed', 'uncertain'):
            claim_status = 'uncertain'
        replace_id = str(row.get('replace_id') or '').strip()
        raw_retire = row.get('retire_ids') or []
        retire_ids = ([str(ref).strip() for ref in raw_retire[:8] if isinstance(ref, str) and ref.strip()]
                      if isinstance(raw_retire, list) else [])
        updates.append({
            'kind': kind,
            'section': section,
            'text': body if kind == 'rewrite' else body[:600],
            'replace_id': replace_id if kind == 'revision' else '',
            'retire_ids': retire_ids if kind == 'revision' else [],
            'reason': reason[:400],
            'evidence_refs': [ref.strip() for ref in refs[:12]],
            'claim_status': claim_status,
        })
    return updates


def apply_relationship(profile, update, sources=(), status=None):
    """Apply a new note or a revision with its retirements in one save."""
    op = {'op': 'add', 'text': update['text']}
    retire_ids = []
    if update['kind'] == 'revision':
        replace_id = update['replace_id']
        retire_ids = [ref for ref in (update.get('retire_ids') or []) if ref and ref != replace_id]
        op.update(op='replace', id=replace_id, inherit_from=retire_ids)
    if sources:
        op['sources'] = list(sources)
    if status in ('confirmed', 'uncertain') and (sources or op['op'] == 'add'):
        op['status'] = status
    ops = [op, *({'op': 'retire', 'id': ref} for ref in dict.fromkeys(retire_ids))]
    return profile.profile_edit({'section': 'relationship', 'ops': ops}, dream=True)


def is_novel_text(candidate_text, existing_texts):
    norm = _norm_text(candidate_text)
    if not norm:
        return False
    for old in existing_texts:
        if not old:
            continue
        if _norm_text(old) == norm:
            return False
    return True

def expand_sources(refs, mem_by_id, *, section):
    """Keep only verifiable source references, never treat autonomy as user chat.

    For `relationship`, keep only user-origin-backed pointers while preserving the full
    `evidence_refs` in the consolidation log.
    """
    s3_sources = []
    seen = set()
    ev_has_user = {
        m['event_id']: bool(m['chat_refs'])
        for m in mem_by_id.values() if m.get('event_id')
    }

    def add(ref):
        if SOURCE_REF.fullmatch(ref) and ref not in seen:
            s3_sources.append(ref)
            seen.add(ref)

    for ref in refs:
        if ref.startswith('autonomy:'):
            continue
        if ref.startswith('chat:'):
            add(ref)
            continue
        if ref.startswith('event:'):
            ev_id = ref.split(':', 1)[1]
            if section != 'relationship' or ev_has_user.get(ev_id):
                add(ref)
            continue
        if ref.startswith('memory:'):
            mid = ref.split(':', 1)[1]
            mem = mem_by_id.get(mid)
            if mem:
                has_user = bool(mem['chat_refs'])
                if section != 'relationship' or has_user:
                    add(ref)
                    if mem['event_id']:
                        add('event:' + mem['event_id'])
                for cref in mem['chat_refs']:
                    add(cref)
            elif section != 'relationship':
                add(ref)
    return s3_sources[:8]


class DreamApplyMixin:
    def _apply_outputs(self, parsed, batch, state, values, run_id):
        batch_refs = batch['batch_refs']
        mem_by_id = batch['mem_by_id']
        existing = self._existing_cognition_snapshot()

        existing_corpus = []
        for sec_text in (existing['facts'], existing['growth']):
            for para in sec_text.split('\n\n'):
                if para.strip():
                    existing_corpus.append(para.strip())
        for item in existing['relationship_items']:
            existing_corpus.append(item['text'])

        summary = {
            'cognition_updates': [],
            'event_moves': [],
            'event_revisions': [],
            'event_closures': [],
            'reverify': {'checked': False, 'changed': False},
            'rejected_ungrounded': 0,
            'skipped_duplicates': 0,
        }
        retryable_refs = set()

        # 0. Periodically reverify existing relationship evidence (never mutates locked/lan items).
        if self.profile is not None and hasattr(self.profile, 'reverify_relationship_evidence'):
            try:
                rev_res = self.profile.reverify_relationship_evidence()
                summary['reverify'] = {'checked': True, 'changed': bool(rev_res.get('changed'))}
            except Exception:
                summary['reverify'] = {'checked': False, 'changed': False}

        # 0.5 Dream: events, through the same entries Peter's own saves use. An unexpected write error
        # raises like any other apply failure, so the pending commit resumes without a second model call.
        self._apply_event_ops(parsed, batch, summary)

        # 1. Cognition updates use the existing profile store.
        # Apply space-freeing revisions before new additions so tight sections can compact first.
        batch_seen_texts = list(existing_corpus)
        ordered_updates = sorted(
            parsed['cognition_updates'],
            key=lambda item: 0 if item.get('kind') in ('revision', 'rewrite') else 1,
        )
        for upd in ordered_updates:
            valid_refs = [r for r in upd['evidence_refs'] if r in batch_refs]
            if not valid_refs:
                summary['rejected_ungrounded'] += 1
                continue
            section = upd['section']
            kind = upd['kind']
            text = upd['text']
            replace_old = (batch.get('existing_cognition') or {}).get(section, '') if kind == 'rewrite' else ''
            if kind == 'new' and not is_novel_text(text, batch_seen_texts):
                summary['skipped_duplicates'] += 1
                continue
            if kind == 'revision' and not upd['replace_id']:
                summary['rejected_ungrounded'] += 1
                continue

            s3_sources = expand_sources(valid_refs, mem_by_id, section=section)
            has_non_autonomy = bool(s3_sources)
            req_status = (
                'confirmed'
                if (section == 'relationship' and upd['claim_status'] == 'evidence_backed' and has_non_autonomy)
                else 'uncertain'
            )

            entry = {
                'kind': kind,
                'section': section,
                'text': text,
                'replace_old_text': replace_old,
                'reason': upd['reason'],
                'evidence_refs': valid_refs,
                's3_sources': s3_sources,
                'requested_status': req_status,
                'governance_outcome': 'profile_unavailable',
                'effective_status': 'not_applied',
                'message': '',
                'item_id': '',
            }
            msg, st_label, detail = '', '被拒绝', {}
            if self.profile is None:
                retryable_refs.update(valid_refs)
            elif section == 'relationship':
                msg, st_label, detail = apply_relationship(
                    self.profile, upd,
                    sources=s3_sources if upd['claim_status'] == 'evidence_backed' else (),
                    status=req_status)
            else:
                # Content-deterministic idempotency key survives partial crashes & batch shifts.
                idem_key = f"cons:{section}:{kind}:{_sha([_norm_text(text), _norm_text(replace_old)])[:16]}"
                msg, st_label, detail = self.profile.rewrite_dream_section(
                    section, replace_old, text, status=req_status, sources=s3_sources,
                    idempotency_key=idem_key,
                )
            entry['message'] = str(msg or '')
            if self.profile is not None and st_label == '成功':
                batch_seen_texts.append(text)
                entry['governance_outcome'] = 'accepted'
                if kind in ('revision', 'rewrite'):
                    state['totals']['cognition_revised'] += 1
                else:
                    state['totals']['cognition_written'] += 1
                if section == 'relationship':
                    rel_state = detail.get('item') or {}
                    entry['item_id'] = rel_state.get('id', '')
                    eff = rel_state.get('status', 'uncertain')
                    if eff == 'confirmed' and not rel_state.get('prompt_vetoed'):
                        entry['effective_status'] = 'effective_confirmed'
                    else:
                        entry['effective_status'] = 'effective_uncertain'
                else:
                    entry['effective_status'] = 'effective_learned'
            elif self.profile is not None:
                code = detail.get('code')
                if code == 'blocked_sovereignty':
                    entry['governance_outcome'] = 'blocked_sovereignty'
                    entry['effective_status'] = 'blocked_sovereignty'
                    state['totals']['cognition_blocked'] += 1
                elif code == 'rejected_budget':
                    entry['governance_outcome'] = 'rejected_budget'
                    entry['effective_status'] = 'rejected_budget'
                    retryable_refs.update(valid_refs)
                else:
                    entry['governance_outcome'] = 'rejected'
                    entry['effective_status'] = 'rejected'
                    if kind == 'rewrite' and code == 'conflict_stale':
                        # Keep the sent material for the next normal Dream. A rewrite can
                        # cite an event, chat, or anchor instead of a new memory's own ref.
                        retryable_refs.update('memory:' + mem['id'] for mem in batch['new_memories'])
                        retryable_refs.update(auto['id'] for auto in batch['autonomy_items'])
            summary['cognition_updates'].append(entry)

        return summary, retryable_refs

    def _dream_events(self):
        return self.memory.event_memory() if self.memory is not None else None

    def _apply_event_ops(self, parsed, batch, summary):
        moves, closures = parsed.get('event_moves') or [], parsed.get('event_closures') or []
        revisions = parsed.get('event_revisions') or []
        if not moves and not closures and not revisions:
            return
        events = self._dream_events()
        batch_refs = batch['batch_refs']
        shown = batch['mem_by_id']
        targets = {'event:' + m['event_id']: m for m in shown.values() if m.get('event_id')}
        for op in revisions:
            ref = op['memory_ref']
            mem = shown.get(ref.removeprefix('memory:'))
            if not mem or ref not in batch_refs or not mem.get('event_id'):
                summary['rejected_ungrounded'] += 1
                continue
            outcome = 'events_unavailable' if events is None else events.apply_dream_revision(mem, op)
            summary['event_revisions'].append({'memory_ref': ref, 'outcome': outcome})
        for op in moves:
            entry = {'memory_ref': op['memory_ref'], 'to_event_ref': op['to_event_ref']}
            source = shown.get(op['memory_ref'].removeprefix('memory:'))
            target = targets.get(op['to_event_ref'])
            if not source or not target or op['memory_ref'] not in batch_refs:
                summary['rejected_ungrounded'] += 1
                continue
            story = op.get('story')
            source_at, target_at = (_parse_dt(m.get('event_first_at')) for m in (source, target))
            if source_at and target_at and source_at < target_at:
                entry['outcome'] = 'would_reverse_timeline'
            elif not story or not source.get('whole') or not target.get('whole') or _contains_secret(story):
                entry['outcome'] = 'needs_full_revision'
            else:
                entry['outcome'] = ('events_unavailable' if events is None else events.attach_memory(
                    source['id'], target['event_id'], why='梦境整理：' + op['reason'],
                    story=story, snapshots=(source, target)))
            summary['event_moves'].append(entry)
        for op in closures:
            entry = {'event_ref': op['event_ref']}
            ref, quote = op.get('evidence_ref'), op.get('evidence_quote')
            if (not isinstance(ref, str) or not ref.startswith('chat:')
                    or not isinstance(quote, str) or not quote.strip()):
                summary['rejected_ungrounded'] += 1
                continue
            cited = next((m for m in batch['mem_by_id'].values()
                          if 'event:' + m.get('event_id', '') == op['event_ref']
                          and m.get('ending_evidence', {}).get(ref) == quote), None)
            if cited is None:
                summary['rejected_ungrounded'] += 1
                continue

            def is_current():
                if self.profile is None:
                    return False
                chat, _ = self.profile._chat_lookup(ref[5:], _EvidenceBudget(self.profile.evidence_budget_ms))
                return (chat is not None and ' '.join(chat['text'].split()) == ' '.join(quote.split())
                        and any(m['fingerprint'] == cited['fingerprint']
                                and m['ending_evidence'].get(ref) == quote for m in self._read_db_memories(cited['id'])))

            entry['outcome'] = ('events_unavailable' if events is None else events.close_event(
                cited['event_id'], '梦境整理：' + op['reason'], if_current=is_current))
            summary['event_closures'].append(entry)

    def _due_check(self, state, values, *, trigger, force):
        if not values['enabled'] and trigger != 'manual':
            return False, 'disabled'
        cap = Decimal(str(values['daily_budget_cny']))
        if cap <= 0:
            return False, 'budget_cap_zero'
        now_stamp = self._now()
        now_dt = _parse_dt(now_stamp)
        today = now_stamp[:10]
        runs_today = int(state.get('runs_today') or 0) if state.get('day') == today else 0
        # Daily run cap is a hard budget guard and is never bypassed by `force`.
        if runs_today >= int(values['max_runs_per_day']):
            return False, 'daily_run_limit'
        if not force and state.get('cooldown_until'):
            if state.get('last_status') == 'budget_exhausted' and self._budget_recovered(state, values, today):
                pass
            else:
                cd_dt = _parse_dt(state['cooldown_until'])
                if cd_dt is not None and now_dt is not None and now_dt < cd_dt:
                    return False, 'failure_backoff'
        if trigger == 'scheduled' and not force and now_dt is not None:
            boundary = self._night_start(now_dt)
            if now_dt >= boundary + DREAM_WINDOW:
                return False, 'outside_dream_window'
            last_dt = _parse_dt(state.get('last_success_at'))
            if last_dt is not None:
                nights = (boundary.date() - self._night_start(last_dt.astimezone(now_dt.tzinfo)).date()).days
                if nights * 24 < float(values['interval_hours']):
                    return False, 'interval_not_elapsed'
        return True, ''

    def _night_start(self, moment):
        """Anchor Dream to the existing local end-of-day setting, not the last run's clock time."""
        try:
            from veil.brain.experience_memory import load_settings
            raw = (getattr(self.cfg, 'memory', None) or {}).get('experience')
            hour, minute = [int(part) for part in load_settings(raw)['day_end'].split(':')]
        except Exception:
            hour, minute = 23, 30
        boundary = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if moment < boundary:
            boundary -= timedelta(days=1)
        return boundary

    def _previous_night_note(self, state, batch):
        # Only describe the just-missed night, and only if today's batch already
        # has something from then to look at. The note never triggers a run.
        now = _parse_dt(self._now())
        if now is None:
            return None
        previous = self._night_start(now) - timedelta(days=1)
        end = previous + DREAM_WINDOW
        dates = [item.get('created') for item in batch['new_memories']]
        dates += [item.get('started_at') for item in batch['autonomy_items']]
        if not any(stamp is not None and stamp < end for stamp in map(_parse_dt, dates)):
            return None
        runs = [row for row in self.recent_runs(limit=30)
                if isinstance(row, dict) and (start := _parse_dt(row.get('started_at'))) is not None
                and previous <= start < end]
        runs.reverse()
        success = _parse_dt(state.get('last_success_at'))
        if any(row.get('status') == 'completed' for row in runs) or (success and previous <= success < end):
            return None
        if runs:
            if runs[-1].get('status') == 'budget_exhausted':
                detail = 'A Dream run was skipped because the memory budget was unavailable.'
            else:
                detail = 'A Dream run did not finish successfully.'
        else:
            detail = 'No Dream run was recorded. The reason is not known.'
        return {'date': previous.date().isoformat(), 'summary': detail}

    @staticmethod
    def _serialize_sent_batch(batch):
        """Serialize the exact sent batch into a durable JSON-safe pending-commit checkpoint."""
        return {
            'batch_key': batch['batch_key'],
            'new_memories': list(batch['new_memories']),
            'anchor_memories': list(batch['anchor_memories']),
            'autonomy_items': list(batch['autonomy_items']),
            'batch_refs': sorted(batch['batch_refs']),
            'inputs_summary': inputs_summary_for(batch),
            'existing_cognition': {s: (batch.get('existing_cognition') or {}).get(s, '') for s in ('facts', 'growth')},
            'active_memory_ids': list(batch.get('active_memory_ids') or []),
            'active_autonomy_ids': list(batch.get('active_autonomy_ids') or []),
        }

    @staticmethod
    def _deserialize_sent_batch(raw):
        new_mems = list(raw.get('new_memories') or [])
        anc_mems = list(raw.get('anchor_memories') or [])
        autos = list(raw.get('autonomy_items') or [])
        mem_by_id = {m['id']: m for m in (*new_mems, *anc_mems) if isinstance(m, dict) and m.get('id')}
        return {
            'batch_key': str(raw.get('batch_key') or ''),
            'new_memories': new_mems,
            'anchor_memories': anc_mems,
            'autonomy_items': autos,
            'batch_refs': set(raw.get('batch_refs') or []),
            'mem_by_id': mem_by_id,
            'inputs_summary': dict(raw.get('inputs_summary') or {}),
            'active_memory_ids': list(raw.get('active_memory_ids') or []),
            'active_autonomy_ids': list(raw.get('active_autonomy_ids') or []),
            'existing_cognition': {**dict(raw.get('existing_cognition') or {}), 'relationship_items': []},
        }

    def _commit_pending(self, values, *, resumed=False, stopped=lambda: False):
        """Apply a persisted `pending_commit` checkpoint without re-calling the consolidation model."""
        start_mono = time.monotonic()
        with self.mutex:
            state = self._load_state()
            pending = state.get('pending_commit')
            if not isinstance(pending, dict):
                return {'ok': False, 'status': 'skipped', 'reason': 'no_pending_commit'}
            attempts = int(pending.get('attempts') or 0)
            if attempts >= MAX_COMMIT_ATTEMPTS:
                stamp = self._now()
                abandoned = self._build_run_record(
                    run_id=str(pending.get('run_id') or ''),
                    started_at=str(pending.get('started_at') or stamp),
                    finished_at=stamp,
                    trigger=str(pending.get('trigger') or 'manual'),
                    status='apply_abandoned',
                    reason='max_commit_attempts_exceeded',
                    batch_key=str(pending.get('batch_key') or ''),
                    inputs=dict((pending.get('sent_batch') or {}).get('inputs_summary') or {}),
                    resumed_from_pending_commit=resumed,
                )
                state['pending_commit'] = None
                state['in_flight'] = None
                state['last_run_at'] = stamp
                state['last_status'] = 'apply_abandoned'
                state['last_reason'] = 'max_commit_attempts_exceeded'
                self._save_state(state)
                self._append_run(abandoned)
                return {'ok': False, **abandoned}
            pending['attempts'] = attempts + 1
            state['pending_commit'] = pending
            self._save_state(state)
            parsed = pending.get('parsed') or {'cognition_updates': []}
            sent_batch = self._deserialize_sent_batch(pending.get('sent_batch') or {})
            run_id = str(pending.get('run_id') or 'cons-resume')
            started_at = str(pending.get('started_at') or self._now())
            trigger = str(pending.get('trigger') or 'manual')
            inputs_summary = dict(sent_batch.get('inputs_summary') or inputs_summary_for(sent_batch))
            orig_cost = round(float(pending.get('cost_cny') or 0.0), 6)
            prompt_tok = pending.get('prompt_tokens')
            completion_tok = pending.get('completion_tokens')
            cached_tok = pending.get('cached_tokens')
            cache_status = pending.get('cache_status')

        with self.mutex:
            state = self._load_state()
            finished_at = self._now()
            duration_ms = int((time.monotonic() - start_mono) * 1000)
            try:
                applied, retryable_refs = self._apply_outputs(
                    parsed, sent_batch, state, values, run_id,
                )
            except Exception as exc:
                # Preserve pending_commit so the next run resumes committing at ¥0!
                if isinstance(state.get('pending_commit'), dict):
                    state['pending_commit']['last_error'] = type(exc).__name__
                state['in_flight'] = None
                state['last_run_at'] = finished_at
                state['last_run_id'] = run_id
                state['last_status'] = 'apply_failed'
                state['last_reason'] = type(exc).__name__
                state['totals']['runs'] += 1
                state['totals']['failed'] += 1
                failures = int(state.get('consecutive_failures') or 0) + 1
                state['consecutive_failures'] = failures
                backoff_min = min(120, 15 * (2 ** min(failures - 1, 3)))
                now_dt = _parse_dt(finished_at)
                if now_dt is not None:
                    state['cooldown_until'] = (
                        now_dt + timedelta(minutes=backoff_min)
                    ).isoformat(timespec='seconds')
                fail_rec = self._build_run_record(
                    run_id=run_id, started_at=started_at, finished_at=finished_at,
                    trigger=trigger, status='apply_failed', reason=type(exc).__name__,
                    batch_key=sent_batch['batch_key'], inputs=inputs_summary,
                    cost_cny=0.0 if resumed else orig_cost, original_cost_cny=orig_cost,
                    resumed_from_pending_commit=resumed,
                    prompt_tokens=prompt_tok, completion_tokens=completion_tok,
                    cached_tokens=cached_tok, cache_status=cache_status, duration_ms=duration_ms,
                )
                self._save_state(state, lock=False)
                self._append_run(fail_rec)
                return {'ok': False, **fail_rec}

            for mem in sent_batch['new_memories']:
                if f"memory:{mem['id']}" not in retryable_refs:
                    state['processed_memories'][mem['id']] = mem['fingerprint']
            for auto in sent_batch['autonomy_items']:
                if auto['id'] not in retryable_refs:
                    state['processed_autonomy'][auto['started_at']] = auto['fingerprint']
            if not retryable_refs:
                state['processed_batches'][sent_batch['batch_key']] = finished_at
            state['pending_commit'] = None
            state['in_flight'] = None
            state['last_run_at'] = finished_at
            state['last_success_at'] = finished_at
            state['last_run_id'] = run_id
            state['last_status'] = 'completed'
            state['last_reason'] = ''
            state['consecutive_failures'] = 0
            state['cooldown_until'] = ''
            state['budget_backoff_streak'] = 0
            state['budget_exhausted_snapshot'] = None
            state['totals']['runs'] += 1
            state['totals']['completed'] += 1
            run_record = self._build_run_record(
                run_id=run_id, started_at=started_at, finished_at=finished_at,
                trigger=trigger, status='completed', reason='',
                batch_key=sent_batch['batch_key'], inputs=inputs_summary, results=applied,
                cost_cny=0.0 if resumed else orig_cost, original_cost_cny=orig_cost,
                resumed_from_pending_commit=resumed,
                prompt_tokens=prompt_tok, completion_tokens=completion_tok,
                cached_tokens=cached_tok, cache_status=cache_status, duration_ms=duration_ms,
            )
            self._save_state(
                state,
                active_memory_ids=sent_batch.get('active_memory_ids'),
                active_autonomy_ids=sent_batch.get('active_autonomy_ids'),
            )
            self._append_run(run_record)
        return {'ok': True, **run_record}

