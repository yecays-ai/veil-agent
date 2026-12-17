"""Dream reply parsing, persistent state and redacted run log serialization."""
import json
from datetime import datetime, timezone

from veil.brain import dream_profile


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
    updates = dream_profile.parse_updates(raw_updates, MAX_COGNITION_UPDATES, _VALID_SECTIONS)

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


def dream_chat_evidence(db, tables, *, memory_id=None, event_id=None):
    """Resolve saved chat citations (not inferred evidence); direct refresh selects only its subjects."""
    from veil.brain.learned_evidence import SOURCE_REF

    refs, latest, stage_chat = {}, {}, {}
    if 'event_ledger' in tables:
        filter_sql = " AND (memory_id=? OR event_id=?)" if memory_id is not None else ""
        for event, memory, raw in db.execute(
                "SELECT event_id,memory_id,payload_json FROM event_ledger WHERE kind='stage-evidence'"
                + filter_sql + " ORDER BY ledger_seq DESC,id DESC LIMIT 1000",
                (memory_id, event_id) if filter_sql else ()):
            try:
                item = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if not isinstance(item, dict) or item.get('kind') != 'chat' or item.get('role') != 'user':
                continue
            cid = item.get('message_id') or item.get('id')
            if not isinstance(cid, str) or not SOURCE_REF.fullmatch(f'chat:{cid}'):
                continue
            ref, stage, text = f'chat:{cid}', item.get('stage_id'), item.get('text')
            if isinstance(stage, str) and isinstance(text, str):
                size = len(text.strip())
                if size > stage_chat.get(stage, (0, None))[0]:
                    stage_chat[stage] = (size, cid)
            if memory:
                refs.setdefault(memory, set()).add(ref)
            if event:
                refs.setdefault('ev:' + event, set()).add(ref)
                if isinstance(text, str) and text.strip():
                    latest.setdefault(event, (ref, text))
    if 'sources' in tables:
        filter_sql = ' AND memory_id=?' if memory_id is not None else ''
        for memory, raw_ref in db.execute(
                "SELECT memory_id,ref FROM sources WHERE kind='chat'" + filter_sql + " LIMIT 2000",
                (memory_id,) if filter_sql else ()):
            raw_ref = str(raw_ref or '').strip()
            ref = raw_ref if raw_ref.startswith('chat:') else f'chat:{raw_ref}'
            if raw_ref and SOURCE_REF.fullmatch(ref):
                refs.setdefault(memory, set()).add(ref)
    return refs, latest, stage_chat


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
