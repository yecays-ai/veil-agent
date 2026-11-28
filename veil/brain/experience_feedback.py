"""P7-S3 role-isolated experience feedback ledger, pending-delivery recovery and reflection tool."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
import weakref
from datetime import datetime, timezone
from pathlib import Path

from veil.brain.relationship_semantic import _contains_secret
from veil.brain.storage.brain_lock import write_lock


FEEDBACK_FILENAME = 'experience-feedback.jsonl'
FEEDBACK_SCHEMA_VERSION = 'p7.feedback.v1'
VALID_STANCES = frozenset({'adopt', 'adjust', 'rebut', 'suspend', 'propose_revision'})
VALID_EVIDENCE_REF_RE = re.compile(r'^(memory|event|chat|autonomy|tool|long_task|ongoing):[A-Za-z0-9._:@+-]{1,120}$')

# Low-risk trial guard: any mention of permissions, destructive writes, money, or external side effects
# disqualifies an unverified improvement from automatic single-trial offering.
_HIGH_RISK_TRIAL_RE = re.compile(
    r'(?i)(\b(delete|remove|rm|drop|truncate|wipe|format|pay|payment|purchase|buy|charge|billing|'
    r'install|uninstall|push|deploy|publish|post|tweet|email|mail|send_email|shell|exec|sudo|'
    r'chmod|registry|overwrite|bypass|approve|approval|permission|credential|secret|token|password|'
    r'transfer|money|cny|usd|cost|budget)\b|'
    r'删除|清空|卸载|安装|付款|支付|付费|购买|扣费|推送|部署|发布|发邮件|外部写入|'
    r'覆盖文件|修改系统|注册表|绕过批准|跳过审批|放宽权限|自动确认|提权|转账|密钥|密码)'
)

# Tool schema stays strictly under tool_groups.BUDGET['tool'] (1500 bytes).
EXPERIENCE_REFLECT_TOOL = {
    'type': 'function',
    'function': {
        'name': 'experience_reflect',
        'description': (
            'Record your situational judgment on an injected experience hint '
            '(rebut, suspend, propose_revision, adjust, or adopt) with reasoning. '
            'Writes feedback or an uncertain revision draft only; never alters confirmed entries, '
            'Lan vetoes, or tool permissions.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'experience_id': {'type': 'string', 'description': 'Injected experience ID.'},
                'stance': {
                    'type': 'string',
                    'enum': ['adopt', 'adjust', 'rebut', 'suspend', 'propose_revision'],
                },
                'basis': {'type': 'string', 'description': 'Concrete situational reason (max 400 chars).'},
                'suggested_exception': {'type': 'string', 'description': 'Optional exception condition.'},
                'suggested_guidance': {'type': 'string', 'description': 'Optional revised guidance draft.'},
                'evidence_refs': {
                    'type': 'array',
                    'items': {'type': 'string'},
                    'description': 'Optional verifiable refs (chat:/memory:/event:/tool:/autonomy:/ongoing:).',
                },
            },
            'required': ['experience_id', 'stance', 'basis'],
            'additionalProperties': False,
        },
    },
}


def _now():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _parse_dt(value):
    text = str(value or '').strip()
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


def _sanitize_text(value, limit=300):
    text = ''.join(ch for ch in str(value or '') if ch in '\n\t' or ord(ch) >= 32).strip()
    if not text:
        return ''
    if _contains_secret(text):
        return '[redacted]'
    return text[:limit]


def _sanitize_refs(refs, limit=8):
    out = []
    seen = set()
    for item in refs or ():
        if not isinstance(item, str):
            continue
        ref = item.strip()
        if not ref or ref in seen or not VALID_EVIDENCE_REF_RE.fullmatch(ref):
            continue
        seen.add(ref)
        out.append(ref)
        if len(out) >= limit:
            break
    return out


def make_idem_key(request_id, exp_id, event_type, result_id):
    return f'{str(request_id or "").strip()}|{str(exp_id or "").strip()}|{str(event_type or "").strip()}|{str(result_id or "").strip()}'


def is_low_risk_trial(candidate):
    """Return True only when an unverified improvement is strictly low-risk and side-effect free."""
    if not isinstance(candidate, dict):
        return False
    if candidate.get('experience_type') != 'unverified_improvement':
        return False
    if candidate.get('status') != 'uncertain':
        return False
    risk = str(candidate.get('risk_level') or 'low').strip().lower()
    if risk and risk != 'low':
        return False
    if candidate.get('requires_permission') or candidate.get('requires_cost') or candidate.get('external_side_effect'):
        return False
    try:
        from veil.autonomy.delegate_agent import READ_ONLY_TOOLS
        trial_tool = str(candidate.get('trial_tool') or '').strip()
        if not trial_tool or trial_tool not in READ_ONLY_TOOLS:
            return False
    except Exception:
        return False
    combined = ' '.join(str(candidate.get(k) or '') for k in ('trigger_condition', 'guidance', 'reason'))
    if not combined.strip() or _HIGH_RISK_TRIAL_RE.search(combined):
        return False
    return True


def _read_jsonl_safe(path: Path):
    """Read complete JSON object lines, ignoring any truncated trailing crash fragment."""
    if not path.is_file():
        return []
    rows = []
    try:
        with path.open('r', encoding='utf-8', errors='replace') as handle:
            for raw in handle:
                line = raw.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    rows.append(item)
    except OSError:
        return []
    return rows


class ExperienceFeedbackLedger:
    """Atomic, idempotent, crash-recoverable feedback ledger per role."""

    _ROLE_LOCKS = weakref.WeakValueDictionary()
    _ROLE_LOCKS_MUTEX = threading.Lock()

    def __init__(self, store, role, *, now_fn=None):
        self.store = store
        self.role = str(role)
        self._now = now_fn or _now
        self._started_at = _parse_dt(self._now())
        lock_key = (os.path.normcase(os.path.abspath(str(store.root))), self.role)
        with self._ROLE_LOCKS_MUTEX:
            self._mutex = self._ROLE_LOCKS.setdefault(lock_key, threading.RLock())
        self._scan_cache = None

    @property
    def role_dir(self) -> Path:
        return Path(self.store.root) / self.role

    @property
    def path(self) -> Path:
        return self.role_dir / FEEDBACK_FILENAME

    @staticmethod
    def _row_keys(row, keys, reserved):
        key = row.get('idem_key')
        if isinstance(key, str) and key:
            keys.add(key)
        else:
            keys.add(make_idem_key(
                row.get('request_id'), row.get('exp_id'),
                row.get('event_type'), row.get('result_id'),
            ))
        if (row.get('event_type') in ('trial_reserved', 'trial_started', 'trial_delivered', 'trial_outcome')
                and row.get('exp_id')):
            reserved.add(str(row.get('exp_id')))
        if row.get('event_type') == 'trial_cancelled' and row.get('trial_id'):
            # Cancellation releases the reservation but keeps all other trial rows intact.
            cancelled = row.get('exp_id')
            if cancelled:
                reserved.discard(str(cancelled))

    def _scan_new_rows_locked(self, path, offset, keys, reserved):
        try:
            with path.open('rb') as handle:
                handle.seek(offset)
                data = handle.read()
        except OSError:
            return offset
        consumed = offset
        for raw in data.splitlines(keepends=True):
            if not raw.endswith(b'\n'):
                break
            consumed += len(raw)
            try:
                row = json.loads(raw.decode('utf-8', 'replace'))
            except ValueError:
                continue
            if isinstance(row, dict):
                self._row_keys(row, keys, reserved)
        return consumed

    @staticmethod
    def _prefix_sha(path, length):
        if length <= 0:
            return ''
        try:
            with path.open('rb') as handle:
                return hashlib.sha256(handle.read(length)).hexdigest()
        except OSError:
            return ''

    def _scan_state_locked(self):
        """Incrementally rebuild idempotency keys from only the appended tail of the ledger."""
        path = self.path
        try:
            size = path.stat().st_size if path.is_file() else 0
        except OSError:
            size = 0
        cache = self._scan_cache
        keys, reserved = set(), set()
        offset = 0
        if (isinstance(cache, dict) and size >= cache.get('offset', 0)
                and cache.get('offset', 0) > 0):
            sig = self._prefix_sha(path, cache.get('head_len', 0))
            if sig == cache.get('head_sha'):
                offset = int(cache['offset'])
                keys = cache.get('keys') if isinstance(cache.get('keys'), set) else set()
                reserved = cache.get('reserved') if isinstance(cache.get('reserved'), set) else set()
        consumed = self._scan_new_rows_locked(path, offset, keys, reserved)
        head_len = min(consumed, 4096)
        self._scan_cache = {
            'offset': consumed,
            'head_len': head_len,
            'head_sha': self._prefix_sha(path, head_len),
            'keys': keys,
            'reserved': reserved,
        }
        return keys, reserved

    def _existing_keys_locked(self):
        return self._scan_state_locked()[0]

    def _reserved_trial_exp_ids_locked(self):
        """Exp IDs whose current trial was reserved/started/delivered, excluding cancelled ones."""
        return self._scan_state_locked()[1]

    def _append_records(self, records, *, reject_trial_exp_ids=(), prelocked=False):
        """Append under the role write lock (or under a caller-held write lock)."""
        if not records:
            return []
        if prelocked:
            return self._append_records_locked(records, reject_trial_exp_ids=reject_trial_exp_ids)
        with write_lock(self.store, self.role):
            return self._append_records_locked(records, reject_trial_exp_ids=reject_trial_exp_ids)

    def _append_records_locked(self, records, *, reject_trial_exp_ids=()):
        """Atomically append deduplicated records; the caller holds the role write lock."""
        if not records:
            return []
        self.role_dir.mkdir(parents=True, exist_ok=True)
        written = []
        with self._mutex:
            seen, reserved = self._scan_state_locked()
            if reserved & {str(e) for e in reject_trial_exp_ids if e}:
                return []
            to_write = []
            pending_keys, pending_reserved, pending_release = set(), set(), set()
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                req_id = str(rec.get('request_id') or '').strip()
                exp_id = str(rec.get('exp_id') or '').strip()
                ev_type = str(rec.get('event_type') or '').strip()
                res_id = str(rec.get('result_id') or '').strip()
                if not ev_type or not res_id:
                    continue
                idem_key = make_idem_key(req_id, exp_id, ev_type, res_id)
                if idem_key in seen or idem_key in pending_keys:
                    continue
                pending_keys.add(idem_key)
                if ev_type in ('trial_reserved', 'trial_started', 'trial_delivered', 'trial_outcome') and exp_id:
                    pending_reserved.add(exp_id)
                elif ev_type == 'trial_cancelled' and exp_id:
                    pending_release.add(exp_id)
                event_id = str(rec.get('event_id') or '').strip()
                if not event_id:
                    event_id = 'fb-' + hashlib.sha256(idem_key.encode('utf-8')).hexdigest()[:16]
                payload = {
                    'schema_version': FEEDBACK_SCHEMA_VERSION,
                    'event_id': event_id,
                    'idem_key': idem_key,
                    'at': str(rec.get('at') or self._now()),
                    'role': self.role,
                    'request_id': req_id,
                    'exp_id': exp_id,
                    'event_type': ev_type,
                    'result_id': res_id,
                }
                for key, value in rec.items():
                    if key in payload:
                        continue
                    payload[key] = value
                to_write.append(payload)
            if not to_write:
                return []
            # Rewrite/append cleanly: ensure existing file ends with newline before appending
            # and fsync so power/process loss never loses committed records.
            need_prefix_nl = False
            if self.path.is_file() and self.path.stat().st_size > 0:
                try:
                    with self.path.open('rb') as check:
                        check.seek(-1, os.SEEK_END)
                        need_prefix_nl = check.read(1) != b'\n'
                except OSError:
                    need_prefix_nl = False
            chunk = ('\n' if need_prefix_nl else '') + ''.join(
                json.dumps(item, ensure_ascii=False, separators=(',', ':')) + '\n'
                for item in to_write
            )
            with self.path.open('a', encoding='utf-8') as handle:
                handle.write(chunk)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            seen.update(pending_keys)
            reserved.update(pending_reserved)
            reserved.difference_update(pending_release)
            try:
                new_offset = self.path.stat().st_size
            except OSError:
                new_offset = self._scan_cache.get('offset', 0) if isinstance(self._scan_cache, dict) else 0
            head_len = min(new_offset, 4096)
            self._scan_cache = {
                'offset': new_offset,
                'head_len': head_len,
                'head_sha': self._prefix_sha(self.path, head_len),
                'keys': seen,
                'reserved': reserved,
            }
            written = to_write
        return written

    def reserve_trial(self, *, trial_id, exp_id):
        """Atomically claim the one trial opportunity for a candidate."""
        tid, eid = str(trial_id or '').strip(), str(exp_id or '').strip()
        if not tid or not eid:
            return False
        return bool(self._append_records([{
            'request_id': '', 'exp_id': eid, 'event_type': 'trial_reserved',
            'result_id': f'trial:{tid}:reserved', 'trial_id': tid,
        }], reject_trial_exp_ids=(eid,)))

    def cancel_trial_reservation(self, trial):
        if not isinstance(trial, dict):
            return []
        tid = str(trial.get('trial_id') or '')
        eid = str(trial.get('experience_id') or '')
        if not tid or not eid:
            return []
        return self._append_records([{
            'request_id': '', 'exp_id': eid, 'event_type': 'trial_cancelled',
            'result_id': f'trial:{tid}:cancelled', 'trial_id': tid,
        }])

    def read_all(self):
        with self._mutex:
            return _read_jsonl_safe(self.path)

    @staticmethod
    def _removal_state(rows):
        """Map removed event_id -> latest action ('removed' or 'restored')."""
        state = {}
        for row in rows or ():
            kind = str(row.get('event_type') or '')
            target = str(row.get('removed_event_id') or '')
            if not target:
                continue
            if kind in ('feedback_removed', 'feedback_purged'):
                state[target] = 'removed'
            elif kind == 'feedback_restored':
                state[target] = 'restored'
        return state

    def read_active_rows(self):
        """Feedback rows that still participate in statistics; removals are append-only tombstones."""
        rows = self.read_all()
        state = self._removal_state(rows)
        return [row for row in rows
                if row.get('event_type') not in ('feedback_removed', 'feedback_purged', 'feedback_restored')
                and state.get(str(row.get('event_id') or ''), 'active') != 'removed']

    def remove_events(self, event_ids, *, action='remove', note=''):
        """Append a tombstone (remove) or a restore record for existing feedback events."""
        if action not in ('remove', 'restore'):
            return []
        wanted = [str(item) for item in (event_ids or ()) if item]
        if not wanted:
            return []
        rows = self.read_all()
        by_id = {str(row.get('event_id') or ''): row for row in rows if isinstance(row, dict)}
        state = self._removal_state(rows)
        stamp = self._now()
        records = []
        for event_id in dict.fromkeys(wanted):
            row = by_id.get(event_id)
            if row is None:
                continue
            current = state.get(event_id, 'active')
            if action == 'remove' and current == 'removed':
                continue
            if action == 'restore' and current != 'removed':
                continue
            records.append({
                'request_id': '',
                'exp_id': str(row.get('exp_id') or ''),
                'event_type': 'feedback_removed' if action == 'remove' else 'feedback_restored',
                'result_id': f'{action}:{event_id}:{uuid.uuid4().hex[:10]}',
                'removed_event_id': event_id,
                'removed_event_type': str(row.get('event_type') or ''),
                'actor': 'lan',
                'note': _sanitize_text(note, 200),
                'at': stamp,
            })
        return self._append_records(records)


    def purge_events(self, event_ids, *, note=''):
        """Permanently remove feedback rows and rewrite the ledger atomically.

        A `feedback_purged` marker (no original content) remains so backup restore and later
        syncs cannot resurrect the deleted rows.
        """
        wanted = {str(item) for item in (event_ids or ()) if item}
        if not wanted:
            return []
        self.role_dir.mkdir(parents=True, exist_ok=True)
        markers = []
        with write_lock(self.store, self.role), self._mutex:
            rows = _read_jsonl_safe(self.path)
            targets = [row for row in rows if str(row.get('event_id') or '') in wanted]
            if not targets:
                return []
            target_ids = {str(row.get('event_id') or '') for row in targets}
            keep = [row for row in rows
                    if str(row.get('event_id') or '') not in target_ids
                    and str(row.get('removed_event_id') or '') not in target_ids]
            stamp = self._now()
            for row in targets:
                event_id = str(row.get('event_id') or '')
                markers.append({
                    'schema_version': FEEDBACK_SCHEMA_VERSION,
                    'event_id': 'fb-purge-' + hashlib.sha256(event_id.encode('utf-8')).hexdigest()[:16],
                    'idem_key': make_idem_key('', str(row.get('exp_id') or ''), 'feedback_purged', event_id),
                    'at': stamp, 'role': self.role, 'request_id': '',
                    'exp_id': str(row.get('exp_id') or ''),
                    'event_type': 'feedback_purged',
                    'result_id': f'purge:{event_id}',
                    'removed_event_id': event_id,
                    'removed_event_type': str(row.get('event_type') or ''),
                    'actor': 'lan',
                    'note': _sanitize_text(note, 200),
                })
            text = ''.join(json.dumps(item, ensure_ascii=False, separators=(',', ':')) + '\n'
                           for item in [*keep, *markers])
            temporary = self.path.with_name(f'.{self.path.name}.purge-{uuid.uuid4().hex}')
            with temporary.open('w', encoding='utf-8') as handle:
                handle.write(text)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(temporary, self.path)
            self._scan_cache = None
        return markers

    def record_pending_delivery(self, *, request_id, session_key='', entry_mode='chat',
                                injected=(), trial=None, autonomy_run_id=''):
        """Write pending_delivery records BEFORE the model call (idempotent on request_id+exp_id)."""
        req_id = str(request_id or '').strip()
        if not req_id:
            return []
        stamp = self._now()
        records = []
        for item in injected or ():
            if isinstance(item, str):
                exp_id, score, domain, exp_type = item, None, '', ''
            elif isinstance(item, dict):
                exp_id = str(item.get('id') or item.get('exp_id') or '').strip()
                score = item.get('match_score')
                domain = str(item.get('domain') or '')
                exp_type = str(item.get('experience_type') or '')
            else:
                continue
            if not exp_id:
                continue
            records.append({
                'at': stamp,
                'request_id': req_id,
                'exp_id': exp_id,
                'event_type': 'pending_delivery',
                'result_id': 'delivery',
                'session_key': str(session_key or ''),
                'entry_mode': str(entry_mode or 'chat'),
                'autonomy_run_id': str(autonomy_run_id or ''),
                'match_score': round(float(score), 6) if isinstance(score, (int, float)) else None,
                'domain': domain,
                'experience_type': exp_type,
            })
        if isinstance(trial, dict) and trial.get('trial_id') and trial.get('experience_id'):
            trial_id = str(trial['trial_id'])
            exp_id = str(trial['experience_id'])
            records.append({
                'at': stamp,
                'request_id': req_id,
                'exp_id': exp_id,
                'event_type': 'trial_started',
                'result_id': f'trial:{trial_id}',
                'trial_id': trial_id,
                'session_key': str(session_key or ''),
                'entry_mode': str(entry_mode or 'chat'),
                'autonomy_run_id': str(autonomy_run_id or ''),
                'plan': _sanitize_text(trial.get('guidance') or trial.get('plan') or '', 240),
                'risk_level': 'low',
            })
        return self._append_records(records)

    def confirm_delivery(self, *, request_id, session_key='', entry_mode='chat',
                         injected=(), trial=None, tool_summaries=(), autonomy_run_id='',
                         reconciled=False):
        """Mark pending deliveries as sent and attach objective tool/trial outcomes."""
        req_id = str(request_id or '').strip()
        if not req_id:
            return []
        stamp = self._now()
        records = []
        exp_ids = []
        for item in injected or ():
            exp_id = item if isinstance(item, str) else (
                str(item.get('id') or item.get('exp_id') or '').strip() if isinstance(item, dict) else ''
            )
            if exp_id and exp_id not in exp_ids:
                exp_ids.append(exp_id)
                records.append({
                    'at': stamp,
                    'request_id': req_id,
                    'exp_id': exp_id,
                    'event_type': 'delivery_sent',
                    'result_id': 'delivery',
                    'session_key': str(session_key or ''),
                    'entry_mode': str(entry_mode or 'chat'),
                    'autonomy_run_id': str(autonomy_run_id or ''),
                    'reconciled': bool(reconciled),
                })

        # Tool results are evidence only when the executor supplied an explicit experience/trial link.
        _PLUMBING_TOOLS = {'expand_capability', 'experience_reflect', 'send_message', 'stay_silent', 'reply_later'}
        trial_id = str(trial.get('trial_id') or '') if isinstance(trial, dict) else ''
        trial_exp_id = str(trial.get('experience_id') or '') if isinstance(trial, dict) else ''
        tool_positives = 0
        tool_negatives = 0
        tool_refs = []
        for idx, summary in enumerate(tool_summaries or ()):
            if not isinstance(summary, dict):
                continue
            tool_name = str(summary.get('tool') or '').strip()
            if not tool_name or tool_name in _PLUMBING_TOOLS:
                continue
            state_str = str(summary.get('state') or '').strip()
            call_id = str(summary.get('call_id') or summary.get('id') or f'{req_id}:t{idx}')
            is_ok = state_str == '成功'
            is_failure = state_str in ('失败', '出错', '结果不确定')
            if not is_ok and not is_failure:
                continue
            outcome = 'positive' if is_ok else 'negative'
            if is_ok:
                tool_positives += 1
            else:
                tool_negatives += 1
            ref = f'tool:{call_id}'
            if VALID_EVIDENCE_REF_RE.fullmatch(ref):
                tool_refs.append(ref)
            run_key = str(autonomy_run_id or req_id or call_id)
            linked_ids = summary.get('experience_ids')
            target_exp_ids = [str(e) for e in (linked_ids or ()) if str(e) in exp_ids]
            for exp_id in target_exp_ids:
                records.append({
                    'at': stamp,
                    'request_id': req_id,
                    'exp_id': exp_id,
                    'event_type': 'tool_outcome',
                    'result_id': f'tool:{call_id}',
                    'tool': tool_name[:80],
                    'state': state_str[:40],
                    'outcome': outcome,
                    'evidence_tier': 'L2_objective_action',
                    'evidence_ref': ref if VALID_EVIDENCE_REF_RE.fullmatch(ref) else '',
                    'checkpoint_verified': bool(summary.get('checkpoint_verified', False)),
                    'session_key': str(session_key or ''),
                    'autonomy_run_id': str(autonomy_run_id or ''),
                    'run_key': run_key,
                })

        if trial_id and trial_exp_id:
            records.append({
                'at': stamp,
                'request_id': req_id,
                'exp_id': trial_exp_id,
                'event_type': 'trial_delivered',
                'result_id': f'trial:{trial_id}:delivered',
                'trial_id': trial_id,
                'session_key': str(session_key or ''),
                'entry_mode': str(entry_mode or 'chat'),
                'autonomy_run_id': str(autonomy_run_id or ''),
                'reconciled': bool(reconciled),
            })
            linked_trial = [s for s in (tool_summaries or ()) if isinstance(s, dict)
                            and str(s.get('trial_id') or '') == trial_id]
            linked_states = [str(s.get('state') or '') for s in linked_trial]
            linked_refs = []
            for idx, item in enumerate(linked_trial):
                call_id = str(item.get('call_id') or item.get('id') or f'{req_id}:trial:{idx}')
                ref = f'tool:{call_id}'
                if VALID_EVIDENCE_REF_RE.fullmatch(ref):
                    linked_refs.append(ref)
            trial_positives = sum(state == '成功' for state in linked_states)
            trial_negatives = sum(state in ('失败', '出错', '结果不确定') for state in linked_states)
            if trial_positives or trial_negatives:
                trial_outcome = 'negative' if trial_negatives else 'positive'
                records.append({
                    'at': stamp,
                    'request_id': req_id,
                    'exp_id': trial_exp_id,
                    'event_type': 'trial_outcome',
                    'result_id': f'trial:{trial_id}:l2:{req_id}',
                    'trial_id': trial_id,
                    'outcome': trial_outcome,
                    'evidence_tier': 'L2_objective_action',
                    'evidence_refs': linked_refs[:6],
                    'run_key': str(autonomy_run_id or req_id),
                    'detail': f'tools ok={trial_positives}, failed={trial_negatives}',
                })
        return self._append_records(records)

    def cancel_delivery(self, *, request_id, injected=(), trial=None, reconciled=False):
        """Mark pending deliveries as cancelled so undelivered turns never count as exposures."""
        req_id = str(request_id or '').strip()
        if not req_id:
            return []
        stamp = self._now()
        records = []
        for item in injected or ():
            exp_id = item if isinstance(item, str) else (
                str(item.get('id') or item.get('exp_id') or '').strip() if isinstance(item, dict) else ''
            )
            if not exp_id:
                continue
            records.append({
                'at': stamp,
                'request_id': req_id,
                'exp_id': exp_id,
                'event_type': 'delivery_cancelled',
                'result_id': 'delivery',
                'reconciled': bool(reconciled),
            })
        if isinstance(trial, dict) and trial.get('trial_id') and trial.get('experience_id'):
            trial_id = str(trial['trial_id'])
            records.append({
                'at': stamp,
                'request_id': req_id,
                'exp_id': str(trial['experience_id']),
                'event_type': 'trial_cancelled',
                'result_id': f'trial:{trial_id}:cancelled',
                'trial_id': trial_id,
                'reconciled': bool(reconciled),
            })
        return self._append_records(records)

    def record_reflection(self, *, request_id, exp_id, stance, basis, result_id='',
                          suggested_exception='', suggested_guidance='', evidence_refs=(),
                          session_key='', revision_draft_id='', prelocked=False):
        op_id = str(result_id or uuid.uuid4().hex[:12])
        return self._append_records([{
            'request_id': str(request_id or ''),
            'exp_id': str(exp_id or ''),
            'event_type': 'reflection',
            'result_id': f'reflect:{op_id}',
            'stance': str(stance or ''),
            'basis': _sanitize_text(basis, 400),
            'suggested_exception': _sanitize_text(suggested_exception, 120),
            'suggested_guidance': _sanitize_text(suggested_guidance, 400),
            'evidence_refs': _sanitize_refs(evidence_refs),
            'session_key': str(session_key or ''),
            'revision_draft_id': str(revision_draft_id or ''),
        }], prelocked=prelocked)

    def record_commitment_outcome(self, *, request_id='', exp_ids=(), item_id, status,
                                  text='', outcome='positive', evidence_tier='L2_objective_action',
                                  session_key='', result_suffix=''):
        cid = str(item_id or '').strip()
        if not cid:
            return []
        targets = [str(e) for e in (exp_ids or ()) if e]
        if not targets:
            return []
        suffix = f':{result_suffix}' if result_suffix else ''
        res_id = f'ongoing:{cid}:{status}{suffix}'
        ref = f'ongoing:{cid}'
        records = []
        for exp_id in targets:
            records.append({
                'request_id': str(request_id or ''),
                'exp_id': exp_id,
                'event_type': 'commitment_outcome',
                'result_id': res_id,
                'item_id': cid,
                'status': str(status or ''),
                'text': _sanitize_text(text, 200),
                'outcome': 'positive' if outcome == 'positive' else 'negative',
                'evidence_tier': str(evidence_tier or 'L2_objective_action'),
                'evidence_ref': ref if VALID_EVIDENCE_REF_RE.fullmatch(ref) else '',
                'session_key': str(session_key or ''),
                'run_key': str(session_key or request_id or cid),
            })
        return self._append_records(records)

    def record_autonomy_outcome(self, *, request_id='', autonomy_run_id, clean, result,
                                tools=(), injected_exp_ids=()):
        run_id = str(autonomy_run_id or '').strip()
        if not run_id:
            return []
        ok_tools = [t for t in (tools or ()) if isinstance(t, dict) and t.get('state') == '成功']
        failed_tools = [t for t in (tools or ()) if isinstance(t, dict) and t.get('state') != '成功']
        # Tool events carry objective outcomes; the autonomy summary must not count them twice.
        outcome = 'neutral' if (ok_tools or failed_tools) else (
            'negative' if not clean else 'neutral'
        )
        tier = 'L2_objective_action' if (clean and (ok_tools or failed_tools)) else (
            'L3_autonomy_reflection' if clean else 'L4_self_eval'
        )
        targets = [str(e) for e in (injected_exp_ids or ()) if e]
        if not targets:
            # No experience shaped this run: keep the ledger free of placeholder '*' rows.
            return []
        ref = f'autonomy:{run_id}'
        records = []
        for exp_id in targets:
            records.append({
                'request_id': str(request_id or ''),
                'exp_id': exp_id,
                'event_type': 'autonomy_outcome',
                'result_id': f'autonomy:{run_id}',
                'autonomy_run_id': run_id,
                'clean': bool(clean),
                'result': str(result or ''),
                'ok_tool_count': len(ok_tools),
                'failed_tool_count': len(failed_tools),
                'outcome': outcome,
                'evidence_tier': tier,
                'evidence_ref': ref if VALID_EVIDENCE_REF_RE.fullmatch(ref) else '',
                'run_key': run_id,
            })
        return self._append_records(records)

    def record_trial_outcome(self, *, trial_id, exp_id, outcome, evidence_tier='L2_objective_action',
                             request_id='', evidence_refs=(), run_key='', detail='', result_suffix=''):
        tid = str(trial_id or '').strip()
        eid = str(exp_id or '').strip()
        if not tid or not eid or outcome not in ('positive', 'negative'):
            return []
        suffix = f':{result_suffix}' if result_suffix else (f':{run_key}' if run_key else '')
        return self._append_records([{
            'request_id': str(request_id or ''),
            'exp_id': eid,
            'event_type': 'trial_outcome',
            'result_id': f'trial:{tid}:{outcome}{suffix}',
            'trial_id': tid,
            'outcome': outcome,
            'evidence_tier': str(evidence_tier or 'L2_objective_action'),
            'evidence_refs': _sanitize_refs(evidence_refs),
            'run_key': str(run_key or request_id or tid),
            'detail': _sanitize_text(detail, 240),
        }])

    def record_user_decision(self, *, exp_id, action, decided_at='', note=''):
        eid = str(exp_id or '').strip()
        if not eid or action not in ('confirm', 'veto', 'outdated', 'restore'):
            return []
        stamp = str(decided_at or self._now())
        outcome = 'positive' if action in ('confirm', 'restore') else 'negative'
        return self._append_records([{
            'at': stamp,
            'request_id': '',
            'exp_id': eid,
            'event_type': 'user_decision',
            'result_id': f'decision:{stamp}:{action}',
            'action': action,
            'outcome': outcome,
            'evidence_tier': 'L1_user_feedback',
            'note': _sanitize_text(note, 200),
        }])

    def _delivery_truth(self, request_ids, autonomy_run_ids):
        """Check ground-truth delivery facts from chat.jsonl, autonomy.jsonl and tools.jsonl."""
        delivered_reqs = set()
        failed_reqs = set()
        delivered_auto = set()
        if not request_ids and not autonomy_run_ids:
            return delivered_reqs, failed_reqs, delivered_auto

        if request_ids:
            for row in _read_jsonl_safe(self.role_dir / 'chat.jsonl'):
                req = str(row.get('request_id') or '')
                if req not in request_ids:
                    continue
                if row.get('role') == 'assistant' and not (row.get('deleted') or row.get('withdrawn') or row.get('retracted')):
                    delivered_reqs.add(req)
            for row in _read_jsonl_safe(self.role_dir / 'tools.jsonl'):
                req = str(row.get('request_id') or '')
                if req not in request_ids:
                    continue
                if row.get('tool') == 'send_message' and row.get('state') == '成功':
                    delivered_reqs.add(req)
            for row in _read_jsonl_safe(self.role_dir / 'message-processing.jsonl'):
                req = str(row.get('request_id') or '')
                if req in request_ids and row.get('state') == 'failed':
                    failed_reqs.add(req)

        if autonomy_run_ids:
            for row in _read_jsonl_safe(self.role_dir / 'autonomy.jsonl'):
                started = str(row.get('started_at') or '')
                if started not in autonomy_run_ids:
                    continue
                audit = row.get('output_audit') if isinstance(row.get('output_audit'), dict) else {}
                if (row.get('result') in ('成功', '完成') and audit.get('clean') is True
                        and (row.get('reply_delivered') is True or row.get('message_id'))):
                    delivered_auto.add(started)
        return delivered_reqs, failed_reqs, delivered_auto

    def reconcile_pending_deliveries(self, *, active_request_ids=(), stale_seconds=600, force_stale=False):
        """Resolve orphaned pending_delivery and trial_started records after crashes or restarts."""
        rows = self.read_all()
        if not rows:
            return {'checked': 0, 'sent': 0, 'cancelled': 0, 'still_pending': 0}
        active = {str(item) for item in (active_request_ids or ()) if item}
        pending_deliveries = {}
        finalized_deliveries = set()
        pending_trials = {}
        finalized_trials = set()
        for row in rows:
            ev = row.get('event_type')
            req = str(row.get('request_id') or '')
            eid = str(row.get('exp_id') or '')
            if ev == 'pending_delivery' and req and eid:
                pending_deliveries[(req, eid)] = row
            elif ev in ('delivery_sent', 'delivery_cancelled') and req and eid:
                finalized_deliveries.add((req, eid))
            elif ev == 'trial_started' and row.get('trial_id'):
                pending_trials[str(row['trial_id'])] = row
            elif ev in ('trial_delivered', 'trial_cancelled') and row.get('trial_id'):
                finalized_trials.add(str(row['trial_id']))

        unresolved = {k: v for k, v in pending_deliveries.items() if k not in finalized_deliveries}
        unresolved_trials = {k: v for k, v in pending_trials.items() if k not in finalized_trials}
        if not unresolved and not unresolved_trials:
            return {'checked': 0, 'sent': 0, 'cancelled': 0, 'still_pending': 0}

        req_ids = {k[0] for k in unresolved} | {str(v.get('request_id') or '') for v in unresolved_trials.values()}
        req_ids.discard('')
        auto_ids = {str(v.get('autonomy_run_id') or '') for v in unresolved.values()} | {
            str(v.get('autonomy_run_id') or '') for v in unresolved_trials.values()
        }
        auto_ids.discard('')
        delivered_reqs, failed_reqs, delivered_auto = self._delivery_truth(req_ids, auto_ids)

        now_dt = _parse_dt(self._now())
        to_write = []
        sent_count = 0
        cancelled_count = 0
        still_pending = 0
        stamp = self._now()
        recovered = []

        def is_stale(row):
            if force_stale:
                return True
            row_dt = _parse_dt(row.get('at'))
            if now_dt is None or row_dt is None:
                return False
            # A long request in this process is active even if a caller forgot to pass its ID.
            # Only entries inherited from an earlier process are crash orphans eligible for timeout.
            if self._started_at is None or row_dt >= self._started_at:
                return False
            return (now_dt - row_dt).total_seconds() >= max(0, int(stale_seconds))

        for (req, eid), row in unresolved.items():
            if req in active:
                still_pending += 1
                continue
            auto_id = str(row.get('autonomy_run_id') or '')
            if req in delivered_reqs or (auto_id and auto_id in delivered_auto):
                to_write.append({
                    'at': stamp, 'request_id': req, 'exp_id': eid,
                    'event_type': 'delivery_sent', 'result_id': 'delivery',
                    'session_key': str(row.get('session_key') or ''),
                    'entry_mode': str(row.get('entry_mode') or 'chat'),
                    'autonomy_run_id': auto_id,
                    'reconciled': True,
                })
                sent_count += 1
                recovered.append((req, row, None))
            elif req in failed_reqs or is_stale(row):
                to_write.append({
                    'at': stamp, 'request_id': req, 'exp_id': eid,
                    'event_type': 'delivery_cancelled', 'result_id': 'delivery',
                    'reconciled': True,
                })
                cancelled_count += 1
            else:
                still_pending += 1

        for tid, row in unresolved_trials.items():
            req = str(row.get('request_id') or '')
            if req in active:
                continue
            auto_id = str(row.get('autonomy_run_id') or '')
            if req in delivered_reqs or (auto_id and auto_id in delivered_auto):
                to_write.append({
                    'at': stamp, 'request_id': req, 'exp_id': str(row.get('exp_id') or ''),
                    'event_type': 'trial_delivered', 'result_id': f'trial:{tid}:delivered',
                    'trial_id': tid, 'reconciled': True,
                })
                recovered.append((req, row, {'trial_id': tid, 'experience_id': str(row.get('exp_id') or '')}))
            elif req in failed_reqs or is_stale(row):
                to_write.append({
                    'at': stamp, 'request_id': req, 'exp_id': str(row.get('exp_id') or ''),
                    'event_type': 'trial_cancelled', 'result_id': f'trial:{tid}:cancelled',
                    'trial_id': tid, 'reconciled': True,
                })

        self._append_records(to_write)
        # A crash after autonomy.jsonl was committed but before its feedback write must not lose
        # the run's objective outcome. Rebuild it idempotently from the persisted run row.
        self._recover_autonomy_outcomes(auto_ids)
        tool_rows = _read_jsonl_safe(self.role_dir / 'tools.jsonl')
        for req, row, trial in recovered:
            summaries = [item for item in tool_rows if str(item.get('request_id') or '') == req]
            if summaries:
                self.confirm_delivery(
                    request_id=req,
                    session_key=str(row.get('session_key') or ''),
                    entry_mode=str(row.get('entry_mode') or 'chat'),
                    injected=[str(row.get('exp_id') or '')] if trial is None else (),
                    trial=trial,
                    tool_summaries=summaries,
                    autonomy_run_id=str(row.get('autonomy_run_id') or ''),
                    reconciled=True,
                )
        return {
            'checked': len(unresolved) + len(unresolved_trials),
            'sent': sent_count,
            'cancelled': cancelled_count,
            'still_pending': still_pending,
        }

    def _recover_autonomy_outcomes(self, auto_ids):
        ids = {str(item) for item in (auto_ids or ()) if item}
        if not ids:
            return
        for row in _read_jsonl_safe(self.role_dir / 'autonomy.jsonl'):
            run_id = str(row.get('started_at') or '')
            if run_id not in ids or not row.get('finished_at'):
                continue
            link = row.get('p7_feedback') if isinstance(row.get('p7_feedback'), dict) else {}
            exp_ids = [str(item) for item in (link.get('experience_ids') or ()) if item]
            if not exp_ids:
                continue
            self.record_autonomy_outcome(
                request_id=str(link.get('request_id') or ''),
                autonomy_run_id=run_id,
                clean=bool((row.get('output_audit') or {}).get('clean')),
                result=str(row.get('result') or ''),
                tools=row.get('tools') or (),
                injected_exp_ids=exp_ids,
            )

    def active_or_completed_trial_exp_ids(self):
        """Return experience IDs that already have a delivered/active/completed trial (prevent spam)."""
        rows = self.read_all()
        started = {}
        cancelled = set()
        for row in rows:
            tid = str(row.get('trial_id') or '')
            eid = str(row.get('exp_id') or '')
            if not tid or not eid:
                continue
            ev = row.get('event_type')
            if ev in ('trial_reserved', 'trial_started'):
                started[tid] = eid
            elif ev == 'trial_cancelled':
                cancelled.add(tid)
        return {eid for tid, eid in started.items() if tid not in cancelled}

    def trial_for_exp(self, exp_id):
        eid = str(exp_id or '')
        cancelled = set()
        trials = []
        for row in self.read_all():
            tid = str(row.get('trial_id') or '')
            if not tid:
                continue
            if row.get('event_type') == 'trial_cancelled':
                cancelled.add(tid)
            elif str(row.get('exp_id') or '') == eid and row.get('event_type') in ('trial_reserved', 'trial_started', 'trial_delivered'):
                trials.append(tid)
        return next((tid for tid in reversed(trials) if tid not in cancelled), '')
