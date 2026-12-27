"""Background memory settings, Dream parsing, and persistent run state."""
import json
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from veil.brain.storage.primitives import event_clock_time as _parse_dt, load_json_dict

EXPERIENCE_DEFAULTS = {'enabled': False, 'min_chars': 3000, 'floor_chars': 200, 'idle_minutes': 30,
            'day_end': '23:30', 'day_end_idle_minutes': 10, 'daily_budget_cny': Decimal('1'),
            'recent_days': 3, 'recent_chars': 1500}

def load_experience_settings(raw):
    """Validated [memory.experience] table; unknown keys are refused."""
    settings = dict(EXPERIENCE_DEFAULTS)
    if raw is None:
        return settings
    if not isinstance(raw, dict) or set(raw) - set(EXPERIENCE_DEFAULTS):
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


DEFAULTS = {
    # Default off for gray-scale rollout per PR #455 AB-E1 decision table.
    'enabled': False, 'interval_hours': 24, 'max_runs_per_day': 2, 'daily_budget_cny': 1.0,
    'timeout_seconds': 25, 'max_new_memories': 10, 'max_anchor_memories': 6,
    'max_autonomy_items': 6, 'min_new_items': 2,
}
_INT_RANGES = {
    'interval_hours': (1, 168), 'max_runs_per_day': (1, 12), 'timeout_seconds': (5, 120),
    'max_new_memories': (2, 24), 'max_anchor_memories': (0, 16),
    'max_autonomy_items': (0, 16), 'min_new_items': (1, 10),
}
_FLOAT_RANGES = {'daily_budget_cny': (0.0, 5.0)}
DREAM_WINDOW = timedelta(hours=8)
MAX_COMMIT_ATTEMPTS = 3
POLICY_VERSION = 's6-3.v1'
MAX_RESPONSE_CHARS = 32_000
MAX_COGNITION_UPDATES = 4
_CODE_FENCE = '```'
_VALID_SECTIONS = frozenset({'relationship', 'growth', 'facts'})


def _validate_value(key, value):
    if key == 'enabled':
        return value if type(value) is bool else None
    if key in _INT_RANGES:
        low, high = _INT_RANGES[key]
        return value if type(value) is int and low <= value <= high else None
    if key in _FLOAT_RANGES and type(value) is not bool:
        try:
            dec = Decimal(str(value).strip())
        except (InvalidOperation, ValueError, AttributeError):
            return None
        low, high = _FLOAT_RANGES[key]
        return float(dec) if dec.is_finite() and Decimal(str(low)) <= dec <= Decimal(str(high)) else None
    return None


def _stored_settings(raw):
    return {k: v for k in DEFAULTS if k in raw and (v := _validate_value(k, raw[k])) is not None}


def settings_from(overrides):
    return {**DEFAULTS, **_stored_settings(overrides or {})}


def settings_snapshot(store, role):
    root = getattr(store, 'root', None)
    raw = load_json_dict(Path(root) / role / 'cognitive-consolidation.json', {}) if root and role else {}
    rev = raw.get('_revision')
    return _stored_settings(raw), rev if type(rev) is int and rev >= 1 else 1


def load_persisted(store, role):
    return settings_snapshot(store, role)[0]


def update_settings(store, role, values, expected_revision):
    current, revision = settings_snapshot(store, role)
    if expected_revision is not None and int(expected_revision) != revision:
        return {'ok': False, 'error': '配置已在其他窗口被更新，请刷新后再保存。',
                'status_code': 409, 'settings_revision': revision, 'settings': {**DEFAULTS, **current}}, None
    updates, rejected = {}, {}
    for key, value in (values or {}).items():
        if key not in DEFAULTS:
            rejected[key] = 'unknown'
        elif (validated := _validate_value(key, value)) is None:
            rejected[key] = 'invalid'
        else:
            updates[key] = validated
    revision += bool(updates)
    merged = {**current, **updates}
    path = f'{role}/cognitive-consolidation.json'
    store.replace(path, {**merged, '_revision': revision})
    return {'ok': True, 'settings': {**DEFAULTS, **merged}, 'settings_revision': revision,
            'updated': updates, 'rejected': rejected, 'persistence_path': path}, current.get('daily_budget_cny', DEFAULTS['daily_budget_cny'])


def _empty_state():
    return {
        'version': 1, 'processed_memories': {}, 'processed_autonomy': {},
        'in_flight': None, 'pending_commit': None, 'last_run_at': '', 'last_success_at': '',
        'last_run_id': '', 'last_status': 'never', 'last_reason': '', 'day': '', 'runs_today': 0,
        'consecutive_failures': 0, 'cooldown_until': '', 'budget_backoff_streak': 0,
        'budget_exhausted_snapshot': None, 'experience_candidates': [], 'batch_retry': {},
        'totals': dict.fromkeys(('runs', 'completed', 'skipped', 'failed', 'budget_exhausted',
                                 'cognition_written', 'cognition_revised', 'cognition_blocked'), 0),
    }


def load_state(path):
    raw = load_json_dict(path, {})
    state = _empty_state()
    for key, default in state.items():
        value = raw.get(key)
        if key == 'totals' and isinstance(value, dict):
            default.update({k: n for k, n in value.items() if k in default and type(n) is int and n >= 0})
        elif type(value) is type(default) or (default is None and isinstance(value, dict)):
            state[key] = value
    return state


def count_dispatch(state, day):
    state.update(day=day, runs_today=(int(state['runs_today'] or 0) if state['day'] == day else 0) + 1)


def record_truncation(state, batch):
    retry = state['batch_retry']
    sent = batch['new_memories'] + batch['autonomy_items']
    retry['limit'] = max(1, len(sent) // 2)
    if len(sent) == 1 and not batch['anchor_memories']:
        item, = sent
        # A failed manual retry goes behind the other paused items.
        blocked = retry.setdefault('blocked', {})
        blocked.pop(item['id'], None)
        blocked[item['id']] = item['fingerprint']


def finish_batch(state, batch=None):
    """End the previous retry on success or when no material remains."""
    retry = state['batch_retry']
    retry.pop('limit', None)
    retry.pop('continuation', None)
    if batch is None:
        return

    revised_anchors = [m for m in batch['anchor_memories'] if m.get('revised')]
    for item in batch['new_memories'] + revised_anchors:
        state['processed_memories'][item['id']] = item['fingerprint']
    for wake in batch['autonomy_items']:
        state['processed_autonomy'][wake['started_at']] = wake['fingerprint']
    inputs = batch['inputs_summary']
    trimmed = inputs.get('trimmed_new_count') or inputs.get('trimmed_auto_count')
    if trimmed or batch.get('more'):
        retry['continuation'] = True
    if blocked := retry.get('blocked'):
        for item in batch['new_memories'] + batch['autonomy_items']:
            blocked.pop(item['id'], None)
        if not blocked:
            del retry['blocked']


def record_failure(state, streak, stamp, *, backoff=True):
    state[streak] = int(state.get(streak) or 0) + 1
    if backoff and (now := _parse_dt(stamp)) is not None:
        state['cooldown_until'] = (now + timedelta(minutes=15 * 2 ** min(state[streak] - 1, 3))).isoformat(timespec='seconds')


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError('duplicate JSON key')
        obj[key] = value
    return obj


def _parse_updates(raw_updates):
    updates = []
    for row in raw_updates[:MAX_COGNITION_UPDATES]:
        if not isinstance(row, dict) or not isinstance(row.get('text'), str):
            continue
        kind = str(row.get('kind') or 'new').strip()
        section = str(row.get('section') or '').strip()
        body = row['text'].strip()
        reason = str(row.get('reason') or '').strip()
        refs = row.get('evidence_refs')
        if (section not in _VALID_SECTIONS
                or (section in ('facts', 'growth') and kind != 'rewrite')
                or (section == 'relationship' and kind not in ('new', 'revision')) or not body or not reason
                or not isinstance(refs, list) or not all(isinstance(r, str) and r.strip() for r in refs)):
            continue
        claim_status = str(row.get('claim_status') or 'uncertain').strip()
        raw_retire = row.get('retire_ids') or []
        updates.append({
            'kind': kind, 'section': section,
            'text': body if kind == 'rewrite' else body[:600],
            'replace_id': str(row.get('replace_id') or '').strip() if kind == 'revision' else '',
            'retire_ids': ([str(r).strip() for r in raw_retire[:8] if isinstance(r, str) and r.strip()]
                           if kind == 'revision' and isinstance(raw_retire, list) else []),
            'reason': reason[:400],
            'evidence_refs': [r.strip() for r in refs[:12]],
            'claim_status': claim_status if claim_status in ('evidence_backed', 'uncertain') else 'uncertain',
        })
    return updates


def parse_consolidation_output(raw_text):
    """Strict parser for the consolidation analyzer's JSON output."""
    if not isinstance(raw_text, str) or not raw_text.strip() or len(raw_text) > MAX_RESPONSE_CHARS:
        raise ValueError('invalid_response_size')
    text = raw_text.strip()
    if text.startswith(_CODE_FENCE) and text.endswith(_CODE_FENCE):
        _, sep, rest = text.partition('\n')
        if sep and rest[:-3].strip():
            text = rest[:-3].strip()
    parsed = json.loads(text, object_pairs_hook=_unique_object)
    if not isinstance(parsed, dict):
        raise ValueError('response_not_object')
    allowed = {'cognition_updates', 'type'} if parsed.get('type') == 'json_object' else {'cognition_updates'}
    if set(parsed) - {'importance_proposals', 'experience_candidates', 'event_moves', 'event_closures', 'event_revisions'} != allowed:
        raise ValueError('unexpected_or_missing_top_keys')
    raw_updates = parsed.get('cognition_updates', [])
    if not isinstance(raw_updates, list):
        raise ValueError('invalid_cognition_updates')

    result = {'cognition_updates': _parse_updates(raw_updates)}
    for key, fields in (('event_moves', ('memory_ref', 'to_event_ref')),
                        ('event_revisions', ('memory_ref',)),
                        ('event_closures', ('event_ref',))):
        rows = parsed.get(key, [])
        if not isinstance(rows, list):
            raise ValueError('invalid_' + key)
        out = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            values = {name: str(row.get(name) or '').strip() for name in fields}
            reason = str(row.get('reason') or '').strip()
            if not reason or any(not v for v in values.values()):
                continue
            if key != 'event_closures' and isinstance(row.get('story'), str):
                values['story'] = row['story'].strip()
            if key == 'event_closures':
                ref, quote = row.get('evidence_ref'), row.get('evidence_quote')
                if not isinstance(ref, str) or not ref.startswith('chat:') or not isinstance(quote, str) or not quote.strip():
                    continue
                values.update(evidence_ref=ref, evidence_quote=quote)
            out.append({**values, 'reason': reason[:300]})
        result[key] = out
    return result


def build_run_record(*, run_id, started_at, finished_at, trigger, status, reason,
                     batch_key='', inputs=None, results=None, cost_cny=0.0, **optional):
    rec = {
        'run_id': run_id, 'started_at': started_at, 'finished_at': finished_at,
        'trigger': trigger, 'status': status, 'reason': reason,
        'batch_key': batch_key, 'policy_version': POLICY_VERSION,
        'inputs': inputs if inputs is not None else {},
        'results': results if results is not None else {}, 'cost_cny': cost_cny,
    }
    for key in ('original_cost_cny', 'resumed_from_pending_commit', 'prompt_tokens',
                'completion_tokens', 'cached_tokens', 'cache_status', 'duration_ms'):
        if optional.get(key) is not None:
            rec[key] = optional[key]
    return rec


def inputs_summary_for(batch):
    audit = batch.get('autonomy_audit_stats') or {}
    return {
        'new_memory_ids': [m['id'] for m in batch['new_memories']],
        'anchor_memory_ids': [m['id'] for m in batch['anchor_memories']],
        'autonomy_ids': [a['id'] for a in batch['autonomy_items']],
        'trimmed_new_count': int(batch.get('trimmed_new_count') or 0),
        'trimmed_auto_count': int(batch.get('trimmed_auto_count') or 0),
        'excluded_autonomy_unclean': int(audit.get('excluded_unclean') or 0),
        'excluded_autonomy_unaudited': int(audit.get('excluded_unaudited') or 0),
        'existing_relationship_count': len(batch['existing_cognition']['relationship_items']),
    }


def _redact_run_for_log(record):
    """Strip personal cognitive prose from append-only operational run logs."""
    res = record.get('results') if isinstance(record.get('results'), dict) else {}
    redacted_res = {} if not res else {
        'reverify': dict(res.get('reverify') or {}),
        'rejected_ungrounded': int(res.get('rejected_ungrounded') or 0),
        'skipped_duplicates': int(res.get('skipped_duplicates') or 0),
        'cognition_updates': [
            {k: (list(u.get(k) or []) if k == 'evidence_refs' else u.get(k, ''))
             for k in ('kind', 'section', 'item_id', 'evidence_refs', 'requested_status',
                       'governance_outcome', 'effective_status')}
            for u in (res.get('cognition_updates') or []) if isinstance(u, dict)
        ],
        **{k: [dict(i) for i in (res.get(k) or []) if isinstance(i, dict)]
           for k in ('event_revisions', 'event_moves', 'event_closures')},
    }
    out = {k: record.get(k, '') for k in ('run_id', 'started_at', 'finished_at', 'trigger',
                                          'status', 'reason', 'batch_key')}
    out.update(
        policy_version=record.get('policy_version', POLICY_VERSION),
        inputs=dict(record.get('inputs') or {}), results=redacted_res,
        cost_cny=record.get('cost_cny', 0.0),
        **{k: record[k] for k in ('original_cost_cny', 'resumed_from_pending_commit', 'prompt_tokens',
                                  'completion_tokens', 'cached_tokens', 'cache_status', 'duration_ms') if k in record},
    )
    return out
