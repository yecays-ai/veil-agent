"""Persistent Dream state and reconciliation of candidate governance."""
import hashlib
from datetime import datetime, timezone

from veil.brain.learned_evidence import _matches_governed_claim


POLICY_VERSION = 's6-3.v1'

MAX_PROCESSED_FEEDBACK = 4000

MAX_ANALYZED_FEEDBACK = 4000

MAX_REFLECTION_OPERATIONS = 2000

_VALID_EXP_TYPES = frozenset({
    'success', 'failure', 'unfulfilled_commitment', 'unverified_improvement', 'unknown_legacy',
})

_VALID_EXP_DOMAINS = frozenset({
    'relationship_consensus', 'commitment_accountability', 'work_method', 'autonomous_practice',
})

_VALID_EVIDENCE_TIERS = frozenset({
    'L1_user_feedback', 'L2_objective_action', 'L3_autonomy_reflection', 'L4_self_eval',
})

_VALID_PROMOTERS = frozenset({'lan', 'objective_corroboration', 's3_user_evidence', ''})

_VALID_EVIDENCE_STATES = frozenset({'valid', 'partial_stale', 'invalid', 'unavailable'})

_KIND_DOMAINS = {
    'communication_pattern': 'relationship_consensus',
    'tool_lesson': 'work_method',
    'autonomy_lesson': 'autonomous_practice',
}

def _parse_dt(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    for candidate in (text, text[:19], text[:10]):
        try:
            dt = datetime.fromisoformat(candidate)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _empty_state():
    return {
        'version': 1,
        'processed_memories': {},
        'processed_autonomy': {},
        'processed_feedback_ids': {},
        'analyzed_feedback_ids': {},
        'reflection_operations': {},
        'processed_batches': {},
        'in_flight': None,
        'pending_commit': None,
        'last_run_at': '',
        'last_success_at': '',
        'last_run_id': '',
        'last_status': 'never',
        'last_reason': '',
        'day': '',
        'runs_today': 0,
        'consecutive_failures': 0,
        'cooldown_until': '',
        'budget_backoff_streak': 0,
        'budget_exhausted_snapshot': None,
        'totals': {
            'runs': 0,
            'completed': 0,
            'skipped': 0,
            'failed': 0,
            'budget_exhausted': 0,
            'cognition_written': 0,
            'cognition_revised': 0,
            'cognition_blocked': 0,
            'semantic_queued': 0,
            'experience_created': 0,
            'experience_revised': 0,
        },
        'experience_candidates': [],
        'pending_cognition_updates': [],
        'vetoed_experiences': [],
        'recent_ui_runs': [],
    }


def _normalise_experience(row):
    """Project old p7.experience.v1 rows into the additive S1 contract without migrating files."""
    out = dict(row or {})
    exp_type = str(out.get('experience_type') or '')
    out['experience_type'] = exp_type if exp_type in _VALID_EXP_TYPES else 'unknown_legacy'
    domain = str(out.get('domain') or '')
    inferred = _KIND_DOMAINS.get(str(out.get('kind') or ''), '')
    out['domain'] = domain if domain in _VALID_EXP_DOMAINS else inferred
    exceptions = out.get('exceptions')
    out['exceptions'] = [str(item).strip()[:120] for item in exceptions[:4]
                         if isinstance(item, str) and item.strip()] if isinstance(exceptions, list) else []
    tier = str(out.get('origin_evidence_tier') or '')
    out['origin_evidence_tier'] = tier if tier in _VALID_EVIDENCE_TIERS else 'L4_self_eval'
    promoter = str(out.get('promoted_by') or '')
    out['promoted_by'] = promoter if promoter in _VALID_PROMOTERS else ''
    out['locked'] = out.get('locked') is True
    evidence_state = str(out.get('evidence_state') or '')
    out['evidence_state'] = evidence_state if evidence_state in _VALID_EVIDENCE_STATES else 'unavailable'
    fingerprints = out.get('evidence_fingerprints')
    out['evidence_fingerprints'] = {
        str(key): str(value) for key, value in fingerprints.items()
        if isinstance(key, str) and isinstance(value, str) and value
    } if isinstance(fingerprints, dict) else {}
    refs = [str(item) for item in (out.get('evidence_refs') or ()) if isinstance(item, str)]
    stored_core = out.get('core_evidence_refs')
    out['core_evidence_refs'] = [str(item) for item in stored_core
                                 if isinstance(item, str) and item in refs] \
        if isinstance(stored_core, list) else []
    decision = str(out.get('decision') or '')
    out['decision'] = decision if decision in ('confirm', 'veto', 'outdated', 'restore') else ''
    out['supersedes'] = str(out.get('supersedes') or '')
    out['superseded_by'] = str(out.get('superseded_by') or '')
    out['trigger_embedding'] = out.get('trigger_embedding') if isinstance(out.get('trigger_embedding'), dict) else None
    verification = out.get('verification') if isinstance(out.get('verification'), dict) else {}
    def count(key):
        value = verification.get(key)
        return value if type(value) is int and value >= 0 else 0

    out['verification'] = {
        'exposed_count': count('exposed_count'),
        'explicit_rebutted_count': count('explicit_rebutted_count'),
        'explicit_suspended_count': count('explicit_suspended_count'),
        'positive_outcomes': count('positive_outcomes'),
        'negative_outcomes': count('negative_outcomes'),
        'consecutive_negatives': count('consecutive_negatives'),
        'last_exposed_at': str(verification.get('last_exposed_at') or ''),
        'last_verified_at': str(verification.get('last_verified_at') or ''),
        'suspension_until': str(verification.get('suspension_until') or ''),
        'review_flag': verification.get('review_flag') is True,
    }
    return out


def _stamp_after(left, right):
    left_dt, right_dt = _parse_dt(left), _parse_dt(right)
    if left_dt is None:
        return False
    if right_dt is None:
        return True
    return left_dt > right_dt


_GOVERNANCE_FIELDS = ('status', 'decision', 'decided_by', 'decided_at', 'updated_at', 'note')


def _adopt_governance(row, source):
    for key in _GOVERNANCE_FIELDS:
        if key in source:
            row[key] = source[key]
        else:
            row.pop(key, None)


def _resolve_governance_winner(row, disk_row):
    """Keep the newer veto/restore decision when two snapshots disagree."""
    row_status = str(row.get('status') or '')
    disk_status = str(disk_row.get('status') or '')
    if row_status == disk_status:
        return
    row_stamp = row.get('decided_at') or row.get('updated_at')
    disk_stamp = disk_row.get('decided_at') or disk_row.get('updated_at')
    if disk_status == 'vetoed' and row_status != 'vetoed':
        if row.get('decision') == 'restore' and _stamp_after(row_stamp, disk_stamp):
            return
        if not row_stamp or _stamp_after(disk_stamp, row_stamp):
            _adopt_governance(row, disk_row)
        return
    if row_status == 'vetoed' and disk_status != 'vetoed':
        if disk_row.get('decision') in ('restore', 'confirm') and _stamp_after(disk_stamp, row_stamp):
            _adopt_governance(row, disk_row)
        return
    if _stamp_after(disk_stamp, row_stamp):
        _adopt_governance(row, disk_row)


def _embedding_generation(cache):
    generation = cache.get('generation') if isinstance(cache, dict) else None
    return generation if type(generation) is int and generation >= 0 else 0


def _merge_candidate_embedding(row, disk_row):
    """Preserve the latest locked cache write, independently of wall-clock time."""
    from veil.brain.experience_provider import experience_embedding_text
    text = experience_embedding_text(_normalise_experience(row))
    fingerprint = hashlib.sha256(text.encode('utf-8', 'replace')).hexdigest()
    current = row.get('trigger_embedding') if isinstance(row.get('trigger_embedding'), dict) else {}
    disk = disk_row.get('trigger_embedding') if isinstance(disk_row.get('trigger_embedding'), dict) else {}
    current_valid = (current.get('fingerprint') == fingerprint
                     and type(current.get('dimension')) is int
                     and isinstance(current.get('vector'), list)
                     and len(current['vector']) == current['dimension'])
    disk_valid = (disk.get('fingerprint') == fingerprint
                  and type(disk.get('dimension')) is int
                  and isinstance(disk.get('vector'), list)
                  and len(disk['vector']) == disk['dimension'])
    # Generations are allocated only by cache_experience_embedding under write_lock.
    # Equal generations (including legacy caches at 0) keep the committed disk value.
    disk_is_newer = (disk_valid and (
        not current_valid
        or _embedding_generation(disk) >= _embedding_generation(current)
    ))
    if disk_is_newer:
        row['trigger_embedding'] = dict(disk)
    elif not current_valid:
        row.pop('trigger_embedding', None)


def _merge_verification(row, disk_row):
    """Monotonically merge observable verification counters and suspension stamps."""
    cur = row.get('verification') if isinstance(row.get('verification'), dict) else {}
    disk = disk_row.get('verification') if isinstance(disk_row.get('verification'), dict) else {}
    if not cur and not disk:
        return
    merged = dict(cur)
    # A settlement projection is computed from the current active ledger. When it is newer than
    # the disk projection it is authoritative even if a counter went down (feedback was removed).
    def _seq(value):
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    projection_newer = (_seq(cur.get('projection_seq')) > _seq(disk.get('projection_seq'))
                        or (_seq(cur.get('projection_seq')) == _seq(disk.get('projection_seq'))
                            and _stamp_after(cur.get('projection_at'), disk.get('projection_at'))))
    for key in ('exposed_count', 'explicit_rebutted_count', 'explicit_suspended_count',
                'positive_outcomes', 'negative_outcomes'):
        c_val = cur.get(key) if type(cur.get(key)) is int and cur.get(key) >= 0 else 0
        d_val = disk.get(key) if type(disk.get(key)) is int and disk.get(key) >= 0 else 0
        merged[key] = c_val if projection_newer else max(c_val, d_val)
    for key in ('last_exposed_at', 'last_verified_at'):
        c_ts, d_ts = str(cur.get(key) or ''), str(disk.get(key) or '')
        if projection_newer:
            merged[key] = c_ts
        elif _stamp_after(d_ts, c_ts):
            merged[key] = d_ts
        else:
            merged[key] = c_ts
    for key in ('suspension_until',):
        c_ts, d_ts = str(cur.get(key) or ''), str(disk.get(key) or '')
        if _stamp_after(d_ts, c_ts):
            merged[key] = d_ts
        elif c_ts:
            merged[key] = c_ts
        else:
            merged[key] = d_ts
    if disk.get('review_flag') is True or cur.get('review_flag') is True:
        merged['review_flag'] = True
    c_neg = cur.get('consecutive_negatives') if type(cur.get('consecutive_negatives')) is int else 0
    d_neg = disk.get('consecutive_negatives') if type(disk.get('consecutive_negatives')) is int else 0
    if projection_newer:
        merged['consecutive_negatives'] = c_neg
    elif _stamp_after(cur.get('last_verified_at'), disk.get('last_verified_at')):
        # A later positive event resets the sequence; never resurrect the older disk streak.
        merged['consecutive_negatives'] = c_neg
    elif _stamp_after(disk.get('last_verified_at'), cur.get('last_verified_at')):
        merged['consecutive_negatives'] = d_neg
    else:
        merged['consecutive_negatives'] = max(c_neg, d_neg)
    merged['projection_at'] = (cur.get('projection_at')
                               if _stamp_after(cur.get('projection_at'), disk.get('projection_at'))
                               else disk.get('projection_at') or '')
    merged['projection_seq'] = max(_seq(cur.get('projection_seq')),
                                   _seq(disk.get('projection_seq')))
    row['verification'] = merged


def _merge_governance_state(state, disk):
    """Merge an older in-memory snapshot with the state currently on disk.

    `_save_state()` may run after a long consolidation pass started from an old snapshot.
    Re-reading the on-disk governance fields under the write lock keeps permanent vetoes
    and later explicit restores monotonic even across processes/instances.
    """
    if not isinstance(disk, dict) or not isinstance(state, dict):
        return state
    disk_rows = {row.get('id'): row for row in (disk.get('experience_candidates') or [])
                 if isinstance(row, dict) and row.get('id')}
    rows = [row for row in (state.get('experience_candidates') or []) if isinstance(row, dict)]
    seen = {row.get('id') for row in rows}
    for row_id, disk_row in disk_rows.items():
        if row_id not in seen:
            rows.append(dict(disk_row))
    for row in rows:
        disk_row = disk_rows.get(row.get('id'))
        if disk_row is not None and disk_row is not row:
            _resolve_governance_winner(row, disk_row)
            _merge_candidate_embedding(row, disk_row)
            _merge_verification(row, disk_row)
    state['experience_candidates'] = rows
    for key, cap in (('processed_feedback_ids', MAX_PROCESSED_FEEDBACK),
                     ('analyzed_feedback_ids', MAX_ANALYZED_FEEDBACK),
                     ('reflection_operations', MAX_REFLECTION_OPERATIONS)):
        merged = {}
        for source in (disk.get(key), state.get(key)):
            if isinstance(source, dict):
                merged.update(source)
        if len(merged) > cap:
            merged = {k: merged[k] for k in list(merged)[-cap:]}
        state[key] = merged
    ledger = []
    for source in (disk.get('vetoed_experiences'), state.get('vetoed_experiences')):
        for value in source if isinstance(source, list) else ():
            if (isinstance(value, str) and value.strip()
                    and not any(_matches_governed_claim(value, old) for old in ledger)):
                ledger.append(value)
    for row in rows:
        if row.get('decision') != 'restore':
            continue
        guidance = str(row.get('guidance') or '')
        if guidance:
            ledger = [value for value in ledger
                      if not _matches_governed_claim(guidance, value)]
    state['vetoed_experiences'] = ledger
    return state


def _redact_run_for_log(record):
    """Strip personal cognitive prose from append-only operational run logs."""
    res = record.get('results') if isinstance(record.get('results'), dict) else {}
    redacted_res = {}
    if res:
        redacted_res = {
            'reverify': dict(res.get('reverify') or {}),
            'rejected_ungrounded': int(res.get('rejected_ungrounded') or 0),
            'skipped_duplicates': int(res.get('skipped_duplicates') or 0),
            'cognition_updates': [
                {
                    'kind': u.get('kind', ''),
                    'section': u.get('section', ''),
                    'item_id': u.get('item_id', ''),
                    'evidence_refs': list(u.get('evidence_refs') or []),
                    'requested_status': u.get('requested_status', ''),
                    'governance_outcome': u.get('governance_outcome', ''),
                    'effective_status': u.get('effective_status', ''),
                }
                for u in (res.get('cognition_updates') or []) if isinstance(u, dict)
            ],
            'experience_candidates': [
                {
                    'id': e.get('id', ''),
                    'kind': e.get('kind', ''),
                    'status': e.get('status', ''),
                    'supersedes_id': e.get('supersedes_id', ''),
                    'outcome': e.get('outcome', ''),
                    'evidence_refs': list(e.get('evidence_refs') or []),
                }
                for e in (res.get('experience_candidates') or []) if isinstance(e, dict)
            ],
            'event_moves': [dict(item) for item in (res.get('event_moves') or []) if isinstance(item, dict)],
            'event_closures': [dict(item) for item in (res.get('event_closures') or []) if isinstance(item, dict)],
        }
    return {
        'run_id': record.get('run_id', ''),
        'started_at': record.get('started_at', ''),
        'finished_at': record.get('finished_at', ''),
        'trigger': record.get('trigger', ''),
        'status': record.get('status', ''),
        'reason': record.get('reason', ''),
        'batch_key': record.get('batch_key', ''),
        'policy_version': record.get('policy_version', POLICY_VERSION),
        'inputs': dict(record.get('inputs') or {}),
        'results': redacted_res,
        'cost_cny': record.get('cost_cny', 0.0),
        'prompt_tokens': record.get('prompt_tokens'),
        'completion_tokens': record.get('completion_tokens'),
        'cached_tokens': record.get('cached_tokens'),
        'cache_status': record.get('cache_status'),
        'duration_ms': record.get('duration_ms'),
    }
