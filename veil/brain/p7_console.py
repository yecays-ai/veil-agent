"""P7-S4 console: Brain status, experience provenance, feedback management, recall diagnostics and health checks.

All functions read the role's existing files and the live consolidator/provider. No network, model
or production-data access; feedback deletion is append-only so backups cannot resurrect removed rows.
"""
from __future__ import annotations

import difflib
import json
from threading import RLock
from datetime import datetime, timedelta, timezone
from pathlib import Path

from veil.brain.experience_feedback import FEEDBACK_TOMBSTONES, ExperienceFeedbackLedger, prune_feedback_state, purge_targets
from veil.brain.storage.brain_lock import write_lock


def _now():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _norm(text):
    return ' '.join(str(text or '').split()).strip().lower()


def _role_dir(hub, cfg):
    store = getattr(hub, 'chat', None)
    store = getattr(store, 'store', None)
    root = getattr(hub, 'data_root', None) or getattr(store, 'root', None)
    if root is None or cfg is None:
        return None
    return Path(root) / str(getattr(cfg, 'id', '') or '')


def _consolidator(hub):
    return getattr(getattr(hub, 'chat', None), 'consolidation', None)


def _ledger(hub):
    ledger = getattr(getattr(hub, 'chat', None), 'experience_feedback', None)
    if ledger is not None:
        return ledger
    cons = _consolidator(hub)
    return getattr(cons, 'feedback_ledger', None) if cons is not None else None


def _candidates(cons):
    if cons is None:
        return []
    return list(cons.all_experience_candidates())


def _state(cons):
    if cons is None:
        return {}
    try:
        return cons._load_state()
    except Exception:
        return {}


def _feedback_rows(hub):
    ledger = _ledger(hub)
    if ledger is None:
        return []
    try:
        return list(ledger.read_all())
    except Exception:
        return []


def _active_feedback(hub):
    ledger = _ledger(hub)
    if ledger is None:
        return []
    try:
        return list(ledger.read_active_rows())
    except Exception:
        return []


def _diff(old, new):
    old_lines = str(old or '').splitlines()
    new_lines = str(new or '').splitlines()
    return list(difflib.unified_diff(old_lines, new_lines, fromfile='旧版', tofile='新版', lineterm=''))[:40]


def _history(cons, target):
    rows = _candidates(cons)
    by_id = {item.get('id'): item for item in rows}
    chain = [target]
    seen = {target.get('id')}
    current = target
    while current.get('supersedes'):
        prior = by_id.get(current['supersedes'])
        if prior is None or prior.get('id') in seen:
            break
        chain.insert(0, prior)
        seen.add(prior.get('id'))
        current = prior
    current = target
    while current.get('superseded_by'):
        nxt = by_id.get(current['superseded_by'])
        if nxt is None or nxt.get('id') in seen:
            break
        chain.append(nxt)
        seen.add(nxt.get('id'))
        current = nxt
    history = []
    for index, item in enumerate(chain):
        prev = chain[index - 1] if index else None
        history.append({
            'id': item.get('id'),
            'status': item.get('status'),
            'experience_type': item.get('experience_type'),
            'promoted_by': item.get('promoted_by'),
            'created_at': item.get('created_at'),
            'updated_at': item.get('updated_at'),
            'guidance': item.get('guidance'),
            'trigger_condition': item.get('trigger_condition'),
            'exceptions': list(item.get('exceptions') or []),
            'supersedes': item.get('supersedes'),
            'superseded_by': item.get('superseded_by'),
            'diff_from_previous': _diff(prev.get('guidance'), item.get('guidance')) if prev else [],
            'trigger_diff_from_previous': _diff(prev.get('trigger_condition'),
                                                item.get('trigger_condition')) if prev else [],
        })
    return history


def experience_detail(hub, exp_id):
    cons = _consolidator(hub)
    try:
        target = next((item for item in _candidates(cons) if item.get('id') == exp_id), None)
    except Exception as exc:
        return {'ok': False, 'error': 'candidate_state_unavailable:' + type(exc).__name__}
    if target is None:
        return {'ok': False, 'error': '经验不存在'}
    ledger = _ledger(hub)
    feedback = [row for row in _active_feedback(hub) if str(row.get('exp_id') or '') == exp_id]
    verification = target.get('verification') if isinstance(target.get('verification'), dict) else {}
    return {
        'ok': True,
        'experience': target,
        'verification': verification,
        'history': _history(cons, target),
        'feedback_summary': {
            'active': len(feedback),
            'positive': sum(1 for row in feedback if row.get('outcome') == 'positive'),
            'negative': sum(1 for row in feedback if row.get('outcome') == 'negative'),
            'reflections': sum(1 for row in feedback if row.get('event_type') == 'reflection'),
            'exposures': sum(1 for row in feedback if row.get('event_type') == 'delivery_sent'),
        },
    }




_FEEDBACK_SYNC_LOCK = RLock()


def _sync_pending_file(hub):
    cfg = getattr(getattr(hub, 'chat', None), 'cfg', None)
    role_dir = _role_dir(hub, cfg)
    return (role_dir / 'experience-feedback-sync-pending.json') if role_dir is not None else None


def _save_sync_pending(path, payload):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def recover_feedback_state(hub):
    """Finish a recorded purge without issuing a new delete."""
    with _FEEDBACK_SYNC_LOCK:
        return _recover_feedback_state(hub)


def _recover_feedback_state(hub, *, force=False):
    path = _sync_pending_file(hub)
    if path is None or not path.is_file():
        return {'ok': True, 'recovered': False}
    payload = _read_json(path)
    if not isinstance(payload, dict) or payload.get('action') != 'purge':
        return {'ok': False, 'recovered': False, 'error': 'invalid_pending_record'}
    try:
        next_at = datetime.fromisoformat(payload['next_at']) if payload.get('next_at') else None
        if not force and next_at and datetime.now().astimezone() < next_at:
            return {'ok': False, 'recovered': False, 'pending': payload, 'error': payload.get('error')}
        cons, ledger = _consolidator(hub), _ledger(hub)
        if cons is None or ledger is None:
            raise RuntimeError('feedback consolidation unavailable')
        selected = set(payload.get('event_ids') or ())
        committed = {row.get('removed_event_id') for row in ledger.read_all(strict=True)
                     if row.get('event_type') == 'feedback_purged'}
        _purge_state_references(cons, selected & committed)
        remaining = selected - committed
        if remaining:
            payload.update(event_ids=sorted(remaining), error='delete_not_committed',
                           next_at=(datetime.now().astimezone() + timedelta(hours=6)).isoformat(timespec='seconds'))
            _save_sync_pending(path, payload)
            return {'ok': False, 'recovered': bool(selected & committed), 'pending': payload,
                    'error': 'delete_not_committed'}
        path.unlink(missing_ok=True)
    except Exception as exc:
        attempts = int(payload.get('attempts') or 0) + 1
        delay = timedelta(minutes=min(360, 10 * 2 ** min(attempts - 1, 6)))
        payload.update(error=type(exc).__name__, attempts=attempts,
                       next_at=(datetime.now().astimezone() + delay).isoformat(timespec='seconds'))
        _save_sync_pending(path, payload)
        return {'ok': False, 'recovered': False, 'error': type(exc).__name__, 'pending': payload}
    return {'ok': True, 'recovered': bool(selected & committed)}


def feedback_view(hub, *, exp_id='', limit=300):
    ledger = _ledger(hub)
    if ledger is None:
        return {'available': False, 'items': [], 'error': '反馈账本尚未接入'}
    pending = _sync_pending_file(hub)
    recover = {'ok': pending is None or not pending.is_file(), 'recovered': False}
    rows = _feedback_rows(hub)
    active_ids = {str(row.get('event_id') or '') for row in _active_feedback(hub)}
    tombstones = {}
    for row in rows:
        target = str(row.get('removed_event_id') or '')
        if target:
            tombstones[target] = row
    items = []
    for row in rows:
        if row.get('event_type') in ('feedback_removed', 'feedback_restored'):
            continue
        if exp_id and str(row.get('exp_id') or '') != exp_id:
            continue
        event_id = str(row.get('event_id') or '')
        tomb = tombstones.get(event_id)
        items.append({
            'event_id': event_id,
            'exp_id': str(row.get('exp_id') or ''),
            'event_type': str(row.get('event_type') or ''),
            'purged_event_id': str(row.get('removed_event_id') or '') if row.get('event_type') == 'feedback_purged' else '',
            'at': str(row.get('at') or ''),
            'request_id': str(row.get('request_id') or ''),
            'outcome': str(row.get('outcome') or ''),
            'stance': str(row.get('stance') or ''),
            'tier': str(row.get('evidence_tier') or ''),
            'trial_id': str(row.get('trial_id') or ''),
            'tool': str(row.get('tool') or ''),
            'state': str(row.get('state') or ''),
            'detail': str(row.get('detail') or row.get('basis') or '')[:240],
            'removed': event_id not in active_ids,
            'removal': ({'at': str(tomb.get('at') or ''), 'actor': str(tomb.get('actor') or ''),
                         'note': str(tomb.get('note') or '')} if tomb else None),
        })
    items.sort(key=lambda item: item.get('at') or '', reverse=True)
    items = items[:max(1, min(1000, int(limit or 300)))]
    return {
        'available': True,
        'sync_pending': not recover['ok'],
        'sync_recovery': recover,
        'items': items,
        'counts': {
            'total': len(items),
            'active': sum(1 for item in items if not item['removed']),
            'removed': sum(1 for item in items if item['removed']),
        },
    }


def _purge_state_references(cons, event_ids):
    """Remove purged feedback IDs from projections and any pending analysis batch."""
    ids = {str(item) for item in (event_ids or ()) if item}
    if not ids:
        return
    with cons.mutex, write_lock(cons.store, cons.cfg.id, timeout=2):
        path = cons._state_file()
        if not path.exists():
            return
        state = json.loads(path.read_text(encoding='utf-8'))
        if not prune_feedback_state(state, ids):
            return
        # Write under the same lock without merging deleted keys back from disk.
        cons.store.replace(cons.state_path(), state)


def purge_feedback(hub, event_ids, *, note=''):
    """Serialize the authorized purge with background projection recovery."""
    with _FEEDBACK_SYNC_LOCK:
        return _purge_feedback(hub, event_ids, note=note)


def _purge_feedback(hub, event_ids, *, note):
    ledger = _ledger(hub)
    if ledger is None:
        return {'ok': False, 'status_code': 503, 'error': '反馈账本尚未接入'}
    path = _sync_pending_file(hub)
    if path is None:
        return {'ok': False, 'status_code': 503, 'error': '反馈同步状态目录尚未接入'}
    previous = _read_json(path) if path.is_file() else {}
    if previous is None or (previous and previous.get('action') != 'purge'):
        return {'ok': False, 'status_code': 503, 'error': '反馈同步状态待人工核实'}
    requested = set(event_ids or ())
    rows = ledger.read_all(strict=ledger.path.exists())
    event_ids = [row['event_id'] for row in rows if row.get('event_id') in requested
                 and row.get('event_type') not in FEEDBACK_TOMBSTONES]
    already = requested & purge_targets(rows, ledger.role).keys()
    if not event_ids and not already:
        return {'ok': False, 'status_code': 404, 'error': '没有可永久删除的反馈记录', 'changed': 0}
    markers = []
    if event_ids:
        ids = set(event_ids).union(previous.get('event_ids') or ())
        # Save only authorized scope before the destructive write.
        try:
            _save_sync_pending(path, {**previous, 'at': _now(), 'action': 'purge',
                                      'event_ids': sorted(ids), 'next_at': ''})
        except OSError:
            return {'ok': False, 'status_code': 503, 'error': '反馈同步状态写入失败，未执行删除'}
        markers = ledger.purge_events(event_ids, note=note)
    result = _recover_feedback_state(hub, force=True)
    if not markers and not already:
        return {'ok': False, 'status_code': 404, 'error': '没有可永久删除的反馈记录',
                'changed': 0}
    state_error = result.get('error', '')
    # A prior request may still lack its tombstone; it is not part of this deletion.
    state_ok = result['ok'] or (result.get('recovered', False) and state_error == 'delete_not_committed')
    return {
        'ok': state_ok,
        'permanent': True,
        'purged': len(markers),
        'changed': len(markers),
        'tombstone_written': True,
        'state_ok': state_ok,
        'retryable': not state_ok,
        'status_code': 200 if state_ok else 503,
        'error': ('' if state_ok else '内容已删除；本机派生状态等待后台同步。'),
        'state_error': state_error,
        'feedback': feedback_view(hub, limit=1000),
    }


def remove_feedback(hub, event_ids, *, action='remove', note=''):
    ledger = _ledger(hub)
    if ledger is None:
        return {'ok': False, 'status_code': 503, 'error': '反馈账本尚未接入'}
    if action == 'purge':
        return purge_feedback(hub, event_ids, note=note)
    if action not in ('remove', 'restore'):
        return {'ok': False, 'status_code': 400, 'error': 'action 只能是 remove / restore / purge'}
    written = ledger.remove_events(event_ids, action=action, note=note)
    return {
        'ok': True,
        'tombstone_written': bool(written),
        'status_code': 200,
        'changed': len(written),
        'feedback': feedback_view(hub, limit=1000),
    }


def recall_diagnostics(hub, *, limit=30):
    """Recent requests with the real P7 slot debug and the ledger rows tied to each request."""
    cfg = getattr(getattr(hub, 'chat', None), 'cfg', None)
    role_dir = _role_dir(hub, cfg)
    if role_dir is None:
        return {'available': False, 'items': []}
    path = role_dir / 'context-log.jsonl'
    rows = [item for item in _read_jsonl(path, limit=5000)
            if isinstance(item.get('p7_experience_hints'), dict)]
    rows = rows[-max(1, min(200, int(limit or 30))):]
    try:
        candidates = {item.get('id'): item for item in _candidates(_consolidator(hub))}
    except Exception:
        candidates = {}
    feedback = _feedback_rows(hub)
    out = []
    for row in reversed(rows):
        debug = row.get('p7_experience_hints') or {}
        request_id = str(row.get('request_id') or '')
        items = []
        for item in debug.get('injected_items') or ():
            exp_id = str(item.get('id') or '')
            cand = candidates.get(exp_id) or {}
            historical_text = str(item.get('guidance') or '')
            historical_trigger = str(item.get('trigger_condition') or '')
            items.append({
                'id': exp_id,
                'trigger_condition': historical_trigger or str(cand.get('trigger_condition') or ''),
                'guidance': historical_text or str(cand.get('guidance') or ''),
                'status': str(item.get('status') or 'unknown'),
                'tier': str(item.get('tier') or ''),
                'match_score': item.get('match_score'),
                'content_source': str(item.get('content_source') or ('current_fallback' if not historical_text else 'injected')),
                'current': {
                    'guidance': str(cand.get('guidance') or ''),
                    'trigger_condition': str(cand.get('trigger_condition') or ''),
                    'status': str(cand.get('status') or ''),
                    'tier': str(cand.get('origin_evidence_tier') or ''),
                    'superseded_by': str(cand.get('superseded_by') or ''),
                },
            })
        ledger_rows = [item for item in feedback if str(item.get('request_id') or '') == request_id]
        out.append({
            'request_id': request_id,
            'time': str(row.get('time') or ''),
            'autonomy_run_id': str(row.get('autonomy_run_id') or ''),
            'status': str(debug.get('status') or 'unknown'),
            'selected': int(debug.get('selected') or 0),
            'used_tokens': int(debug.get('used_tokens') or 0),
            'budget_tokens': int(debug.get('budget_tokens') or 0),
            'provider_selected': int(debug.get('provider_selected') or 0),
            'filter_reasons': list(debug.get('filter_reasons') or ()),
            'candidate_pool': int(debug.get('candidate_pool') or 0),
            'candidates': list(debug.get('candidates') or ())[:60],
            'candidates_truncated': bool(debug.get('candidates_truncated')),
            'item_limit': int(debug.get('item_limit') or 0),
            'injected_items': items,
            'trial': debug.get('trial') if isinstance(debug.get('trial'), dict) else None,
            'delivery': [{
                'event_type': str(item.get('event_type') or ''),
                'exp_id': str(item.get('exp_id') or ''),
                'outcome': str(item.get('outcome') or ''),
                'tool': str(item.get('tool') or ''),
                'state': str(item.get('state') or ''),
                'trial_id': str(item.get('trial_id') or ''),
            } for item in ledger_rows],
        })
    return {'available': True, 'items': out, 'count': len(out)}


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _read_jsonl(path, limit=5000):
    """Bounded tail read: only the last `limit` lines are loaded, not the whole growing log."""
    path = Path(path)
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size <= 0:
        return []
    limit = max(1, min(10000, int(limit or 5000)))
    chunks, newlines, pos = [], 0, size
    try:
        with path.open('rb') as handle:
            while pos > 0 and newlines <= limit:
                step = min(64 * 1024, pos)
                pos -= step
                handle.seek(pos)
                chunk = handle.read(step)
                chunks.append(chunk)
                newlines += chunk.count(b'\n')
    except OSError:
        return []
    data = b''.join(reversed(chunks))
    out = []
    for raw in data.splitlines()[-limit:]:
        try:
            item = json.loads(raw.decode('utf-8', 'replace'))
        except (ValueError, UnicodeError):
            continue
        if isinstance(item, dict):
            out.append(item)
    return out
