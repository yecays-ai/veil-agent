import hashlib
from datetime import timedelta
"""Dream reply parsing, persistent state and redacted run log serialization."""
import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path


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


def _stored_settings(raw):
    return {key: value for key in DEFAULTS if key in raw
            and (value := _validate_value(key, raw[key])) is not None}


def settings_snapshot(store, role):
    root = getattr(store, 'root', None)
    raw = _load_json_dict(Path(root) / role / 'cognitive-consolidation.json') if root and role else {}
    rev = raw.get('_revision')
    return _stored_settings(raw), rev if type(rev) is int and rev >= 1 else 1


def load_persisted(store, role):
    return settings_snapshot(store, role)[0]


def update_settings(store, role, values, expected_revision):
    current, revision = settings_snapshot(store, role)
    if expected_revision is not None and int(expected_revision) != revision:
        return {'ok': False, 'error': '配置已在其他窗口被更新，请刷新后再保存。',
                'status_code': 409, 'settings_revision': revision, 'settings': settings_from(current)}, None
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
    return {'ok': True, 'settings': settings_from(merged), 'settings_revision': revision,
            'updated': updates, 'rejected': rejected, 'persistence_path': path}, current.get('daily_budget_cny', DEFAULTS['daily_budget_cny'])


def load_state(path):
    raw = _load_json_dict(path)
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


DREAM_WINDOW = timedelta(hours=8)
MAX_COMMIT_ATTEMPTS = 3
POLICY_VERSION = 's6-3.v1'



MAX_RESPONSE_CHARS = 32_000
MAX_COGNITION_UPDATES = 4
_CODE_FENCE = chr(96) * 3
_VALID_SECTIONS = frozenset({'relationship', 'growth', 'facts'})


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
        if not isinstance(row, dict):
            continue
        kind = str(row.get('kind') or 'new').strip()
        section = str(row.get('section') or '').strip()
        body = str(row.get('text') or '').strip()
        reason = str(row.get('reason') or '').strip()
        refs = row.get('evidence_refs')
        if (section not in _VALID_SECTIONS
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
    allowed = {'cognition_updates', 'type'} if parsed.get('type') == 'json_object' else {'cognition_updates'}
    if set(parsed.keys()) - {'importance_proposals', 'experience_candidates', 'event_moves', 'event_closures', 'event_revisions'} != allowed:
        raise ValueError('unexpected_or_missing_top_keys')

    raw_updates = parsed.get('cognition_updates', [])
    if not isinstance(raw_updates, list):
        raise ValueError('invalid_cognition_updates')
    updates = _parse_updates(raw_updates)

    # Phase 4 M3 (Dream): optional, and an empty or missing list is the normal "left it as it was".
    moves, closures, revisions = [], [], []
    for key, out, fields in (('event_moves', moves, ('memory_ref', 'to_event_ref')),
                             ('event_revisions', revisions, ('memory_ref',)),
                             ('event_closures', closures, ('event_ref',))):
        rows = parsed.get(key, [])
        if not isinstance(rows, list):
            raise ValueError('invalid_' + key)
        for row in rows:
            if not isinstance(row, dict):
                continue
            values = {name: str(row.get(name) or '').strip() for name in fields}
            reason = str(row.get('reason') or '').strip()
            if not reason or any(not value for value in values.values()):
                continue
            if key in ('event_moves', 'event_revisions') and isinstance(row.get('story'), str):
                values['story'] = row['story'].strip()
            if key == 'event_closures':
                ref, quote = row.get('evidence_ref'), row.get('evidence_quote')
                if not isinstance(ref, str) or not ref.startswith('chat:') or not isinstance(quote, str) or not quote.strip():
                    continue
                values.update(evidence_ref=ref, evidence_quote=quote)
            out.append({**values, 'reason': reason[:300]})

    return {
        'cognition_updates': updates,
        'event_moves': moves,
        'event_revisions': revisions,
        'event_closures': closures,
    }


def build_run_record(*, run_id, started_at, finished_at, trigger, status, reason,
                     batch_key='', inputs=None, results=None, cost_cny=0.0,
                     original_cost_cny=None, resumed_from_pending_commit=None,
                     prompt_tokens=None, completion_tokens=None,
                     cached_tokens=None, cache_status=None, duration_ms=None):
    rec = {
        'run_id': run_id, 'started_at': started_at, 'finished_at': finished_at,
        'trigger': trigger, 'status': status, 'reason': reason,
        'batch_key': batch_key, 'policy_version': POLICY_VERSION,
        'inputs': inputs if inputs is not None else {},
        'results': results if results is not None else {}, 'cost_cny': cost_cny,
    }
    if original_cost_cny is not None:
        rec['original_cost_cny'] = original_cost_cny
    if resumed_from_pending_commit is not None:
        rec['resumed_from_pending_commit'] = resumed_from_pending_commit
    for key, val in (('prompt_tokens', prompt_tokens), ('completion_tokens', completion_tokens),
                     ('cached_tokens', cached_tokens), ('cache_status', cache_status),
                     ('duration_ms', duration_ms)):
        if val is not None:
            rec[key] = val
    return rec


def inputs_summary_for(batch):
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
        },
        'experience_candidates': [],
    }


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
            'event_revisions': [dict(item) for item in (res.get('event_revisions') or []) if isinstance(item, dict)],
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


def _sha(payload):
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(encoded.encode('ascii')).hexdigest()
