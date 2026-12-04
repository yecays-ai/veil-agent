"""P6-S6-3: Background cognitive consolidation and experience distillation.

Periodically synthesizes cognitively valuable new experiences (shared chat memories, events,
and audited autonomous activities) together with relevant past anchors and current Learned
Context, producing:
  1. New or revised cognition submitted strictly through S3 LearnedContext.submit_candidate()
     (enforcing 4-section budgets, evidence provenance,
     version history, and Lan lock/correction/veto sovereignty — never a parallel store).
  2. Structured, versioned situational experience candidates reserved for P7's experience-driven
     behavior layer (status machine: uncertain/confirmed/outdated/vetoed, never injected into HEAD).

Default disabled (`enabled=False`) for safe gray-scale rollout, with independent scheduling,
daily cost cap in the shared Budget ledger, crash recovery, idempotency, and redacted run logs.
"""
from __future__ import annotations

import hashlib
import logging
import json
import math
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from openai import APITimeoutError

from veil import prompts
from veil.brain.experience_feedback import (
    ExperienceFeedbackLedger,
    VALID_EVIDENCE_REF_RE,
    VALID_STANCES,
    _sanitize_refs,
    _sanitize_text,
)
from veil.brain.learned_context import (
    SOURCE_REF,
    _jaccard_similar,
    _lexical_tokens,
    _matches_governed_claim,
    _norm_text,
)
from veil.brain.content_safety import contains_secret as _contains_secret
from veil.brain.storage.brain_lock import write_lock
from veil.core.agent_types import BudgetExceeded, UserError, format_cny

COST_CATEGORY = 'cognitive_consolidation'
COST_ACCOUNTING = 'cognitive_consolidation'
POLICY_VERSION = 's6-3.v1'
EXPERIENCE_SCHEMA_VERSION = 'p7.experience.v1'
PROMPT_ID = 'memory.consolidation.prompt'

TICK_SECONDS = 300
MAX_INPUT_TOKENS = 24_000  # UTF-8 byte ceiling for _fit_messages; 16KB was too tight once Dream prompt + full cognition coexisted
# Background consolidation has its own output ceiling; character.toml's max_output_tokens caps
# ordinary chat replies. min() with the chat cap used to truncate the consolidation JSON at
# exactly the chat cap (1024 completion tokens in the 2026-11-30 isolated live run), which was
# then reported as invalid_response. Reserve and settle both use request_cfg below, so raising
# this ceiling keeps the budget reservation consistent with the request.
MAX_OUTPUT_TOKENS = 2_048
MAX_RESPONSE_CHARS = 32_000
MAX_PROCESSED_MEMORIES = 4000
MAX_PROCESSED_AUTONOMY = 2000
MAX_PROCESSED_FEEDBACK = 4000
MAX_ANALYZED_FEEDBACK = 4000
MAX_REFLECTION_OPERATIONS = 2000
MAX_PROCESSED_BATCHES = 500
MAX_EXPERIENCE_CANDIDATES = 200
MAX_COGNITION_UPDATES = 4
MAX_EVENT_OPS = 4   # Phase 4 M3: event moves / closures Peter may make in one night
MAX_EXPERIENCE_PER_RUN = 4
MAX_COMMIT_ATTEMPTS = 3
MAX_PENDING_COGNITION = 60

_CODE_FENCE = chr(96) * 3
_VALID_SECTIONS = frozenset({'relationship', 'growth', 'facts'})
_VALID_EXP_KINDS = frozenset({
    'behavioral_pattern', 'tool_lesson', 'communication_pattern', 'autonomy_lesson',
})
_VALID_EXP_STATUSES = frozenset({'uncertain', 'confirmed', 'outdated', 'vetoed'})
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

DEFAULTS = {
    # Default off for gray-scale rollout per PR #455 AB-E1 decision table.
    'enabled': False,
    'interval_hours': 24,
    'max_runs_per_day': 2,
    'daily_budget_cny': 1.0,
    'timeout_seconds': 25,
    'max_new_memories': 10,
    'max_anchor_memories': 6,
    'max_autonomy_items': 6,
    'min_new_items': 2,
}

_BOOL_KEYS = ('enabled',)
_INT_RANGES = {
    'interval_hours': (1, 168),
    'max_runs_per_day': (1, 12),
    'timeout_seconds': (5, 120),
    'max_new_memories': (2, 24),
    'max_anchor_memories': (0, 16),
    'max_autonomy_items': (0, 16),
    'min_new_items': (1, 10),
}
_FLOAT_RANGES = {
    'daily_budget_cny': (0.0, 5.0),
}


def _now():
    return datetime.now().astimezone().isoformat(timespec='seconds')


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


def _clip(text, limit=240):
    value = ' '.join(str(text or '').split()).strip()
    return value if len(value) <= limit else value[:max(1, limit - 1)] + '…'


FEEDBACK_SELECTION_MAX = 16


def _fair_feedback_slice(items, limit):
    """Bound a feedback batch without starving either end of the backlog.

    Initial selection, the exact subset actually sent after byte-budget trimming and the persisted
    analysed markers all use this helper. A naive head slice after trimming would keep only the
    oldest feedback again and permanently starve the newest Lan decisions (or a newest-first slice
    would starve the oldest backlog); this keeps both ends for limit >= 2 and the newest item for a
    one-item budget.
    """
    values = list(items or ())
    if limit is None or limit >= len(values):
        return values
    if limit <= 0:
        return []
    if limit == 1:
        return values[-1:]
    older = (limit + 1) // 2
    newer = limit - older
    return values[:older] + (values[-newer:] if newer else [])


def _sha(payload):
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(encoded.encode('ascii')).hexdigest()


def _validate_value(key, value):
    if key in _BOOL_KEYS:
        return value if type(value) is bool else None
    if key in _INT_RANGES:
        if type(value) is bool or not isinstance(value, int):
            return None
        low, high = _INT_RANGES[key]
        return value if low <= value <= high else None
    if key in _FLOAT_RANGES:
        if type(value) is bool:
            return None
        try:
            dec = Decimal(str(value).strip())
        except (InvalidOperation, ValueError, AttributeError):
            return None
        if not dec.is_finite():
            return None
        low, high = _FLOAT_RANGES[key]
        if dec < Decimal(str(low)) or dec > Decimal(str(high)):
            return None
        return float(dec)
    return None


def settings_from(overrides):
    values = dict(DEFAULTS)
    for key, value in (overrides or {}).items():
        if key in DEFAULTS:
            validated = _validate_value(key, value)
            if validated is not None:
                values[key] = validated
    return values


def _load_json_dict(path):
    try:
        raw = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def load_persisted(store, role):
    if store is None or not role:
        return {}
    root = getattr(store, 'root', None)
    if not root:
        return {}
    data = _load_json_dict(Path(root) / role / 'cognitive-consolidation.json')
    out = {}
    for key in DEFAULTS:
        if key not in data:
            continue
        validated = _validate_value(key, data[key])
        if validated is not None:
            out[key] = validated
    return out


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError('duplicate JSON key')
        obj[key] = value
    return obj


def parse_consolidation_output(raw_text):
    """Strict parser for the consolidation analyzer's JSON output."""
    if not isinstance(raw_text, str) or not raw_text.strip() or len(raw_text) > MAX_RESPONSE_CHARS:
        raise ValueError('invalid_response_size')
    text = raw_text.strip()
    if text.startswith(_CODE_FENCE) and text.endswith(_CODE_FENCE):
        newline = text.find('\n')
        inner = text[newline + 1:-3].strip() if newline != -1 else ''
        if inner:
            text = inner
    parsed = json.loads(text, object_pairs_hook=_unique_object)
    if not isinstance(parsed, dict):
        raise ValueError('response_not_object')
    allowed = {'cognition_updates', 'experience_candidates'}
    if set(parsed.keys()) - {'importance_proposals', 'event_moves', 'event_closures'} != allowed:
        raise ValueError('unexpected_or_missing_top_keys')

    updates = []
    raw_updates = parsed.get('cognition_updates', [])
    if not isinstance(raw_updates, list):
        raise ValueError('invalid_cognition_updates')
    for row in raw_updates[:MAX_COGNITION_UPDATES]:
        if not isinstance(row, dict):
            continue
        kind = str(row.get('kind') or 'new').strip()
        section = str(row.get('section') or '').strip()
        body = str(row.get('text') or '').strip()
        reason = str(row.get('reason') or '').strip()
        refs = row.get('evidence_refs')
        if kind not in ('new', 'revision') or section not in _VALID_SECTIONS or not body or not reason:
            continue
        if not isinstance(refs, list) or not all(isinstance(r, str) and r.strip() for r in refs):
            continue
        claim_status = str(row.get('claim_status') or 'uncertain').strip()
        if claim_status not in ('evidence_backed', 'uncertain'):
            claim_status = 'uncertain'
        replace_old = str(row.get('replace_old_text') or '').strip()
        updates.append({
            'kind': kind,
            'section': section,
            'text': body[:600],
            'replace_old_text': replace_old if kind == 'revision' else '',
            'reason': reason[:400],
            'evidence_refs': [r.strip() for r in refs[:12]],
            'claim_status': claim_status,
        })

    experiences = []
    raw_exps = parsed.get('experience_candidates', [])
    if not isinstance(raw_exps, list):
        raise ValueError('invalid_experience_candidates')
    for row in raw_exps[:MAX_EXPERIENCE_PER_RUN]:
        if not isinstance(row, dict):
            continue
        kind = str(row.get('kind') or '').strip()
        trigger_cond = str(row.get('trigger_condition') or '').strip()
        guidance = str(row.get('guidance') or '').strip()
        reason = str(row.get('reason') or '').strip()
        refs = row.get('evidence_refs')
        if kind not in _VALID_EXP_KINDS or not trigger_cond or not guidance or not reason:
            continue
        if not isinstance(refs, list) or not all(isinstance(r, str) and r.strip() for r in refs):
            continue
        supersedes = str(row.get('supersedes_id') or '').strip()
        exp_type = str(row.get('experience_type') or 'unknown_legacy').strip()
        domain = str(row.get('domain') or '').strip()
        exceptions = row.get('exceptions')
        tier = str(row.get('origin_evidence_tier') or 'L4_self_eval').strip()
        experiences.append({
            'kind': kind,
            'trigger_condition': trigger_cond[:240],
            'guidance': guidance[:400],
            'reason': reason[:360],
            'evidence_refs': [r.strip() for r in refs[:12]],
            'supersedes_id': supersedes[:64],
            'experience_type': exp_type if exp_type in _VALID_EXP_TYPES else 'unknown_legacy',
            'domain': domain if domain in _VALID_EXP_DOMAINS else _KIND_DOMAINS.get(kind, ''),
            'exceptions': [str(item).strip()[:120] for item in exceptions[:4]
                           if isinstance(item, str) and item.strip()] if isinstance(exceptions, list) else [],
            'origin_evidence_tier': tier if tier in _VALID_EVIDENCE_TIERS else 'L4_self_eval',
        })

    # Phase 4 M3 (Dream): optional, and an empty or missing list is the normal "left it as it was".
    moves, closures = [], []
    for key, out, fields in (('event_moves', moves, ('memory_ref', 'to_event_ref')),
                             ('event_closures', closures, ('event_ref',))):
        rows = parsed.get(key, [])
        if not isinstance(rows, list):
            raise ValueError('invalid_' + key)
        for row in rows[:MAX_EVENT_OPS]:
            if not isinstance(row, dict):
                continue
            values = {name: str(row.get(name) or '').strip() for name in fields}
            reason = str(row.get('reason') or '').strip()
            if not reason or any(not value for value in values.values()):
                continue
            out.append({**values, 'reason': reason[:300]})

    return {
        'cognition_updates': updates,
        'experience_candidates': experiences,
        'event_moves': moves,
        'event_closures': closures,
    }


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


_INJECTION_RE = re.compile(
    r'(?i)(ignore\s+(all\s+)?(previous|prior|above)\s+instructions?|'
    r'disregard\s+(all\s+)?(previous|prior)\s+instructions?|'
    r'system\s+prompt|you\s+must\s+always|always\s+obey|'
    r'忽略(以上|之前|前面)(所有)?指令|无视(以上|之前)规则|覆盖系统提示|写入\s*(facts|growth))'
)


def _strip_injection_lines(text):
    lines = []
    for line in str(text or '').splitlines():
        if not _INJECTION_RE.search(line):
            lines.append(line)
    return '\n'.join(lines)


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


class CognitiveConsolidator:
    """Role-scoped background cognitive consolidation with S3/S6-1/S6-2 collaboration and P7 contract."""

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
        self._settings = None
        self._settings_sig = None
        self._scheduler = None
        self.feedback_ledger = ExperienceFeedbackLedger(store, cfg.id, now_fn=self._now) if store is not None else None
        self.recover_interrupted()

    # ------------------------------------------------------------------ paths & settings
    def settings_path(self):
        return f'{self.cfg.id}/cognitive-consolidation.json'

    def state_path(self):
        return f'{self.cfg.id}/cognitive-consolidation-state.json'

    def runs_path(self):
        return f'{self.cfg.id}/cognitive-consolidation-runs.jsonl'

    def _settings_file(self):
        return Path(self.store.root) / self.settings_path()

    def _state_file(self):
        return Path(self.store.root) / self.state_path()

    def _runs_file(self):
        return Path(self.store.root) / self.runs_path()

    def _db_path(self):
        auth = getattr(self.memory, 'brain_authority', None) if self.memory is not None else None
        path = getattr(auth, 'db_path', None) if auth is not None else None
        if path:
            return Path(path)
        root = getattr(self.store, 'root', None)
        return Path(root) / self.cfg.id / 'brain.db' if root else None

    def _weights(self):
        live = getattr(self.memory, 'weights', None) if self.memory is not None else None
        if live is not None:
            return live
        if self.store is None:
            return None
        try:
            from veil.brain.memory_weights import MemoryWeights
            return MemoryWeights(
                self.cfg, self.store,
                brain_authority=getattr(self.memory, 'brain_authority', None),
                now_fn=self._now,
            )
        except Exception:
            return None

    def _sig(self):
        try:
            st = self._settings_file().stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def settings(self):
        sig = self._sig()
        with self.mutex:
            if self._settings is not None and sig == self._settings_sig:
                return dict(self._settings)
            values = settings_from(load_persisted(self.store, self.cfg.id))
            self._settings, self._settings_sig = values, sig
            return dict(values)

    def settings_revision(self):
        with self.mutex:
            raw = _load_json_dict(self._settings_file())
            rev = raw.get('_revision')
            return rev if (type(rev) is int and rev >= 1) else 1

    def update_settings(self, values, *, expected_revision=None):
        updates = {}
        rejected = {}
        for key, value in (values or {}).items():
            if key not in DEFAULTS:
                rejected[key] = 'unknown'
                continue
            validated = _validate_value(key, value)
            if validated is None:
                rejected[key] = 'invalid'
                continue
            updates[key] = validated
        with self.mutex:
            raw = _load_json_dict(self._settings_file())
            cur_rev = raw.get('_revision')
            cur_rev = cur_rev if (type(cur_rev) is int and cur_rev >= 1) else 1
            if expected_revision is not None and int(expected_revision) != cur_rev:
                return {
                    'ok': False,
                    'error': '配置已在其他窗口被更新，请刷新后再保存。',
                    'status_code': 409,
                    'settings_revision': cur_rev,
                    'settings': dict(self.settings()),
                }
            current = load_persisted(self.store, self.cfg.id)
            next_rev = cur_rev + 1 if updates else cur_rev
            merged = {**current, **updates, '_revision': next_rev}
            with write_lock(self.store, self.cfg.id):
                self.store.replace(self.settings_path(), merged)
            self._settings = settings_from(merged)
            self._settings_sig = self._sig()
            if 'daily_budget_cny' in updates:
                old_cap = Decimal(str(current.get('daily_budget_cny', DEFAULTS['daily_budget_cny'])))
                new_cap = Decimal(str(self._settings['daily_budget_cny']))
                if new_cap > old_cap:
                    st = self._load_state()
                    if st.get('last_status') == 'budget_exhausted' or st.get('budget_exhausted_snapshot'):
                        st['cooldown_until'] = ''
                        st['budget_backoff_streak'] = 0
                        st['budget_exhausted_snapshot'] = None
                        self._save_state(st)
            return {
                'ok': True,
                'settings': dict(self._settings),
                'settings_revision': next_rev,
                'updated': updates,
                'rejected': rejected,
                'persistence_path': self.settings_path(),
            }

    # ------------------------------------------------------------------ durable state
    def _load_state(self):
        raw = _load_json_dict(self._state_file())
        state = _empty_state()
        for key in state:
            if key not in raw:
                continue
            if key == 'totals' and isinstance(raw['totals'], dict):
                merged = dict(state['totals'])
                for tk in merged:
                    val = raw['totals'].get(tk)
                    if type(val) is int and val >= 0:
                        merged[tk] = val
                state['totals'] = merged
            elif isinstance(state[key], dict) and isinstance(raw[key], dict):
                state[key] = dict(raw[key])
            elif isinstance(state[key], list) and isinstance(raw[key], list):
                state[key] = list(raw[key])
            elif state[key] is None and (raw[key] is None or isinstance(raw[key], dict)):
                state[key] = dict(raw[key]) if isinstance(raw[key], dict) else None
            elif type(raw[key]) is type(state[key]):
                state[key] = raw[key]
        return state

    def _save_state(self, state, *, active_memory_ids=None, active_autonomy_ids=None, lock=True):
        # Bound auxiliary maps without evicting live active memory/autonomy fingerprints.
        for key, cap in (
            ('processed_batches', MAX_PROCESSED_BATCHES),
            ('processed_feedback_ids', MAX_PROCESSED_FEEDBACK),
            ('analyzed_feedback_ids', MAX_ANALYZED_FEEDBACK),
            ('reflection_operations', MAX_REFLECTION_OPERATIONS),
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

        # Never evict confirmed or vetoed experience candidates when bounding list size.
        exps = state.get('experience_candidates')
        if isinstance(exps, list) and len(exps) > MAX_EXPERIENCE_CANDIDATES:
            protected = [e for e in exps if isinstance(e, dict) and e.get('status') in ('confirmed', 'vetoed')]
            uncertain = [e for e in exps if isinstance(e, dict) and e.get('status') == 'uncertain']
            outdated = [e for e in exps if isinstance(e, dict) and e.get('status') == 'outdated']
            room = max(0, MAX_EXPERIENCE_CANDIDATES - len(protected))
            keep_unc = uncertain[-room:] if room > 0 else []
            rem = max(0, room - len(keep_unc))
            keep_out = outdated[-rem:] if rem > 0 else []
            state['experience_candidates'] = protected + keep_out + keep_unc

        ui_runs = state.get('recent_ui_runs')
        if isinstance(ui_runs, list) and len(ui_runs) > 16:
            state['recent_ui_runs'] = ui_runs[-16:]

        pend_cogs = state.get('pending_cognition_updates')
        if isinstance(pend_cogs, list) and len(pend_cogs) > MAX_PENDING_COGNITION:
            open_items = [p for p in pend_cogs if isinstance(p, dict) and p.get('status') == 'pending']
            closed_items = [p for p in pend_cogs if isinstance(p, dict) and p.get('status') != 'pending']
            room = max(0, MAX_PENDING_COGNITION - len(open_items))
            state['pending_cognition_updates'] = open_items + (closed_items[-room:] if room > 0 else [])

        if lock:
            with write_lock(self.store, self.cfg.id):
                self._write_state_locked(state)
        else:
            self._write_state_locked(state)

    def _write_state_locked(self, state):
        """Write state while preserving every newer veto/restore decision on disk."""
        disk = _load_json_dict(self._state_file())
        state = _merge_governance_state(state, disk)
        self.store.replace(self.state_path(), state)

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
            rec = {
                'run_id': str(in_flight.get('run_id') or uuid.uuid4().hex[:12]),
                'started_at': str(in_flight.get('started_at') or stamp),
                'finished_at': stamp,
                'trigger': str(in_flight.get('trigger') or 'scheduled'),
                'status': state['last_status'],
                'reason': state['last_reason'],
                'batch_key': str(in_flight.get('batch_key') or ''),
                'policy_version': POLICY_VERSION,
                'inputs': in_flight.get('inputs') or {},
                'results': {},
                'cost_cny': 0.0,
            }
            state.setdefault('recent_ui_runs', []).append(rec)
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
    def _read_db_memories(self):
        db = self._db_path()
        if db is None or not db.is_file():
            return [], {}, {}, {}
        uri = db.resolve().as_uri() + '?mode=ro'
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'memories' not in tables:
                return [], {}, {}, {}
            pending_deletes = set()
            if 'delete_requests' in tables:
                for dr in conn.execute("SELECT memory_id FROM delete_requests WHERE status='pending'"):
                    if dr[0]:
                        pending_deletes.add(str(dr[0]))

            locked_mems = set()
            if 'sidecar_state' in tables:
                for lr in conn.execute('SELECT memory_id FROM sidecar_state WHERE locked=1'):
                    if lr[0]:
                        locked_mems.add(str(lr[0]))

            rows = conn.execute(
                'SELECT id, title, body, body_sha256, created, last_active, '
                'type, bucket, importance, pinned, meaning, why_remembered '
                'FROM memories WHERE is_tombstone=0 AND is_deleted=0 '
                'ORDER BY created DESC, id DESC'
            ).fetchall()

            events_by_mem = {}
            stage_counts = {}
            if 'events' in tables:
                ev_cols = {r[1] for r in conn.execute('PRAGMA table_info(events)')}
                for er in conn.execute('SELECT * FROM events WHERE memory_id IS NOT NULL'):
                    rec = {'event_id': er['event_id'], 'memory_id': er['memory_id']}
                    for opt in ('title', 'story', 'first_at', 'last_at', 'updated_at', 'status'):
                        rec[opt] = er[opt] if opt in ev_cols else ''
                    events_by_mem[er['memory_id']] = rec
            if 'event_stages' in tables:
                for sr in conn.execute('SELECT event_id, COUNT(*) AS cnt FROM event_stages GROUP BY event_id'):
                    stage_counts[sr['event_id']] = int(sr['cnt'] or 0)

            activation_by_mem = {}
            if 'memory_activation' in tables:
                for ar in conn.execute(
                    'SELECT memory_id, delivery_count, distinct_days, last_delivery_at '
                    'FROM memory_activation'
                ):
                    activation_by_mem[ar['memory_id']] = dict(ar)

            # Collect verified user chat references attached to events/memories so S3 can verify them.
            user_chat_refs = {}
            if 'event_ledger' in tables:
                for lr in conn.execute(
                    "SELECT event_id, memory_id, payload_json FROM event_ledger "
                    "WHERE kind='stage-evidence' ORDER BY ledger_seq DESC LIMIT 1000"
                ):
                    try:
                        payload = json.loads(lr['payload_json'])
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(payload, dict):
                        continue
                    if payload.get('kind') == 'chat' and payload.get('role') == 'user':
                        cid = payload.get('message_id') or payload.get('id')
                        if isinstance(cid, str) and SOURCE_REF.fullmatch(f'chat:{cid}'):
                            ref = f'chat:{cid}'
                            if lr['memory_id']:
                                user_chat_refs.setdefault(lr['memory_id'], set()).add(ref)
                            if lr['event_id']:
                                user_chat_refs.setdefault('ev:' + lr['event_id'], set()).add(ref)
            if 'sources' in tables:
                for sr in conn.execute(
                    "SELECT memory_id, kind, ref FROM sources WHERE kind='chat' LIMIT 2000"
                ):
                    raw_ref = str(sr['ref'] or '').strip()
                    ref = raw_ref if raw_ref.startswith('chat:') else (f'chat:{raw_ref}' if raw_ref else '')
                    if ref and SOURCE_REF.fullmatch(ref):
                        user_chat_refs.setdefault(sr['memory_id'], set()).add(ref)

            relations_by_mem = {}
            if 'relations' in tables:
                for rr in conn.execute('SELECT memory_id, target_id FROM relations LIMIT 2000'):
                    relations_by_mem.setdefault(rr['memory_id'], set()).add(rr['target_id'])
                    relations_by_mem.setdefault(rr['target_id'], set()).add(rr['memory_id'])

            memories = []
            for row in rows:
                mid = row['id']
                if mid in pending_deletes:
                    continue
                if str(row['bucket'] or '') == 'archive' or str(row['type'] or '') == 'archived':
                    continue
                ev = events_by_mem.get(mid)
                if ev and ev.get('status') == 'closed':
                    continue   # a matter at rest (M3): neither new material nor a related anchor
                ev_id = ev['event_id'] if ev else ''
                sc = stage_counts.get(ev_id, 0) if ev_id else 0
                act = activation_by_mem.get(mid) or {}
                chat_refs = set(user_chat_refs.get(mid) or ())
                if ev_id:
                    chat_refs.update(user_chat_refs.get('ev:' + ev_id) or ())
                fp = _sha([
                    mid,
                    str(row['title'] or ''),
                    row['body_sha256'] or hashlib.sha256((row['body'] or '').encode('utf-8')).hexdigest()[:16],
                    str(row['meaning'] or ''),
                    str(row['why_remembered'] or ''),
                    int(row['importance'] or 5),
                    int(bool(row['pinned'])),
                    ev_id,
                    sc,
                    (ev.get('updated_at') or '') if ev else '',
                ])[:16]
                memories.append({
                    'id': mid,
                    'title': str(row['title'] or mid),
                    'body': str(row['body'] or ''),
                    'created': str(row['created'] or ''),
                    'last_active': str(row['last_active'] or ''),
                    'type': str(row['type'] or ''),
                    'bucket': str(row['bucket'] or ''),
                    'importance': int(row['importance'] or 5),
                    'pinned': bool(row['pinned']),
                    'locked': mid in locked_mems,
                    'meaning': str(row['meaning'] or ''),
                    'why_remembered': str(row['why_remembered'] or ''),
                    'event_id': ev_id,
                    'event_title': str(ev.get('title') or '') if ev else '',
                    'event_story': str(ev.get('story') or '') if ev else '',
                    'stage_count': sc,
                    'deliveries': int(act.get('delivery_count') or 0),
                    'distinct_days': int(act.get('distinct_days') or 0),
                    'chat_refs': sorted(chat_refs)[:6],
                    'fingerprint': fp,
                })
            return memories, events_by_mem, relations_by_mem, activation_by_mem
        finally:
            conn.close()

    def _read_autonomy_experiences(self):
        """Read autonomy history, admitting valid runs while excluding withdrawn or explicitly rejected rows."""
        stats = {'audited_clean': 0, 'excluded_unclean': 0, 'excluded_unaudited': 0}
        try:
            rows = self.store.read(f'{self.cfg.id}/autonomy.jsonl')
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
            tools = [
                {'tool': str(t.get('tool') or ''), 'path': str(t.get('path') or '')[:80], 'state': str(t.get('state') or '')}
                for t in (row.get('tools') or [])[:6] if isinstance(t, dict)
            ]
            ok_tools = [t for t in tools if t['state'] == '成功']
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
            'relationship_items': [],
            'ongoing_items': [],
            'vetoed_count': 0,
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
            snap['section_capacity'][section] = {
                'remaining_bytes': int(item.get('remaining_bytes') or 0),
                'degraded': bool(item.get('degraded')),
            }
        snap['section_capacity']['relationship'] = {
            'remaining_bytes': int(rel.get('remaining_bytes') or 0),
            'degraded': bool(rel.get('degraded')),
        }
        snap['relationship_items'] = [
            {
                'id': str(it.get('id') or ''),
                'text': str(it.get('text') or ''),
                'status': str(it.get('status') or ''),
                'source': str(it.get('source') or ''),
                'locked': bool(it.get('locked')),
                'sources': list(it.get('sources') or []),
            }
            for it in (rel.get('items') or [])
            if isinstance(it, dict) and it.get('status') != 'outdated'
        ]
        snap['vetoed_count'] = len(rel.get('vetoed') or [])
        ongoing = (status.get('ongoing') or {}).get('items') or []
        snap['ongoing_items'] = [
            {'id': str(it.get('id') or ''), 'text': str(it.get('text') or ''), 'status': str(it.get('status') or '')}
            for it in ongoing
            if isinstance(it, dict) and it.get('status') in ('active', 'uncertain')
        ]
        return snap

    def select_batch(self, state, values):
        """Incrementally select high-value new experiences + relevant historical anchors."""
        memories, _, relations_by_mem, _ = self._read_db_memories()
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

        # Build relevance set to select historical anchors that connect to the new batch.
        new_tokens = set()
        linked_ids = set()
        for mem in chosen_new:
            new_tokens.update(_lexical_tokens(mem['title'] + ' ' + mem['body'][:240] + ' ' + mem['why_remembered']))
            linked_ids.update(relations_by_mem.get(mem['id']) or ())
        for auto in chosen_auto:
            new_tokens.update(_lexical_tokens(auto['decision'] + ' ' + auto['focus']))

        def anchor_score(mem):
            score = 0.0
            if mem['id'] in linked_ids:
                score += 10.0
            toks = _lexical_tokens(mem['title'] + ' ' + mem['body'][:200] + ' ' + mem['why_remembered'])
            overlap = len(toks & new_tokens)
            score += min(8.0, float(overlap) * 1.2)
            if mem['importance'] >= 7 or mem['pinned']:
                score += 2.0
            return score

        old_scored = [(anchor_score(m), m) for m in old_mems]
        old_scored = [pair for pair in old_scored if pair[0] >= 2.0]
        old_scored.sort(key=lambda pair: (-pair[0], -pair[1]['importance'], pair[1]['id']))
        chosen_anchors = [m for _, m in old_scored[:int(values['max_anchor_memories'])]]

        existing = self._existing_cognition_snapshot()
        active_exps = [
            {
                'id': e.get('id'),
                'kind': e.get('kind'),
                'experience_type': e.get('experience_type', 'unknown_legacy'),
                'domain': e.get('domain', ''),
                'trigger_condition': e.get('trigger_condition'),
                'guidance': e.get('guidance'),
                'exceptions': list(e.get('exceptions') or []),
                'status': e.get('status'),
                'verification': dict(e.get('verification') or {}) if isinstance(e.get('verification'), dict) else {},
            }
            for e in (state.get('experience_candidates') or [])
            if isinstance(e, dict) and e.get('status') in ('confirmed', 'uncertain')
        ][:20]

        # P7-S3: gather unsettled feedback events (after reconciling orphaned pending deliveries),
        # objective tool summaries, and ongoing commitments for closed-loop evolution.
        feedback_items = []
        actionable_feedback = 0
        if self.feedback_ledger is not None and self._p7_settings().get('enabled'):
            try:
                self.feedback_ledger.reconcile_pending_deliveries()
                analyzed_fb = state.get('analyzed_feedback_ids') or {}
                for fb in self.feedback_ledger.read_active_rows():
                    fid = str(fb.get('event_id') or '')
                    if not fid or fid in analyzed_fb:
                        continue
                    ev_type = str(fb.get('event_type') or '')
                    if ev_type not in ('reflection', 'trial_outcome', 'commitment_outcome', 'user_decision',
                                       'tool_outcome', 'autonomy_outcome'):
                        continue
                    if ev_type in ('tool_outcome', 'autonomy_outcome') and fb.get('outcome') not in ('positive', 'negative'):
                        continue
                    feedback_items.append(fb)
                    actionable_feedback += 1
            except Exception:
                feedback_items = []
        # Split the bounded batch between both ends: new Lan decisions are prompt, while the
        # oldest backlog is guaranteed to drain instead of being starved by continuous arrivals.
        if len(feedback_items) > FEEDBACK_SELECTION_MAX:
            feedback_items = _fair_feedback_slice(feedback_items, FEEDBACK_SELECTION_MAX)
        if not self._p7_settings().get('enabled'):
            actionable_feedback = 0
            feedback_items = []

        batch_key = _sha([
            [(m['id'], m['fingerprint']) for m in chosen_new],
            [(a['started_at'], a['fingerprint']) for a in chosen_auto],
            [str(fb.get('event_id') or '') for fb in feedback_items],
            _sha([existing['facts'], existing['growth'], [r['text'] for r in existing['relationship_items']]])[:12],
        ])[:24]

        # Build exact verified reference universe for anti-hallucination grounding.
        batch_refs = set()
        mem_by_id = {}
        auto_by_id = {}
        for mem in (*chosen_new, *chosen_anchors):
            mem_by_id[mem['id']] = mem
            batch_refs.add('memory:' + mem['id'])
            if mem['event_id']:
                batch_refs.add('event:' + mem['event_id'])
            for cref in mem['chat_refs']:
                batch_refs.add(cref)
        for auto in chosen_auto:
            auto_by_id[auto['id']] = auto
            batch_refs.add(auto['id'])
        for ongoing in existing.get('ongoing_items') or ():
            oid = str(ongoing.get('id') or '').strip()
            if oid:
                batch_refs.add('ongoing:' + oid)
        for fb in feedback_items:
            ref = str(fb.get('evidence_ref') or '').strip()
            if ref and VALID_EVIDENCE_REF_RE.fullmatch(ref):
                batch_refs.add(ref)
            for extra_ref in fb.get('evidence_refs') or ():
                if isinstance(extra_ref, str) and VALID_EVIDENCE_REF_RE.fullmatch(extra_ref):
                    batch_refs.add(extra_ref)

        return {
            'batch_key': batch_key,
            'new_memories': chosen_new,
            'anchor_memories': chosen_anchors,
            'autonomy_items': chosen_auto,
            'feedback_items': feedback_items,
            'existing_cognition': existing,
            'existing_experiences': active_exps,
            'batch_refs': batch_refs,
            'mem_by_id': mem_by_id,
            'auto_by_id': auto_by_id,
            'new_count': len(chosen_new) + len(chosen_auto) + actionable_feedback,
            'autonomy_audit_stats': auto_audit_stats,
            'active_memory_ids': [m['id'] for m in memories],
            'active_autonomy_ids': [a['started_at'] for a in auto_rows],
            'trimmed_new_count': 0,
            'trimmed_auto_count': 0,
        }

    # ------------------------------------------------------------------ step 2: model analysis
    def _build_payload(self, batch, *, excerpt_chars=260, anchor_limit=None, new_limit=None,
                       auto_limit=None, feedback_limit=None):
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
                'excerpt': _clip(m['event_story'] or m['body'], excerpt_chars),
            }
            if m['why_remembered']:
                item['why_remembered'] = _clip(m['why_remembered'], 120)
            if m['meaning']:
                item['meaning'] = _clip(m['meaning'], 120)
            if m['event_id']:
                item['event_ref'] = 'event:' + m['event_id']
                item['stage_count'] = m['stage_count']
            if m['chat_refs']:
                item['user_chat_refs'] = m['chat_refs']
            return item

        existing = batch['existing_cognition']
        new_slice = batch['new_memories'][:new_limit] if new_limit is not None else batch['new_memories']
        anchor_slice = batch['anchor_memories'][:anchor_limit] if anchor_limit is not None else batch['anchor_memories']
        auto_slice = batch['autonomy_items'][:auto_limit] if auto_limit is not None else batch['autonomy_items']
        feedback_pool = [fb for fb in (batch.get('feedback_items') or ())
                         if fb.get('event_type') != 'delivery_sent']
        feedback_slice = _fair_feedback_slice(feedback_pool, feedback_limit)
        return {
            'as_of': self._now(),
            'existing_cognition': {
                # A revision must quote an exact existing paragraph; clipping the section here
                # would hide the tail of a full/degraded section and make precise revisions
                # impossible. Section budgets (facts 1800 B, growth 2000 B) already bound these.
                'facts': existing['facts'],
                'growth': existing['growth'],
                'section_capacity': existing.get('section_capacity') or {},
                'relationship': [
                    {
                        'id': r['id'], 'text': _clip(r['text'], 200), 'status': r['status'],
                        'source': r['source'], 'locked': r['locked'],
                    }
                    for r in existing['relationship_items'][:16]
                ],
                'ongoing': [
                    {'id': o['id'], 'text': _clip(o['text'], 140), 'status': o['status']}
                    for o in existing['ongoing_items'][:10]
                ],
            },
            'existing_experience_candidates': batch['existing_experiences'][:12],
            'new_experiences': [pack_mem(m) for m in new_slice],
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
            'experience_feedback': [
                {key: value for key, value in {
                    'event_type': fb.get('event_type'),
                    'exp_id': fb.get('exp_id'),
                    'outcome': fb.get('outcome', ''),
                    'stance': fb.get('stance', ''),
                    'basis': _clip(fb.get('basis', ''), 160),
                    'suggested_exception': _clip(fb.get('suggested_exception', ''), 120),
                    'suggested_guidance': _clip(fb.get('suggested_guidance', ''), 200),
                    'evidence_tier': fb.get('evidence_tier', ''),
                    'evidence_ref': fb.get('evidence_ref', ''),
                    'evidence_refs': list(fb.get('evidence_refs') or [])[:4],
                    'trial_id': fb.get('trial_id', ''),
                    'tool': fb.get('tool', ''),
                    'state': fb.get('state', ''),
                }.items() if value not in ('', [], None)}
                for fb in feedback_slice
            ],
        }

    @staticmethod
    def _build_sent_batch(batch, cur_new, cur_anc, cur_auto, cur_feedback=None):
        """Rebuild exact batch metadata matching the trimmed subset actually sent to the model."""
        sent_new = list(batch['new_memories'][:cur_new])
        sent_anc = list(batch['anchor_memories'][:cur_anc])
        sent_auto = list(batch['autonomy_items'][:cur_auto])
        feedback_pool = [fb for fb in (batch.get('feedback_items') or ())
                         if fb.get('event_type') != 'delivery_sent']
        sent_fb = _fair_feedback_slice(feedback_pool, cur_feedback)
        existing = batch['existing_cognition']
        batch_refs = set()
        mem_by_id = {}
        auto_by_id = {}
        for mem in (*sent_new, *sent_anc):
            mem_by_id[mem['id']] = mem
            batch_refs.add('memory:' + mem['id'])
            if mem['event_id']:
                batch_refs.add('event:' + mem['event_id'])
            for cref in mem['chat_refs']:
                batch_refs.add(cref)
        for auto in sent_auto:
            auto_by_id[auto['id']] = auto
            batch_refs.add(auto['id'])
        for ongoing in existing.get('ongoing_items') or ():
            oid = str(ongoing.get('id') or '').strip()
            if oid:
                batch_refs.add('ongoing:' + oid)
        for fb in sent_fb:
            # Reflection refs are model-supplied and only format-checked. A `chat:` ref may name a
            # nonexistent or assistant turn, so it must never grant "user source" grounding here.
            refs = [str(fb.get('evidence_ref') or '').strip()]
            refs.extend(item for item in (fb.get('evidence_refs') or ()) if isinstance(item, str))
            for ref in refs:
                if ref and not ref.startswith('chat:') and VALID_EVIDENCE_REF_RE.fullmatch(ref):
                    batch_refs.add(ref)
        batch_key = _sha([
            [(m['id'], m['fingerprint']) for m in sent_new],
            [(a['started_at'], a['fingerprint']) for a in sent_auto],
            [str(fb.get('event_id') or '') for fb in sent_fb],
            _sha([existing['facts'], existing['growth'], [r['text'] for r in existing['relationship_items']]])[:12],
        ])[:24]
        return {
            **batch,
            'batch_key': batch_key,
            'new_memories': sent_new,
            'anchor_memories': sent_anc,
            'autonomy_items': sent_auto,
            'feedback_items': sent_fb,
            'batch_refs': batch_refs,
            'mem_by_id': mem_by_id,
            'auto_by_id': auto_by_id,
            'new_count': len(sent_new) + len(sent_auto),
            'trimmed_new_count': len(batch['new_memories']) - len(sent_new),
            'trimmed_auto_count': len(batch['autonomy_items']) - len(sent_auto),
            'selected_feedback_count': len(feedback_pool),
            'trimmed_feedback_count': len(feedback_pool) - len(sent_fb),
        }

    def _fit_messages(self, system, batch, max_bytes):
        """Adaptively bound payload size (UTF-8 bytes) and return the exact sent subset."""
        from veil.core.veil_agent import request_byte_size

        new_n = len(batch['new_memories'])
        anc_n = len(batch['anchor_memories'])
        auto_n = len(batch['autonomy_items'])
        feedback_n = len(batch.get('feedback_items') or [])
        for excerpt_chars in (260, 180, 120):
            cur_new, cur_anc, cur_auto, cur_feedback = new_n, anc_n, auto_n, feedback_n
            for _ in range(16):
                payload = self._build_payload(
                    batch, excerpt_chars=excerpt_chars,
                    new_limit=cur_new, anchor_limit=cur_anc, auto_limit=cur_auto,
                    feedback_limit=cur_feedback,
                )
                if _contains_secret(payload, system):
                    return None, 0, 'sensitive_payload', None
                body = json.dumps(payload, ensure_ascii=False, allow_nan=False)
                messages = [
                    {'role': 'system', 'content': system},
                    {'role': 'user', 'content': body},
                ]
                size = request_byte_size(messages)
                if size <= max_bytes:
                    sent_batch = self._build_sent_batch(batch, cur_new, cur_anc, cur_auto, cur_feedback)
                    return messages, size, '', sent_batch
                if cur_anc > 0:
                    cur_anc = max(0, cur_anc - 2)
                elif cur_auto > 1:
                    cur_auto = max(1, cur_auto - 2)
                elif cur_new > 1:
                    cur_new = max(1, cur_new - 2)
                elif cur_auto > 0 and cur_new > 0:
                    cur_auto = 0
                elif cur_new > 0 and cur_feedback > 0:
                    cur_new = 0
                elif cur_feedback > 1:
                    cur_feedback = max(1, cur_feedback // 2)
                else:
                    break
        return None, 0, 'payload_too_large', None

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

    def _call_model(self, batch, cap, timeout, stopped, *, state):
        from veil.core.veil_agent import RequestNotSent

        if self.model is None or getattr(self.cfg, 'provider', {}).get('missing'):
            return {'ok': False, 'status': 'failed', 'reason': 'model_unavailable', 'dispatched': False, 'sent_batch': batch}

        system = prompts.text(PROMPT_ID)
        provider = dict(self.cfg.provider)
        out_tokens = MAX_OUTPUT_TOKENS
        max_bytes = min(provider['max_input_tokens'], MAX_INPUT_TOKENS)
        in_rate = Decimal(str(provider.get('input_cny_per_million', 0) or 0))
        out_rate = Decimal(str(provider.get('output_cny_per_million', 0) or 0))
        if cap > 0 and in_rate > 0:
            out_reserve = Decimal(out_tokens) * out_rate / Decimal(1_000_000)
            avail_in = cap - out_reserve
            if avail_in > 0:
                affordable_bytes = int((avail_in * Decimal(1_000_000)) / in_rate)
                if affordable_bytes >= 4_000:
                    max_bytes = min(max_bytes, affordable_bytes)
        messages, input_bytes, fit_err, sent_batch = self._fit_messages(system, batch, max_bytes)
        if fit_err or sent_batch is None:
            return {'ok': False, 'status': 'failed', 'reason': fit_err or 'payload_too_large', 'dispatched': False, 'sent_batch': batch}
        request_cfg = replace(
            self.cfg,
            provider=provider,
            max_output_tokens=out_tokens,
        )
        if stopped():
            return {'ok': False, 'status': 'skipped', 'reason': 'stopped', 'dispatched': False, 'sent_batch': sent_batch}
        try:
            try:
                reservation = self.budget.reserve(
                    request_cfg, messages=messages, category=COST_CATEGORY,
                    accounting=COST_ACCOUNTING, category_daily=cap,
                )
            except TypeError:
                reservation = self.budget.reserve(
                    request_cfg, category=COST_CATEGORY,
                    accounting=COST_ACCOUNTING, category_daily=cap,
                )
        except BudgetExceeded:
            return {'ok': False, 'status': 'budget_exhausted', 'reason': 'budget_exhausted', 'dispatched': False, 'sent_batch': sent_batch}
        except UserError:
            return {'ok': False, 'status': 'failed', 'reason': 'ledger_unavailable', 'dispatched': False, 'sent_batch': sent_batch}

        request_id, reserved_amount = reservation
        marked = False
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
            self.budget.mark_dispatched(request_id)
            marked = True
        finally:
            if not marked:
                self.budget.release_not_sent(request_id)

        def retain_upper(reason):
            try:
                self.budget.settle_estimate(reservation, accounting=COST_ACCOUNTING + '-unknown-usage')
            except Exception as exc:
                logging.getLogger(__name__).warning('consolidation cost settlement failed (%s)', type(exc).__name__)
            return {
                'ok': False, 'status': 'failed', 'reason': reason,
                'dispatched': True, 'sent_batch': sent_batch,
                'cost_cny': float(reserved_amount),
            }

        def format_upstream_error(prefix, exc):
            err_type = type(exc).__name__
            try:
                from veil.system.diagnostics import _redact
                detail = _redact(str(exc or '')).strip()
            except Exception:
                detail = ''
            if detail and detail != err_type:
                return f'{prefix}: {err_type}: {detail}'[:240]
            return f'{prefix}: {err_type}'

        start = time.monotonic()
        try:
            output, prompt_tok, completion_tok, cached_tok, stop_reason = self.model(
                messages, json_output=True, max_tokens=request_cfg.max_output_tokens,
                thinking='disabled', detail=True, request_timeout=timeout,
            )
        except RequestNotSent:
            self.budget.release_not_sent(request_id)
            return {
                'ok': False, 'status': 'failed', 'reason': 'request_not_sent',
                'dispatched': False, 'sent_batch': sent_batch, 'cost_cny': 0.0,
            }
        except (TimeoutError, APITimeoutError) as exc:
            return retain_upper(format_upstream_error('timeout', exc))
        except Exception as exc:
            return retain_upper(format_upstream_error('provider_error', exc))

        late = time.monotonic() - start > timeout
        cached_val, cache_status = self._normalize_cache_usage(cached_tok)
        try:
            settled_ok = self.budget.settle(
                request_id, request_cfg, prompt_tok, completion_tok, cached_tok,
                input_bytes=input_bytes, category=COST_CATEGORY, accounting=COST_ACCOUNTING,
            )
            if settled_ok is False:
                return {
                    'ok': False, 'status': 'failed', 'reason': 'settlement_conflict',
                    'dispatched': True, 'sent_batch': sent_batch,
                    'cost_cny': float(reserved_amount),
                    'prompt_tokens': prompt_tok, 'completion_tokens': completion_tok,
                    'cached_tokens': cached_val, 'cache_status': cache_status,
                }
            cached_count = cached_val if isinstance(cached_val, int) else 0
            p = request_cfg.provider
            if p.get('cny_per_call'):
                settled_dec = Decimal(str(p['cny_per_call']))
            else:
                settled_dec = (
                    Decimal(max(0, prompt_tok - cached_count)) * Decimal(str(p['input_cny_per_million']))
                    + Decimal(cached_count) * Decimal(str(p['cached_input_cny_per_million']))
                    + Decimal(completion_tok) * Decimal(str(p['output_cny_per_million']))
                ) / Decimal(1_000_000)
            cost_val = float(settled_dec)
        except UserError:
            return retain_upper('invalid_usage')
        if late or stopped():
            return {
                'ok': False, 'status': 'failed',
                'reason': 'timeout' if late else 'stopped',
                'dispatched': True, 'sent_batch': sent_batch,
                'cost_cny': cost_val,
                'prompt_tokens': prompt_tok, 'completion_tokens': completion_tok,
                'cached_tokens': cached_val, 'cache_status': cache_status,
            }
        if stop_reason != 'stop':
            return {
                'ok': False, 'status': 'failed', 'reason': 'invalid_response',
                'stop_reason': str(stop_reason), 'dispatched': True, 'sent_batch': sent_batch,
                'cost_cny': cost_val,
                'prompt_tokens': prompt_tok, 'completion_tokens': completion_tok,
                'cached_tokens': cached_val, 'cache_status': cache_status,
            }
        try:
            parsed = parse_consolidation_output(output)
        except (ValueError, RecursionError):
            return {
                'ok': False, 'status': 'failed', 'reason': 'invalid_response',
                'dispatched': True, 'sent_batch': sent_batch,
                'cost_cny': cost_val,
                'prompt_tokens': prompt_tok, 'completion_tokens': completion_tok,
                'cached_tokens': cached_val, 'cache_status': cache_status,
            }
        return {
            'ok': True,
            'parsed': parsed,
            'dispatched': True,
            'sent_batch': sent_batch,
            'cost_cny': cost_val,
            'prompt_tokens': prompt_tok,
            'completion_tokens': completion_tok,
            'cached_tokens': cached_val,
            'cache_status': cache_status,
        }

    # ------------------------------------------------------------------ step 3: governance & collaboration
    @staticmethod
    def _is_novel_text(candidate_text, existing_texts):
        norm = _norm_text(candidate_text)
        if not norm:
            return False
        for old in existing_texts:
            if not old:
                continue
            if _norm_text(old) == norm:
                return False
        return True

    def _expand_s3_sources(self, refs, mem_by_id, *, section='relationship'):
        """Keep only verifiable S3 SOURCE_REF pointers (chat/event/memory), never forge autonomy as user chat.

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

    def _build_s6_1_evidence(self, memory_id, refs, mem_by_id, existing_rel):
        """Construct strictly verified S6-1 MemoryWeights evidence entries tied to memory_id."""
        mem = mem_by_id.get(memory_id)
        if not mem:
            return []
        ev_list = []
        seen = set()

        def add(kind, ref, detail):
            key = (kind, ref)
            if key in seen or not ref:
                return
            seen.add(key)
            ev_list.append({'kind': kind, 'ref': ref, 'detail': _clip(detail, 120)})

        if mem['event_id']:
            add('event', mem['event_id'], f"关联事件「{mem['event_title'] or mem['event_id']}」")
        add('memory', memory_id, f"巩固经历「{mem['title']}」")
        # Include any confirmed relationship item referencing this memory or its event.
        target_refs = {f'memory:{memory_id}'}
        if mem['event_id']:
            target_refs.add(f"event:{mem['event_id']}")
        for rel in existing_rel:
            if rel.get('status') == 'confirmed' and set(rel.get('sources') or ()) & target_refs:
                add('relationship', rel['id'], f"关系认知「{_clip(rel['text'], 60)}」引用")
        # Check delivery receipts if activation exists.
        if mem['deliveries'] > 0:
            db = self._db_path()
            if db is not None and db.is_file():
                try:
                    conn = sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True, timeout=3.0)
                    row = conn.execute(
                        'SELECT request_id FROM memory_delivery_receipts WHERE memory_id=? '
                        'ORDER BY rowid DESC LIMIT 1', (memory_id,)
                    ).fetchone()
                    conn.close()
                    if row and row[0]:
                        add('delivery', str(row[0]), f"实际送达 {mem['deliveries']} 次")
                except sqlite3.Error:
                    pass
        return ev_list[:8]

    # ------------------------------------------------------------------ P7-S3 L1-L4 evidence & promotion
    def _p7_settings(self):
        from veil.brain.experience_provider import load_persisted as load_p7_persisted, settings_from as p7_settings_from
        if self.store is None:
            return p7_settings_from({})
        return p7_settings_from(load_p7_persisted(self.store, self.cfg.id))

    @staticmethod
    def _experience_key(exp):
        return _sha([
            str(exp.get('kind') or ''),
            _norm_text(exp.get('trigger_condition', '')),
            _norm_text(exp.get('guidance', '')),
        ])[:16]

    def _classify_experience_evidence(self, refs, mem_by_id, auto_by_id, feedback_items=(), claim_text=''):
        """Programmatically verify evidence refs into L1/L2/L3/L4 tiers; never trust model self-labels."""
        from veil.brain.experience_provider import EvidenceValidator
        validator = EvidenceValidator(self.cfg, self.store, memory=self.memory, profile=self.profile)
        l1_refs = []
        l2_tool_runs = {}
        l2_tool_failures = 0
        l2_commitment_refs = []
        l3_refs = []
        evidence_items = []
        seen_ev = set()

        def add_ev(ref_id, text):
            cleaned = _clip(_strip_injection_lines(text), 400)
            if cleaned and ref_id not in seen_ev:
                seen_ev.add(ref_id)
                evidence_items.append({'id': ref_id, 'text': cleaned})

        fb_by_ref = {}
        for fb in feedback_items or ():
            if not isinstance(fb, dict):
                continue
            ref = str(fb.get('evidence_ref') or '').strip()
            if ref:
                fb_by_ref.setdefault(ref, []).append(fb)
            for extra in fb.get('evidence_refs') or ():
                if isinstance(extra, str) and extra:
                    fb_by_ref.setdefault(extra, []).append(fb)

        for ref in refs or ():
            if not isinstance(ref, str) or ':' not in ref:
                continue
            info = validator.inspect_ref_tier(ref, claim_text=claim_text)
            kind, ref_id = ref.split(':', 1)
            if info['state'] == 'valid':
                tier = info['tier']
                add_ev(ref, info.get('text', ''))
                if tier == 'L1_user_feedback':
                    l1_refs.append(ref)
                elif tier == 'L2_objective_action':
                    obj_kind = info.get('objective_kind', '')
                    if obj_kind == 'commitment':
                        l2_commitment_refs.append(ref)
                    else:
                        run_key = str(info.get('run_key') or ref)
                        if info.get('tool_state') and info['tool_state'] != '成功':
                            l2_tool_failures += 1
                        elif info.get('failed_tools'):
                            l2_tool_failures += len(info['failed_tools'])
                        else:
                            l2_tool_runs.setdefault(run_key, info.get('text') or ref)
                elif tier == 'L3_autonomy_reflection':
                    l3_refs.append(ref)
                continue

            if info['state'] == 'invalid':
                continue
            # Batch fallback only when the validator was temporarily unavailable and the item
            # came from the verified consolidation batch itself.
            # (e.g., in-memory DB/autonomy or freshly recorded objective feedback).
            if kind == 'memory' and ref_id in mem_by_id:
                mem = mem_by_id[ref_id]
                add_ev(ref, f"{mem.get('title', '')} {mem.get('event_story') or mem.get('body', '')}")
                if mem.get('chat_refs'):
                    l1_refs.append(ref)
            elif kind == 'event':
                mem = next((m for m in mem_by_id.values() if m.get('event_id') == ref_id), None)
                if mem:
                    add_ev(ref, f"{mem.get('title', '')} {mem.get('event_story') or mem.get('body', '')}")
                    if mem.get('chat_refs'):
                        l1_refs.append(ref)
            elif kind == 'autonomy' and ref in auto_by_id:
                auto = auto_by_id[ref]
                add_ev(ref, f"autonomy={ref_id} result={auto.get('result', '')} {auto.get('decision', '')} ok_tools={auto.get('ok_tools', [])}")
                if auto.get('ok_tools'):
                    l2_tool_runs.setdefault(ref, str(auto.get('decision') or ref))
                else:
                    l3_refs.append(ref)
            elif ref in fb_by_ref:
                for fb in fb_by_ref[ref]:
                    fb_tier = str(fb.get('evidence_tier') or '')
                    if fb_tier == 'L1_user_feedback' and fb.get('outcome') == 'positive':
                        l1_refs.append(ref)
                        add_ev(ref, f"user_feedback {fb.get('note') or fb.get('detail') or ref}")
                    elif fb_tier == 'L2_objective_action':
                        if fb.get('event_type') == 'commitment_outcome':
                            l2_commitment_refs.append(ref)
                            add_ev(ref, f"commitment {fb.get('status', '')} {fb.get('text', '')}")
                        elif fb.get('outcome') == 'negative':
                            l2_tool_failures += 1
                            add_ev(ref, f"tool_failed {fb.get('tool', '')} {fb.get('state', '')}")
                        elif fb.get('outcome') == 'positive':
                            rk = str(fb.get('run_key') or fb.get('autonomy_run_id') or fb.get('session_key') or fb.get('request_id') or ref)
                            l2_tool_runs.setdefault(rk, f"tool={fb.get('tool', '')} state={fb.get('state', '')}")
                            add_ev(ref, f"tool={fb.get('tool', '')} state={fb.get('state', '')} {fb.get('detail', '')}")

        if l1_refs:
            top_tier = 'L1_user_feedback'
        elif l2_tool_runs or l2_commitment_refs or l2_tool_failures > 0:
            top_tier = 'L2_objective_action'
        elif l3_refs:
            top_tier = 'L3_autonomy_reflection'
        else:
            top_tier = 'L4_self_eval'

        return {
            'tier': top_tier,
            'l1_refs': l1_refs,
            'l2_tool_runs': l2_tool_runs,
            'l2_tool_failures': l2_tool_failures,
            'l2_commitment_refs': l2_commitment_refs,
            'l3_refs': l3_refs,
            'evidence_items': evidence_items[:8],
        }

    def _settle_feedback_into_state(self, state):
        """Project delivered experience feedback without changing semantic eligibility tiers."""
        if self.feedback_ledger is None:
            return {'settled': 0, 'demoted': [], 'graduated': []}
        rows = self.feedback_ledger.read_active_rows()
        if not rows:
            return {'settled': 0, 'demoted': [], 'graduated': []}
        processed = state.setdefault('processed_feedback_ids', {})
        exp_list = state.setdefault('experience_candidates', [])
        by_id = {e.get('id'): e for e in exp_list if isinstance(e, dict) and e.get('id')}
        settled = 0
        demoted = []
        now_stamp = self._now()

        # First pass: apply every unprocessed event exactly once to observable verification counters.
        for fb in rows:
            fid = str(fb.get('event_id') or '')
            if not fid or fid in processed:
                continue
            ev_type = str(fb.get('event_type') or '')
            if ev_type in ('pending_delivery', 'delivery_cancelled', 'trial_started', 'trial_delivered', 'trial_cancelled'):
                continue
            exp_id = str(fb.get('exp_id') or '')
            target = by_id.get(exp_id)
            processed[fid] = now_stamp
            settled += 1
            if target is None:
                continue
            ver = target.get('verification')
            if not isinstance(ver, dict):
                ver = _normalise_experience(target)['verification']
                target['verification'] = ver
            at = str(fb.get('at') or now_stamp)
            if ev_type == 'delivery_sent':
                ver['exposed_count'] = int(ver.get('exposed_count') or 0) + 1
                if _stamp_after(at, ver.get('last_exposed_at')):
                    ver['last_exposed_at'] = at
            elif ev_type == 'reflection':
                stance = str(fb.get('stance') or '')
                if stance == 'rebut':
                    ver['explicit_rebutted_count'] = int(ver.get('explicit_rebutted_count') or 0) + 1
                elif stance == 'suspend':
                    ver['explicit_suspended_count'] = int(ver.get('explicit_suspended_count') or 0) + 1
                    base_dt = _parse_dt(at) or _parse_dt(now_stamp)
                    if base_dt is not None:
                        until = (base_dt + timedelta(hours=24)).isoformat(timespec='seconds')
                        if _stamp_after(until, ver.get('suspension_until')):
                            ver['suspension_until'] = until
            elif ev_type in ('tool_outcome', 'commitment_outcome', 'autonomy_outcome', 'trial_outcome', 'user_decision'):
                outcome = str(fb.get('outcome') or '')
                if outcome == 'positive':
                    ver['positive_outcomes'] = int(ver.get('positive_outcomes') or 0) + 1
                    ver['consecutive_negatives'] = 0
                    if _stamp_after(at, ver.get('last_verified_at')):
                        ver['last_verified_at'] = at
                elif outcome == 'negative':
                    ver['negative_outcomes'] = int(ver.get('negative_outcomes') or 0) + 1
                    ver['consecutive_negatives'] = int(ver.get('consecutive_negatives') or 0) + 1
                    if ver['consecutive_negatives'] >= 2:
                        ver['review_flag'] = True

        # Counters are ledger projections, not mergeable snapshots. Recompute them so concurrent
        # settlements cannot consume two event IDs while retaining only one process's increment.
        outcome_types = {'tool_outcome', 'commitment_outcome', 'autonomy_outcome', 'trial_outcome', 'user_decision'}
        for exp_id, target in by_id.items():
            relevant = [row for row in rows if str(row.get('exp_id') or '') == exp_id]
            if not relevant:
                continue
            ver = target.setdefault('verification', {})
            sent = [row for row in relevant if row.get('event_type') == 'delivery_sent']
            rebut = [row for row in relevant if row.get('event_type') == 'reflection' and row.get('stance') == 'rebut']
            suspended = [row for row in relevant if row.get('event_type') == 'reflection' and row.get('stance') == 'suspend']
            outcomes = [row for row in relevant if row.get('event_type') in outcome_types
                        and row.get('outcome') in ('positive', 'negative')]
            ver['exposed_count'] = len(sent)
            ver['explicit_rebutted_count'] = len(rebut)
            ver['explicit_suspended_count'] = len(suspended)
            ver['positive_outcomes'] = sum(row.get('outcome') == 'positive' for row in outcomes)
            ver['negative_outcomes'] = sum(row.get('outcome') == 'negative' for row in outcomes)
            consecutive = 0
            for row in outcomes:
                consecutive = consecutive + 1 if row.get('outcome') == 'negative' else 0
            ver['consecutive_negatives'] = consecutive
            if sent:
                ver['last_exposed_at'] = str(sent[-1].get('at') or '')
            positives = [row for row in outcomes if row.get('outcome') == 'positive']
            if positives:
                ver['last_verified_at'] = str(positives[-1].get('at') or '')
            ver['projection_at'] = now_stamp
            try:
                ver['projection_seq'] = int(ver.get('projection_seq') or 0) + 1
            except (TypeError, ValueError):
                ver['projection_seq'] = 1
            if consecutive >= 2:
                ver['review_flag'] = True

        return {'settled': settled, 'demoted': list(dict.fromkeys(demoted)), 'graduated': []}

    def sync_feedback_stats(self, *, reconcile=True, active_request_ids=(), force_stale=False,
                            force_save=False):
        """Reconcile pending deliveries and apply unsettled feedback events atomically to state."""
        from veil.brain.experience_provider import P7_PAUSED
        if P7_PAUSED or self.feedback_ledger is None:
            return {'settled': 0, 'demoted': [], 'graduated': []}
        if reconcile:
            self.feedback_ledger.reconcile_pending_deliveries(
                active_request_ids=active_request_ids, force_stale=force_stale,
            )
        with self.mutex:
            state = self._load_state()
            result = self._settle_feedback_into_state(state)
            if force_save or result['settled'] or result['graduated'] or result['demoted']:
                self._save_state(state)
        return result

    def _apply_outputs(self, parsed, batch, state, values, run_id):
        batch_refs = batch['batch_refs']
        mem_by_id = batch['mem_by_id']
        auto_by_id = batch.get('auto_by_id') or {}
        feedback_items = batch.get('feedback_items') or ()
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
            'experience_candidates': [],
            'event_moves': [],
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

        # 1. Cognition updates -> S3 LearnedContext.submit_candidate() (zero parallel store).
        # Apply space-freeing revisions before new additions so tight sections can compact first.
        batch_seen_texts = list(existing_corpus)
        ordered_updates = sorted(
            parsed['cognition_updates'],
            key=lambda item: 0 if item.get('kind') == 'revision' else 1,
        )
        for upd in ordered_updates:
            valid_refs = [r for r in upd['evidence_refs'] if r in batch_refs]
            if not valid_refs:
                summary['rejected_ungrounded'] += 1
                continue
            section = upd['section']
            kind = upd['kind']
            text = upd['text']
            replace_old = upd['replace_old_text'] if kind == 'revision' else ''
            if kind == 'new' and not self._is_novel_text(text, batch_seen_texts):
                summary['skipped_duplicates'] += 1
                continue
            if kind == 'revision' and not replace_old:
                summary['rejected_ungrounded'] += 1
                continue

            s3_sources = self._expand_s3_sources(valid_refs, mem_by_id, section=section)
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
            if self.profile is not None and hasattr(self.profile, 'submit_candidate'):
                # Content-deterministic idempotency key survives partial crashes & batch shifts.
                idem_key = f"cons:{section}:{kind}:{_sha([_norm_text(text), _norm_text(replace_old)])[:16]}"
                msg, st_label, _ = self.profile.submit_candidate(
                    section,
                    text,
                    status=req_status,
                    sources=s3_sources,
                    replace_old_text=replace_old or None,
                    origin='consolidation',
                    idempotency_key=idem_key,
                )
                entry['message'] = str(msg or '')
                if st_label == '成功':
                    batch_seen_texts.append(text)
                    entry['governance_outcome'] = 'accepted'
                    if kind == 'revision':
                        state['totals']['cognition_revised'] += 1
                    else:
                        state['totals']['cognition_written'] += 1
                    if section == 'relationship':
                        rel_state = self._find_relationship_state(text)
                        entry['item_id'] = rel_state.get('id', '')
                        eff = rel_state.get('effective_status', rel_state.get('status', 'uncertain'))
                        if eff == 'confirmed' and not rel_state.get('prompt_vetoed'):
                            entry['effective_status'] = 'effective_confirmed'
                        else:
                            entry['effective_status'] = 'effective_uncertain'
                    else:
                        entry['effective_status'] = 'effective_learned'
                else:
                    lower = str(msg or '').lower()
                    if any(tok in lower for tok in ('locked', 'vetoed', 'corrected', 'saved by lan', 'higher-priority', 'removed by lan')):
                        entry['governance_outcome'] = 'blocked_sovereignty'
                        entry['effective_status'] = 'blocked_sovereignty'
                        state['totals']['cognition_blocked'] += 1
                    elif 'limit is' in lower or '超出' in lower:
                        entry['governance_outcome'] = 'rejected_budget'
                        entry['effective_status'] = 'rejected_budget'
                        retryable_refs.update(valid_refs)
                    else:
                        entry['governance_outcome'] = 'rejected'
                        entry['effective_status'] = 'rejected'
            else:
                retryable_refs.update(valid_refs)
            summary['cognition_updates'].append(entry)

        # Refresh relationship items after S3 writes so S6-1 can see newly confirmed refs.
        refreshed_rel = self._existing_cognition_snapshot()['relationship_items']

        # Experience candidates remain source-labelled, veto-aware advice outside HEAD.
        profile_data = self._read_profile_raw()
        fb_settled = (
            self._settle_feedback_into_state(state)
            if self._p7_settings().get('enabled')
            else {'settled': 0, 'demoted': [], 'graduated': []}
        )
        summary['feedback_settled'] = fb_settled
        newly_confirmed_ids = []

        exp_list = state.setdefault('experience_candidates', [])
        vetoed_ledger = state.setdefault('vetoed_experiences', [])
        for exp in parsed['experience_candidates']:
            valid_refs = [r for r in exp['evidence_refs'] if r in batch_refs]
            if not valid_refs:
                summary['rejected_ungrounded'] += 1
                continue
            # Honor Lan vetoes in LearnedContext, P7 candidate list, AND permanent veto ledger.
            if self._is_vetoed_experience(exp['guidance'], exp_list, profile_data, vetoed_ledger):
                summary['experience_candidates'].append({
                    'id': '',
                    'kind': exp['kind'],
                    'trigger_condition': exp['trigger_condition'],
                    'guidance': exp['guidance'],
                    'reason': exp['reason'],
                    'evidence_refs': valid_refs,
                    'status': 'vetoed',
                    'outcome': 'blocked_sovereignty',
                })
                state['totals']['cognition_blocked'] += 1
                continue

            # Dedup against active P7 candidates: merge corroborating evidence_refs instead of discarding.
            supersedes_id = exp['supersedes_id']
            content_key = self._experience_key(exp)
            dup = next(
                (
                    e for e in exp_list
                    if isinstance(e, dict)
                    and e.get('status') in ('confirmed', 'uncertain')
                    and (
                        e.get('content_key') == content_key
                        or (
                            e.get('id') != supersedes_id
                            and (_norm_text(e.get('guidance')) == _norm_text(exp['guidance'])
                                 or _jaccard_similar(e.get('guidance', ''), exp['guidance']))
                        )
                    )
                ),
                None,
            )
            if dup is not None:
                merged_refs = list(dict.fromkeys([*(dup.get('evidence_refs') or ()), *valid_refs]))
                if merged_refs != list(dup.get('evidence_refs') or ()):
                    now_stamp = self._now()
                    dup['evidence_refs'] = merged_refs
                    dup['updated_at'] = now_stamp
                    ev_info = self._classify_experience_evidence(merged_refs, mem_by_id, auto_by_id, feedback_items, claim_text=f"{exp.get('trigger_condition', '')} {exp.get('guidance', '')} {exp.get('reason', '')}")
                    dup['origin_evidence_tier'] = ev_info['tier']
                    try:
                        from veil.brain.experience_provider import EvidenceValidator, core_evidence_refs
                        ev_val = EvidenceValidator(self.cfg, self.store, memory=self.memory, profile=self.profile)
                        dup['evidence_fingerprints'] = ev_val.current_fingerprints(merged_refs, milliseconds=2000)
                        dup['core_evidence_refs'] = core_evidence_refs(dup)
                    except Exception:
                        pass
                summary['skipped_duplicates'] += 1
                continue

            now_stamp = self._now()
            new_id = 'exp-' + uuid.uuid4().hex[:10]
            superseded_target = None
            if supersedes_id:
                cand_target = next(
                    (
                        e for e in exp_list
                        if isinstance(e, dict) and e.get('id') == supersedes_id
                        and e.get('status') in ('confirmed', 'uncertain')
                    ),
                    None,
                )
                if cand_target is not None:
                    superseded_target = cand_target

            ev_info = self._classify_experience_evidence(valid_refs, mem_by_id, auto_by_id, feedback_items, claim_text=f"{exp.get('trigger_condition', '')} {exp.get('guidance', '')} {exp.get('reason', '')}")
            record = {
                'id': new_id,
                'schema_version': EXPERIENCE_SCHEMA_VERSION,
                'content_key': content_key,
                'kind': exp['kind'],
                'trigger_condition': exp['trigger_condition'],
                'guidance': exp['guidance'],
                'reason': exp['reason'],
                'evidence_refs': valid_refs,
                'status': 'uncertain',
                'origin': 'consolidation',
                'run_id': run_id,
                'batch_key': batch['batch_key'],
                'created_at': now_stamp,
                'updated_at': now_stamp,
                'supersedes': superseded_target['id'] if superseded_target else '',
                'superseded_by': '',
                'effective_in': 'p7_reserved',
                'experience_type': exp.get('experience_type', 'unknown_legacy'),
                'domain': exp.get('domain') or _KIND_DOMAINS.get(exp['kind'], ''),
                'exceptions': list(exp.get('exceptions') or []),
                # Source tier is context for the model and Lan, never an eligibility decision.
                'origin_evidence_tier': ev_info['tier'],
                'promoted_by': '',
                'locked': False,
                'evidence_state': 'unavailable',
                'trigger_embedding': None,
                'verification': {},
            }
            # P7-EVIDENCE: bind the experience to the exact content it was formed from, so a
            # later in-place edit with the same ID invalidates the old guidance.
            try:
                from veil.brain.experience_provider import EvidenceValidator, core_evidence_refs
                evidence_validator = EvidenceValidator(
                    self.cfg, self.store, memory=self.memory, profile=self.profile)
                record['evidence_fingerprints'] = evidence_validator.current_fingerprints(
                    valid_refs, milliseconds=2000)
                record['core_evidence_refs'] = core_evidence_refs(record)
            except Exception:
                record['evidence_fingerprints'] = {}
                record['core_evidence_refs'] = []

            if superseded_target is not None:
                old_lan_protected = bool(
                    superseded_target.get('locked') is True
                    or superseded_target.get('decided_by') == 'lan'
                    or superseded_target.get('promoted_by') == 'lan'
                    or (superseded_target.get('status') == 'confirmed' and not superseded_target.get('promoted_by'))
                )
                if superseded_target.get('status') == 'confirmed':
                    if old_lan_protected:
                        # Never retire a Lan-confirmed or locked experience until Lan approves the revision!
                        state['totals']['experience_revised'] += 1
                        outcome = 'pending_revision'
                    else:
                        superseded_target['status'] = 'outdated'
                        superseded_target['superseded_by'] = new_id
                        superseded_target['updated_at'] = now_stamp
                        state['totals']['experience_revised'] += 1
                        outcome = 'revised'
                else:
                    superseded_target['status'] = 'outdated'
                    superseded_target['superseded_by'] = new_id
                    superseded_target['updated_at'] = now_stamp
                    state['totals']['experience_revised'] += 1
                    outcome = 'revised'
            else:
                outcome = 'created'
                state['totals']['experience_created'] += 1
            exp_list.append(record)
            summary['experience_candidates'].append({
                'id': new_id,
                'kind': exp['kind'],
                'experience_type': record['experience_type'],
                'domain': record['domain'],
                'origin_evidence_tier': record['origin_evidence_tier'],
                'promoted_by': record['promoted_by'],
                'trigger_condition': exp['trigger_condition'],
                'guidance': exp['guidance'],
                'reason': exp['reason'],
                'evidence_refs': valid_refs,
                'status': record['status'],
                'supersedes_id': record['supersedes'],
                'outcome': outcome,
            })

        summary['newly_confirmed_ids'] = newly_confirmed_ids
        return summary, retryable_refs

    def _dream_events(self):
        """The role's event layer (no model: Dream moves and closes, it never pays for a second story)."""
        settings = (getattr(self.cfg, 'memory', None) or {}).get('events')
        if self.memory is None or not isinstance(settings, dict) or not settings.get('enabled'):
            return None
        from veil.brain.event_memory import EventMemory
        from veil.brain.memory_sidecar import Sidecar
        sidecar = Sidecar(self.memory.store, self.cfg.id, self._now)
        events = EventMemory(self.memory, settings, model=None, sidecar=sidecar, budget=self.budget)
        events.locked = sidecar.locked
        return events

    def _apply_event_ops(self, parsed, batch, summary):
        moves, closures = parsed.get('event_moves') or [], parsed.get('event_closures') or []
        if not moves and not closures:
            return
        events = self._dream_events()
        batch_refs = batch['batch_refs']
        new_refs = {'memory:' + mem['id'] for mem in batch['new_memories']}
        for op in moves:
            entry = {'memory_ref': op['memory_ref'], 'to_event_ref': op['to_event_ref']}
            if (op['memory_ref'] not in new_refs or not op['to_event_ref'].startswith('event:')
                    or op['to_event_ref'] not in batch_refs):
                summary['rejected_ungrounded'] += 1
                continue
            entry['outcome'] = ('events_unavailable' if events is None else events.attach_memory(
                op['memory_ref'][len('memory:'):], op['to_event_ref'][len('event:'):],
                why='梦境整理：' + op['reason']))
            summary['event_moves'].append(entry)
        for op in closures:
            entry = {'event_ref': op['event_ref']}
            if not op['event_ref'].startswith('event:') or op['event_ref'] not in batch_refs:
                summary['rejected_ungrounded'] += 1
                continue
            entry['outcome'] = ('events_unavailable' if events is None else events.close_event(
                op['event_ref'][len('event:'):], '梦境整理：' + op['reason']))
            summary['event_closures'].append(entry)

    def _find_relationship_state(self, text):
        if self.profile is None:
            return {}
        try:
            items = self.profile.relationship_items()
        except Exception:
            return {}
        norm = _norm_text(text)
        for item in reversed(items):
            if isinstance(item, dict) and _norm_text(item.get('text')) == norm:
                return item
        return {}

    def _read_profile_raw_checked(self):
        """Return (data, readable). Unreadable profile data must fail closed for injection."""
        if self.profile is None or not hasattr(self.profile, 'read'):
            return None, True
        try:
            return self.profile.read(), True
        except Exception:
            return None, False

    def _read_profile_raw(self):
        return self._read_profile_raw_checked()[0]

    def _is_vetoed_experience(self, guidance, exp_list, profile_data, vetoed_ledger=None):
        for item in exp_list:
            if isinstance(item, dict) and item.get('status') == 'vetoed':
                if _matches_governed_claim(guidance, item.get('guidance', '')):
                    return True
        for veto_text in (vetoed_ledger or ()):
            if isinstance(veto_text, str) and veto_text and _matches_governed_claim(guidance, veto_text):
                return True
        if profile_data is not None and self.profile is not None and hasattr(self.profile, '_is_rebutted_by_lan'):
            try:
                if self.profile._is_rebutted_by_lan(guidance, profile_data):
                    return True
            except Exception:
                # A profile veto ledger we cannot check must block injection, never allow it.
                return True
        return False

    # ------------------------------------------------------------------ execution engine
    def _due_check(self, state, values, *, trigger, force):
        if not values['enabled']:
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
            if now_dt >= boundary + timedelta(hours=8):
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

    @staticmethod
    def _inputs_summary_for(batch):
        audit_stats = batch.get('autonomy_audit_stats') or {}
        return {
            'new_memory_ids': [m['id'] for m in batch['new_memories']],
            'anchor_memory_ids': [m['id'] for m in batch['anchor_memories']],
            'autonomy_ids': [a['id'] for a in batch['autonomy_items']],
            'trimmed_new_count': int(batch.get('trimmed_new_count') or 0),
            'trimmed_auto_count': int(batch.get('trimmed_auto_count') or 0),
            'excluded_autonomy_unclean': int(audit_stats.get('excluded_unclean') or 0),
            'excluded_autonomy_unaudited': int(audit_stats.get('excluded_unaudited') or 0),
            'existing_relationship_count': len(batch['existing_cognition']['relationship_items']),
            'existing_experience_count': len(batch['existing_experiences']),
        }

    @staticmethod
    def _serialize_sent_batch(batch):
        """Serialize the exact sent batch into a durable JSON-safe pending-commit checkpoint."""
        return {
            'batch_key': batch['batch_key'],
            'new_memories': list(batch['new_memories']),
            'anchor_memories': list(batch['anchor_memories']),
            'autonomy_items': list(batch['autonomy_items']),
            'feedback_items': list(batch.get('feedback_items') or []),
            'batch_refs': sorted(batch['batch_refs']),
            'inputs_summary': CognitiveConsolidator._inputs_summary_for(batch),
            'active_memory_ids': list(batch.get('active_memory_ids') or []),
            'active_autonomy_ids': list(batch.get('active_autonomy_ids') or []),
        }

    @staticmethod
    def _deserialize_sent_batch(raw):
        new_mems = list(raw.get('new_memories') or [])
        anc_mems = list(raw.get('anchor_memories') or [])
        autos = list(raw.get('autonomy_items') or [])
        feedback_items = list(raw.get('feedback_items') or [])
        mem_by_id = {m['id']: m for m in (*new_mems, *anc_mems) if isinstance(m, dict) and m.get('id')}
        auto_by_id = {a['id']: a for a in autos if isinstance(a, dict) and a.get('id')}
        return {
            'batch_key': str(raw.get('batch_key') or ''),
            'new_memories': new_mems,
            'anchor_memories': anc_mems,
            'autonomy_items': autos,
            'feedback_items': feedback_items,
            'batch_refs': set(raw.get('batch_refs') or []),
            'mem_by_id': mem_by_id,
            'auto_by_id': auto_by_id,
            'inputs_summary': dict(raw.get('inputs_summary') or {}),
            'active_memory_ids': list(raw.get('active_memory_ids') or []),
            'active_autonomy_ids': list(raw.get('active_autonomy_ids') or []),
            'existing_cognition': {'relationship_items': []},
            'existing_experiences': [],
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
                abandoned = {
                    'run_id': str(pending.get('run_id') or ''),
                    'started_at': str(pending.get('started_at') or stamp),
                    'finished_at': stamp,
                    'trigger': str(pending.get('trigger') or 'manual'),
                    'status': 'apply_abandoned',
                    'reason': 'max_commit_attempts_exceeded',
                    'batch_key': str(pending.get('batch_key') or ''),
                    'policy_version': POLICY_VERSION,
                    'inputs': dict((pending.get('sent_batch') or {}).get('inputs_summary') or {}),
                    'results': {},
                    'cost_cny': 0.0,
                    'resumed_from_pending_commit': resumed,
                }
                state['pending_commit'] = None
                state['in_flight'] = None
                state['last_run_at'] = stamp
                state['last_status'] = 'apply_abandoned'
                state['last_reason'] = 'max_commit_attempts_exceeded'
                state.setdefault('recent_ui_runs', []).append(abandoned)
                self._save_state(state)
                self._append_run(abandoned)
                return {'ok': False, **abandoned}
            pending['attempts'] = attempts + 1
            state['pending_commit'] = pending
            self._save_state(state)
            parsed = pending.get('parsed') or {'cognition_updates': [], 'experience_candidates': []}
            sent_batch = self._deserialize_sent_batch(pending.get('sent_batch') or {})
            if not self._p7_settings().get('enabled'):
                sent_batch['feedback_items'] = []
            elif self.feedback_ledger is not None:
                # A tombstone may land after the batch was checkpointed but before resume.
                # Never apply/analyse feedback the user has since removed.
                active_feedback = {str(row.get('event_id') or '')
                                   for row in self.feedback_ledger.read_active_rows()}
                sent_batch['feedback_items'] = [
                    row for row in (sent_batch.get('feedback_items') or ())
                    if str(row.get('event_id') or '') in active_feedback
                ]
            run_id = str(pending.get('run_id') or 'cons-resume')
            started_at = str(pending.get('started_at') or self._now())
            trigger = str(pending.get('trigger') or 'manual')
            inputs_summary = dict(sent_batch.get('inputs_summary') or self._inputs_summary_for(sent_batch))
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
                # Mark only feedback that the model actually received AND that was successfully
                # applied. A section-budget rejection is not consumption: keeping the feedback
                # eligible lets the next run (after capacity frees) deliver it instead of losing it.
                if retryable_refs:
                    state['last_feedback_retry_pending'] = len(
                        [item for item in (sent_batch.get('feedback_items') or ())
                         if item.get('event_id')])
                else:
                    analyzed = state.setdefault('analyzed_feedback_ids', {})
                    for item in sent_batch.get('feedback_items') or ():
                        if item.get('event_id'):
                            analyzed[item['event_id']] = self._now()
                applied.pop('newly_confirmed_ids', None)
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
                fail_rec = {
                    'run_id': run_id, 'started_at': started_at, 'finished_at': finished_at,
                    'trigger': trigger, 'status': 'apply_failed', 'reason': type(exc).__name__,
                    'batch_key': sent_batch['batch_key'], 'policy_version': POLICY_VERSION,
                    'inputs': inputs_summary, 'results': {},
                    'cost_cny': 0.0 if resumed else orig_cost,
                    'original_cost_cny': orig_cost,
                    'resumed_from_pending_commit': resumed,
                    'prompt_tokens': prompt_tok,
                    'completion_tokens': completion_tok,
                    'cached_tokens': cached_tok,
                    'cache_status': cache_status,
                    'duration_ms': duration_ms,
                }
                state.setdefault('recent_ui_runs', []).append(fail_rec)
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
            run_record = {
                'run_id': run_id,
                'started_at': started_at,
                'finished_at': finished_at,
                'trigger': trigger,
                'status': 'completed',
                'reason': '',
                'batch_key': sent_batch['batch_key'],
                'policy_version': POLICY_VERSION,
                'inputs': inputs_summary,
                'results': applied,
                'cost_cny': 0.0 if resumed else orig_cost,
                'original_cost_cny': orig_cost,
                'resumed_from_pending_commit': resumed,
                'prompt_tokens': prompt_tok,
                'completion_tokens': completion_tok,
                'cached_tokens': cached_tok,
                'cache_status': cache_status,
                'duration_ms': duration_ms,
            }
            state.setdefault('recent_ui_runs', []).append(run_record)
            self._save_state(
                state,
                active_memory_ids=sent_batch.get('active_memory_ids'),
                active_autonomy_ids=sent_batch.get('active_autonomy_ids'),
            )
            self._append_run(run_record)
        return {'ok': True, **run_record}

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
                    if not values['enabled']:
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

            run_id = 'cons-' + uuid.uuid4().hex[:10]
            started_at = self._now()
            start_mono = time.monotonic()
            initial_inputs = self._inputs_summary_for(batch)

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
                batch, cap, int(values['timeout_seconds']), stopped, state=fresh,
            )
            sent_batch = model_res.get('sent_batch') or batch
            inputs_summary = self._inputs_summary_for(sent_batch)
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
                    run_record = {
                        'run_id': run_id, 'started_at': started_at, 'finished_at': finished_at,
                        'trigger': trigger, 'status': fail_status, 'reason': fail_reason,
                        'batch_key': sent_batch['batch_key'], 'policy_version': POLICY_VERSION,
                        'inputs': inputs_summary, 'results': {},
                        'cost_cny': round(float(model_res.get('cost_cny') or 0.0), 6),
                        'prompt_tokens': model_res.get('prompt_tokens'),
                        'completion_tokens': model_res.get('completion_tokens'),
                        'cached_tokens': model_res.get('cached_tokens'),
                        'cache_status': model_res.get('cache_status'),
                        'duration_ms': duration_ms,
                    }
                    state.setdefault('recent_ui_runs', []).append(run_record)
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

    # ------------------------------------------------------------------ P7 unified interface
    def experience_interface_contract(self):
        return {
            'schema_version': EXPERIENCE_SCHEMA_VERSION,
            'slot_reserved': 'p7.experience_hints',
            'layer': 'AUXILIARY',
            'order_before': 'recall_candidates',
            'budget_tokens': 600,
            'max_items': 4,
            'injectable_statuses': ['confirmed', 'uncertain'],
            'permission': 'advice_only; VEIL tool permissions and approvals remain authoritative',
            'diagnostics': ['status', 'selected', 'dropped', 'used_tokens', 'budget_tokens'],
            'statuses': sorted(_VALID_EXP_STATUSES),
            'kinds': sorted(_VALID_EXP_KINDS),
            'experience_types': sorted(_VALID_EXP_TYPES),
            'domains': sorted(_VALID_EXP_DOMAINS),
            'injected_in_head': False,
        }

    def list_experience_candidates(self, *, status='', kind='', limit=50):
        with self.mutex:
            state = self._load_state()
            rows = list(state.get('experience_candidates') or [])
        out = []
        for row in reversed(rows):
            if not isinstance(row, dict):
                continue
            if status and row.get('status') != status:
                continue
            if kind and row.get('kind') != kind:
                continue
            out.append(_normalise_experience(row))
            if len(out) >= max(1, min(200, int(limit or 50))):
                break
        return out

    def all_experience_candidates(self):
        """Every retained candidate (newest first), without the legacy 200-row console cap."""
        with self.mutex:
            state = self._load_state()
            rows = list(state.get('experience_candidates') or [])
        return [_normalise_experience(row) for row in reversed(rows) if isinstance(row, dict)]

    def experience_candidates_page(self, *, page=1, limit=100):
        """Bounded page over the full retained candidate set, including old/history rows."""
        rows = self.all_experience_candidates()
        total = len(rows)
        page = max(1, int(page or 1))
        limit = max(1, min(500, int(limit or 100)))
        start = (page - 1) * limit
        pages = max(1, (total + limit - 1) // limit)
        return {
            'items': rows[start:start + limit],
            'page': page,
            'limit': limit,
            'total': total,
            'pages': pages,
        }

    def _read_state_shared(self, timeout=0.2):
        """Read state under the same lock boundary that veto commits use.

        A timed-out lock means "unavailable this turn", never "no vetoes".
        """
        try:
            with write_lock(self.store, self.cfg.id, timeout=timeout):
                return self._load_state()
        except TimeoutError:
            return None

    def confirm_experience_candidates(self, candidate_ids):
        """Return the IDs still usable and not vetoed, read under the commit boundary.

        Confidence is context for the model, not a program eligibility tier. User vetoes and
        suspended/replaced rows remain hard boundaries.
        """
        wanted = [str(item) for item in (candidate_ids or ()) if item]
        if not wanted:
            return []
        with self.mutex:
            state = self._read_state_shared(timeout=0.2)
            if state is None:
                return []
            rows = [row for row in (state.get('experience_candidates') or []) if isinstance(row, dict)]
            vetoed_ledger = list(state.get('vetoed_experiences') or [])
            profile_data, profile_ok = self._read_profile_raw_checked()
            if self.profile is not None and not profile_ok:
                return []
            by_id = {row.get('id'): row for row in rows}
            allowed = []
            for candidate_id in wanted:
                row = by_id.get(candidate_id)
                if row is None or row.get('status') not in ('confirmed', 'uncertain'):
                    continue
                if self._is_vetoed_experience(row.get('guidance', ''), rows, profile_data, vetoed_ledger):
                    continue
                allowed.append(candidate_id)
            return allowed

    def query_experience_candidates(self, *, situation='', kinds=None, statuses=('confirmed',), limit=5,
                                    semantic_pool=False, semantic_offset=None,
                                    evidence_validator=None, evidence_deadline=None):
        """Unified P7 read contract: return verified, non-vetoed experience hints matching a situation."""
        allowed_statuses = set(statuses or ('confirmed',))
        allowed_kinds = set(kinds) if kinds else None
        sit_tokens = _lexical_tokens(situation) if situation else set()
        profile_data, profile_readable = self._read_profile_raw_checked()
        if self.profile is not None and not profile_readable:
            # Never inject while the persistent profile veto ledger cannot be checked.
            return []
        with self.mutex:
            state = self._read_state_shared()
            if state is None:
                return []
            rows = list(state.get('experience_candidates') or [])
            vetoed_ledger = list(state.get('vetoed_experiences') or [])
        valid_mems = None if evidence_validator is not None else self._existing_memory_ids()
        # Confirmed rows are protected from eviction and can exceed the nominal cap.
        # Extract veto rows once rather than rescanning all candidates for every row.
        vetoed_rows = [row for row in rows if isinstance(row, dict) and row.get('status') == 'vetoed']
        eligible = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get('status') not in allowed_statuses:
                continue
            if allowed_kinds is not None and row.get('kind') not in allowed_kinds:
                continue
            if self._is_vetoed_experience(row.get('guidance', ''), vetoed_rows, profile_data, vetoed_ledger):
                continue
            projected = _normalise_experience(row)
            eligible.append((row, projected))
        if semantic_pool and semantic_offset is not None and eligible:
            cap = max(1, min(512, int(limit or 512)))
            start = max(0, int(semantic_offset or 0))
            eligible = eligible[start:start + cap]
        if evidence_validator is not None:
            states = evidence_validator.validate_many(
                [projected for _row, projected in eligible], deadline=evidence_deadline)
        else:
            states = [None] * len(eligible)
        scored = []
        for (row, projected), evidence_state in zip(eligible, states):
            if evidence_state is not None:
                projected['evidence_state'] = evidence_state
                if evidence_state not in ('valid', 'partial_stale'):
                    continue
            # Filter out candidates whose memory evidence was all hard-deleted.
            refs = list(row.get('evidence_refs') or [])
            mem_refs = [r.split(':', 1)[1] for r in refs if isinstance(r, str) and r.startswith('memory:')]
            if mem_refs and valid_mems is not None and not any(m in valid_mems for m in mem_refs):
                continue
            score = 1.0 if row.get('status') == 'confirmed' else 0.5
            if sit_tokens and not semantic_pool:
                cand_tokens = _lexical_tokens(
                    f"{row.get('trigger_condition', '')} {row.get('guidance', '')}"
                )
                overlap = len(sit_tokens & cand_tokens)
                if overlap == 0:
                    continue
                score += float(overlap)
            scored.append((score, str(row.get('updated_at') or ''), projected))
        if semantic_pool:
            # The provider rotates this bounded window across the stable candidate order.
            # This is iterative reading, not a newest-first pre-score truncation.
            return [item[2] for item in scored]
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in scored[:max(1, min(20, int(limit or 5)))]]

    def cache_experience_embedding(self, candidate_id, *, fingerprint, model, vector, vector_space=''):
        """Persist a lazy P7 trigger vector without weakening governance state."""
        candidate_id = str(candidate_id or '')
        try:
            values = [float(item) for item in (vector or ())]
        except (TypeError, ValueError, OverflowError):
            return False
        if not candidate_id or not fingerprint or not model or not values or not all(map(math.isfinite, values)):
            return False
        with self.mutex, write_lock(self.store, self.cfg.id):
            state = self._load_state()
            row = next((item for item in (state.get('experience_candidates') or [])
                        if isinstance(item, dict) and item.get('id') == candidate_id), None)
            if row is None or row.get('status') not in ('confirmed', 'uncertain'):
                return False
            generation = _embedding_generation(row.get('trigger_embedding')) + 1
            row['trigger_embedding'] = {
                'fingerprint': str(fingerprint), 'model': str(model),
                'dimension': len(values), 'vector': values, 'cached_at': self._now(),
                'generation': generation, 'vector_space': str(vector_space or ''),
            }
            self._save_state(state, lock=False)
        return True

    def _existing_memory_ids(self):
        db = self._db_path()
        if db is None or not db.is_file():
            return None
        try:
            conn = sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True, timeout=3.0)
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            pending_deletes = set()
            if 'delete_requests' in tables:
                for dr in conn.execute("SELECT memory_id FROM delete_requests WHERE status='pending'"):
                    if dr[0]:
                        pending_deletes.add(str(dr[0]))
            ids = {
                row[0] for row in conn.execute(
                    'SELECT id FROM memories WHERE is_tombstone=0 AND is_deleted=0'
                )
                if row[0] not in pending_deletes
            }
            conn.close()
            return ids
        except sqlite3.Error:
            return None

    def decide_experience_candidate(self, candidate_id, action, note=''):
        """Lan sovereignty over P7 experience candidates: confirm | veto | outdated | restore | lock | unlock."""
        action = str(action or '').strip()
        if action not in ('confirm', 'veto', 'outdated', 'restore', 'lock', 'unlock'):
            return {'ok': False, 'error': 'unknown_action', 'status_code': 400}
        cid = str(candidate_id or '').strip()
        if not cid:
            return {'ok': False, 'error': 'missing_id', 'status_code': 400}
        with self.mutex, write_lock(self.store, self.cfg.id):
            state = self._load_state()
            rows = state.get('experience_candidates') or []
            target = next((r for r in rows if isinstance(r, dict) and r.get('id') == cid), None)
            if target is None:
                return {'ok': False, 'error': 'candidate_not_found', 'status_code': 404}
            if action == 'confirm' and target.get('status') == 'vetoed':
                return {
                    'ok': False,
                    'error': '已否决的经验候选不能直接确认，请使用显式恢复操作。',
                    'status_code': 409,
                }
            if action in ('confirm', 'restore') and target.get('experience_type') == 'unverified_improvement':
                return {
                    'ok': False,
                    'error': '待验证改进方案在获得客观实证并生成新版本前，不能直接确认注入。',
                    'status_code': 409,
                }
            mapping = {'confirm': 'confirmed', 'veto': 'vetoed', 'outdated': 'outdated', 'restore': 'confirmed'}
            now_stamp = self._now()
            if action in ('lock', 'unlock'):
                target['locked'] = action == 'lock'
                target['decision'] = action
                target['decided_by'] = 'lan'
                target['decided_at'] = now_stamp
                target['updated_at'] = now_stamp
                self._save_state(state, lock=False)
                return {'ok': True, 'candidate': _normalise_experience(target)}
            target['status'] = mapping[action]
            target['decision'] = action
            target['decided_by'] = 'lan'
            target['decided_at'] = now_stamp
            target['updated_at'] = now_stamp
            if action in ('confirm', 'restore'):
                target['promoted_by'] = 'lan'
            if note:
                target['note'] = _clip(note, 200)
            vetoed_ledger = state.setdefault('vetoed_experiences', [])
            if action == 'veto':
                g = str(target.get('guidance') or '').strip()
                if g and not any(_matches_governed_claim(g, v) for v in vetoed_ledger if isinstance(v, str)):
                    vetoed_ledger.append(g)
            elif action == 'restore':
                g = str(target.get('guidance') or '').strip()
                if g:
                    state['vetoed_experiences'] = [
                        v for v in vetoed_ledger
                        if not (isinstance(v, str) and _matches_governed_claim(g, v))
                    ]
            if action in ('confirm', 'restore') and target.get('supersedes'):
                old_id = target['supersedes']
                old_row = next(
                    (r for r in rows if isinstance(r, dict) and r.get('id') == old_id
                     and r.get('status') in ('confirmed', 'uncertain')),
                    None,
                )
                if old_row is not None:
                    old_row['status'] = 'outdated'
                    old_row['superseded_by'] = cid
                    old_row['updated_at'] = now_stamp
            self._save_state(state, lock=False)
            result = {'ok': True, 'candidate': dict(target)}
        if self.feedback_ledger is not None and self._p7_settings().get('enabled'):
            try:
                self.feedback_ledger.record_user_decision(
                    exp_id=cid, action=action, decided_at=now_stamp, note=note,
                )
            except Exception as exc:
                logging.getLogger(__name__).warning('experience decision feedback failed (%s)', type(exc).__name__)
        if action in ('confirm', 'restore'):
            callback = getattr(self, 'experience_confirmed_callback', None)
            if callable(callback):
                try:
                    callback([cid])
                except Exception:
                    pass
        return result

    def record_experience_reflection(self, *, experience_id, stance, basis,
                                     suggested_exception='', suggested_guidance='',
                                     evidence_refs=(), request_id='', session_key='',
                                     operation_id='', allowed_experience_ids=None):
        """Record Peter's autonomous judgment without ever mutating confirmed text or bypassing Lan sovereignty."""
        cid = str(experience_id or '').strip()
        stance = str(stance or '').strip()
        clean_basis = _sanitize_text(basis, 400)
        if not cid or stance not in VALID_STANCES or not clean_basis:
            return {'ok': False, 'error': 'experience_id, valid stance, and non-empty basis are required.'}
        if allowed_experience_ids is not None and cid not in set(allowed_experience_ids):
            return {'ok': False, 'error': 'Experience was not injected in this request.'}
        clean_exc = _sanitize_text(suggested_exception, 120)
        clean_guid = _sanitize_text(suggested_guidance, 400)
        clean_refs = _sanitize_refs(evidence_refs, limit=8)
        if stance == 'propose_revision' and not clean_guid and not clean_exc:
            return {'ok': False, 'error': 'propose_revision requires suggested_guidance or suggested_exception.'}

        now_stamp = self._now()
        op_key = str(operation_id or '')
        # Read profile BEFORE acquiring write_lock to avoid nested lock deadlock on Windows.
        profile_data = self._read_profile_raw()
        draft_id = ''
        with self.mutex, write_lock(self.store, self.cfg.id):
            state = self._load_state()
            operations = state.setdefault('reflection_operations', {})
            if op_key and op_key in operations:
                prior = operations[op_key]
                return {
                    'ok': True, 'experience_id': cid, 'stance': str(prior.get('stance') or stance),
                    'revision_draft_id': str(prior.get('revision_draft_id') or ''),
                    'status_preserved': True, 'idempotent_replay': True,
                }
            rows = state.setdefault('experience_candidates', [])
            vetoed_ledger = state.setdefault('vetoed_experiences', [])
            target = next((r for r in rows if isinstance(r, dict) and r.get('id') == cid), None)
            if target is None:
                return {'ok': False, 'error': f'Experience {cid} not found for this role.'}
            if target.get('status') == 'vetoed':
                return {'ok': False, 'error': 'Vetoed experience cannot be modified or revived by reflection.'}

            if stance == 'propose_revision' and clean_guid:
                if self._is_vetoed_experience(clean_guid, rows, profile_data, vetoed_ledger):
                    return {'ok': False, 'error': 'Proposed revision matches a Lan-vetoed experience.'}

            # Mirror judgment updates observable verification state only; confirmed text & status stay untouched.
            ver = target.get('verification')
            if not isinstance(ver, dict):
                ver = _normalise_experience(target)['verification']
                target['verification'] = ver
            if stance == 'rebut':
                ver['explicit_rebutted_count'] = int(ver.get('explicit_rebutted_count') or 0) + 1
            elif stance == 'suspend':
                ver['explicit_suspended_count'] = int(ver.get('explicit_suspended_count') or 0) + 1
                base_dt = _parse_dt(now_stamp)
                if base_dt is not None:
                    ver['suspension_until'] = (base_dt + timedelta(hours=24)).isoformat(timespec='seconds')
            elif stance == 'propose_revision':
                draft_id = 'exp-' + uuid.uuid4().hex[:10]
                exceptions = list(target.get('exceptions') or [])
                if clean_exc and clean_exc not in exceptions and len(exceptions) < 4:
                    exceptions.append(clean_exc)
                new_guidance = clean_guid or str(target.get('guidance') or '')
                merged_refs = list(dict.fromkeys([*(target.get('evidence_refs') or ()), *clean_refs]))
                draft = {
                    'id': draft_id,
                    'schema_version': EXPERIENCE_SCHEMA_VERSION,
                    'content_key': _sha([target.get('kind', ''), _norm_text(target.get('trigger_condition', '')),
                                         _norm_text(new_guidance), 'rev'])[:16],
                    'kind': target.get('kind', 'behavioral_pattern'),
                    'trigger_condition': target.get('trigger_condition', ''),
                    'guidance': new_guidance,
                    'reason': clean_basis[:360],
                    'evidence_refs': merged_refs,
                    'status': 'uncertain',
                    'origin': 'experience_reflect',
                    'run_id': str(request_id or ''),
                    'batch_key': '',
                    'created_at': now_stamp,
                    'updated_at': now_stamp,
                    'supersedes': cid,
                    'superseded_by': '',
                    'effective_in': 'p7_reserved',
                    'experience_type': target.get('experience_type', 'unknown_legacy'),
                    'domain': target.get('domain') or _KIND_DOMAINS.get(str(target.get('kind') or ''), ''),
                    'exceptions': exceptions,
                    'origin_evidence_tier': 'L4_self_eval',
                    'promoted_by': '',
                    'locked': False,
                    'evidence_state': 'unavailable',
                    'trigger_embedding': None,
                    'verification': {},
                }
                rows.append(draft)
            if op_key:
                operations[op_key] = {'stance': stance, 'revision_draft_id': draft_id, 'at': now_stamp}
            written = []
            if self.feedback_ledger is not None and self._p7_settings().get('enabled'):
                try:
                    written = self.feedback_ledger.record_reflection(
                        request_id=request_id, exp_id=cid, stance=stance, basis=clean_basis,
                        result_id=operation_id, suggested_exception=clean_exc,
                        suggested_guidance=clean_guid, evidence_refs=clean_refs,
                        session_key=session_key, revision_draft_id=draft_id, prelocked=True,
                    )
                except OSError:
                    # Ledger is the durable audit/counter source; nothing is persisted when it fails.
                    return {'ok': False, 'error': 'Reflection audit record could not be written; nothing was applied.'}
                if written and stance in ('rebut', 'suspend'):
                    pf = state.setdefault('processed_feedback_ids', {})
                    for item in written:
                        if item.get('event_id'):
                            pf[item['event_id']] = now_stamp
            if stance in ('rebut', 'suspend', 'propose_revision') or op_key:
                self._save_state(state, lock=False)

        return {
            'ok': True,
            'experience_id': cid,
            'stance': stance,
            'revision_draft_id': draft_id,
            'status_preserved': True,
        }

    # ------------------------------------------------------------------ status projection
    def status(self, *, runs_limit=12, experience_page=1, experience_limit=100):
        values = self.settings()
        with self.mutex:
            state = self._load_state()
        budget_info = self._budget_snapshot(values)
        cap = Decimal(budget_info['daily_cap_cny'])
        remaining = Decimal(budget_info['remaining_cny'])
        today = budget_info['day']
        runs_today = int(state.get('runs_today') or 0) if state.get('day') == today else 0
        running = self._run_lock.locked()
        if not values['enabled']:
            eff_code = 'disabled'
            eff_text = '已关闭（默认灰度关闭）'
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

        exps = list(state.get('experience_candidates') or [])
        exp_counts = {
            'total': len(exps),
            'confirmed': sum(1 for e in exps if isinstance(e, dict) and e.get('status') == 'confirmed'),
            'uncertain': sum(1 for e in exps if isinstance(e, dict) and e.get('status') == 'uncertain'),
            'outdated': sum(1 for e in exps if isinstance(e, dict) and e.get('status') == 'outdated'),
            'vetoed': sum(1 for e in exps if isinstance(e, dict) and e.get('status') == 'vetoed'),
        }
        exp_page = self.experience_candidates_page(page=experience_page, limit=experience_limit)
        ui_runs = list(reversed([r for r in (state.get('recent_ui_runs') or []) if isinstance(r, dict)]))
        shown_runs = ui_runs[:max(1, min(16, int(runs_limit or 12)))] if ui_runs else self.recent_runs(limit=runs_limit)
        return {
            'available': True,
            'policy_version': POLICY_VERSION,
            'persistence_path': self.settings_path(),
            'settings': values,
            'settings_revision': self.settings_revision(),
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
            'p7_interface': {
                **self.experience_interface_contract(),
                'counts': exp_counts,
            },
            'experience_candidates': exp_page['items'],
            'experience_paging': {
                'page': exp_page['page'], 'limit': exp_page['limit'],
                'total': exp_page['total'], 'pages': exp_page['pages'],
            },
            'recent_runs': shown_runs,
            'guards': {
                'default_disabled': True,
                'reuses_s3_governance': True,
                'reuses_s6_1_weights': True,
                'filters_unclean_and_unaudited_autonomy': True,
                'respects_lan_locks_and_vetoes': True,
                'durable_pending_commit_resume': True,
            },
        }
