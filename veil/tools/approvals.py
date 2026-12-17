"""Unified approval request, grant, expiry, revocation, and single-entry consumption rules (B5-1)."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import threading
import uuid

from veil.core.agent_types import NOT_ASKED, NOT_ASKED_TEXT, UserError, identity_text, not_asked
from veil.core.budget import MAX_RUN_BUDGET_REQUEST
from veil.tools.tool_access import current_execution_task

STATUS_PENDING = 'pending'
STATUS_APPROVED = 'approved'
STATUS_DENIED = 'denied'
STATUS_TIMED_OUT = 'timed_out'
STATUS_EXPIRED = 'expired'
STATUS_REVOKED = 'revoked'

VALID_KINDS = frozenset({'action', 'budget', 'enable', 'extra_wake', 'permission'})
DEFAULT_SYNC_TTL_SECONDS = 600


def read_items(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'version': 1, 'items': []}
    except (OSError, ValueError) as exc:
        raise UserError(f'{path.name} 读不出来：{exc}') from exc
    if not isinstance(data, dict) or not isinstance(data.get('items'), list):
        raise UserError(f'{path.name} 结构不对。')
    return data

def write_items(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f'.{uuid.uuid4().hex}.tmp')
    try:
        with temporary.open('w', encoding='utf-8', newline='\n') as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise UserError(f'写 {path.name} 失败：{exc}') from exc


class ApprovalDenied(UserError):
    """Raised when an approval grant cannot be consumed."""

    def __init__(self, reason, message='', *, raw_answer=''):
        self.reason = reason
        self.raw_answer = raw_answer
        super().__init__(message or reason)


def _now():
    return datetime.now().astimezone()


def _normalize_scope_value(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _normalize_scope_value(v) for k, v in sorted(value.items(), key=lambda item: str(item[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalize_scope_value(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def canonical_scope(scope, *, kind='', summary=''):
    """Normalize any target descriptor into a deterministic JSON string for exact A!=B matching."""
    if scope is None or scope == '' or scope == {}:
        normalized = {'kind': str(kind or ''), 'summary': ' '.join(str(summary or '').split())[:200]}
    elif isinstance(scope, str):
        # Preserve already-canonical JSON strings so stored scopes round-trip identically.
        try:
            parsed = json.loads(scope)
        except ValueError:
            parsed = scope
        normalized = _normalize_scope_value(parsed)
    else:
        normalized = _normalize_scope_value(scope)
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def is_expired(expires_at, now_dt=None, *, same_day_of=''):
    """Fail-closed expiry check shared by sync and deferred approvals."""
    current = now_dt or _now()
    if same_day_of and str(same_day_of)[:10] != current.date().isoformat():
        return True
    if not expires_at:
        return True
    try:
        expiry = datetime.fromisoformat(str(expires_at))
    except ValueError:
        return True
    if expiry.tzinfo is None and current.tzinfo is not None:
        expiry = expiry.replace(tzinfo=current.tzinfo)
    elif expiry.tzinfo is not None and current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return expiry <= current


def normalize_answer(answer):
    """Map a raw synchronous approval callback result to (status, reason)."""
    if answer == NOT_ASKED:
        return STATUS_DENIED, 'not_asked'
    if not isinstance(answer, str):
        return STATUS_DENIED, 'denied'
    normalized = answer.strip().casefold()
    if normalized == 'y':
        return STATUS_APPROVED, 'approved'
    if normalized in {'cancel', 'cancelled'}:
        return STATUS_REVOKED, 'cancelled'
    if normalized in {'timeout', 'timed_out'}:
        return STATUS_TIMED_OUT, 'timed_out'
    return STATUS_DENIED, 'denied'


@dataclass(frozen=True)
class ApprovalRequest:
    id: str
    kind: str
    summary: str
    scope: str
    risk: str = 'sensitive'
    amount_cny: str = ''
    uses: int = 1
    expires_at: str = ''
    run_id: str = ''

    def __post_init__(self):
        if self.kind not in VALID_KINDS:
            raise UserError(f'不支持的审批类型：{self.kind}')
        if self.uses != 1:
            raise UserError('仅支持单次授权。')


@dataclass
class ApprovalGrant:
    request_id: str
    kind: str
    scope: str
    status: str = STATUS_PENDING
    uses_left: int = 0
    expires_at: str = ''
    revoked: bool = False
    amount_cny: str = ''
    used_at: str = ''
    revoked_at: str = ''
    reason: str = ''
    decided_at: str = ''
    raw_answer: str = ''
    task_id: str = ''
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False, compare=False)


def revoke(grant, *, reason='revoked', now_fn=None):
    """Revoke a grant so no subsequent step may execute under it. Never rolls back past actions."""
    current = (now_fn or _now)()
    with grant._lock:
        if grant.used_at:
            raise ApprovalDenied('already_used', '这条授权已经消费，已执行的动作不会撤回。')
        if grant.status in (STATUS_DENIED, STATUS_TIMED_OUT, STATUS_EXPIRED):
            raise ApprovalDenied(grant.status, '这条请求已结束。')
        grant.revoked = True
        grant.status = STATUS_REVOKED
        grant.uses_left = 0
        grant.revoked_at = grant.revoked_at or current.isoformat(timespec='seconds')
        grant.reason = reason or 'revoked'
        return grant


def consume(grant, *, expected_kind=None, expected_scope=None, should_stop=None, now_fn=None, same_day_only=False):
    """Single consumption entry for all one-time grants (sync and deferred)."""
    if grant is None:
        raise ApprovalDenied('unavailable', '缺少授权对象。')
    current = (now_fn or _now)()
    now_iso = current.isoformat(timespec='seconds')
    with grant._lock:
        if grant.task_id and grant.task_id != current_execution_task():
            raise ApprovalDenied('scope_mismatch', '这条授权不属于当前任务。')
        if callable(should_stop) and should_stop():
            if not grant.used_at and grant.status in (STATUS_PENDING, STATUS_APPROVED):
                grant.revoked = True
                grant.status = STATUS_REVOKED
                grant.uses_left = 0
                grant.revoked_at = grant.revoked_at or now_iso
                grant.reason = 'stopped'
            raise ApprovalDenied('stopped', '已叫停，下一步未执行。')
        if grant.revoked or grant.status == STATUS_REVOKED:
            grant.uses_left = 0
            raise ApprovalDenied('revoked', '授权已撤销。', raw_answer=grant.raw_answer)
        if grant.status != STATUS_APPROVED:
            grant.uses_left = 0
            raise ApprovalDenied(grant.reason or grant.status or STATUS_DENIED, '授权未通过。', raw_answer=grant.raw_answer)
        same_day_of = grant.decided_at if same_day_only else ''
        if is_expired(grant.expires_at, current, same_day_of=same_day_of):
            grant.status = STATUS_EXPIRED
            grant.uses_left = 0
            grant.reason = 'expired'
            raise ApprovalDenied('expired', '授权已过期。')

        if expected_kind is not None and grant.kind != expected_kind:
            raise ApprovalDenied('kind_mismatch', '授权类型不匹配。')
        if expected_scope is not None and grant.scope != canonical_scope(expected_scope):
            raise ApprovalDenied('scope_mismatch', '授权对象不匹配。')
        if grant.used_at or grant.uses_left < 1:
            grant.uses_left = 0
            raise ApprovalDenied('already_used', '授权只能使用一次。')
        grant.uses_left = 0
        grant.used_at = now_iso
        return grant


def ask_now(approval_cb, *, kind, summary, scope, prompt, risk='sensitive', amount_cny='',
            ttl_seconds=DEFAULT_SYNC_TTL_SECONDS, should_stop=None, run_id='', now_fn=None):
    """Collect one synchronous approval and return an ApprovalGrant (not yet consumed)."""
    clock = now_fn or _now
    task_id = current_execution_task() if kind == 'action' else ''
    current = clock()
    expires_at = (current + timedelta(seconds=ttl_seconds)).isoformat(timespec='seconds')
    req = ApprovalRequest(
        id=uuid.uuid4().hex[:12], kind=kind, summary=str(summary or '')[:200],
        scope=canonical_scope(scope, kind=kind, summary=summary), risk=risk,
        amount_cny=str(amount_cny or ''), uses=1, expires_at=expires_at, run_id=str(run_id or ''),
    )
    if callable(should_stop) and should_stop():
        return ApprovalGrant(request_id=req.id, kind=req.kind, scope=req.scope, status=STATUS_REVOKED,
                             uses_left=0, expires_at=req.expires_at, revoked=True,
                             revoked_at=current.isoformat(timespec='seconds'), reason='stopped')
    if not callable(approval_cb):
        return ApprovalGrant(request_id=req.id, kind=req.kind, scope=req.scope, status=STATUS_DENIED,
                             uses_left=0, expires_at=req.expires_at, reason='unavailable')
    try:
        answer = approval_cb(prompt)
    except Exception:
        return ApprovalGrant(request_id=req.id, kind=req.kind, scope=req.scope, status=STATUS_DENIED,
                             uses_left=0, expires_at=req.expires_at, reason='error')
    status, reason = normalize_answer(answer)
    raw = answer if isinstance(answer, str) else ''
    finished = clock()
    if callable(should_stop) and should_stop():
        return ApprovalGrant(request_id=req.id, kind=req.kind, scope=req.scope, status=STATUS_REVOKED,
                             uses_left=0, expires_at=req.expires_at, revoked=True,
                             revoked_at=finished.isoformat(timespec='seconds'), reason='stopped', raw_answer=raw)
    if status == STATUS_APPROVED and is_expired(req.expires_at, finished):
        return ApprovalGrant(request_id=req.id, kind=req.kind, scope=req.scope, status=STATUS_EXPIRED,
                             uses_left=0, expires_at=req.expires_at, reason='expired', raw_answer=raw)
    if status == STATUS_APPROVED:
        return ApprovalGrant(request_id=req.id, kind=req.kind, scope=req.scope, status=STATUS_APPROVED,
                             uses_left=1, expires_at=req.expires_at, amount_cny=req.amount_cny,
                             decided_at=finished.isoformat(timespec='seconds'), reason='approved', raw_answer=raw,
                             task_id=task_id)
    return ApprovalGrant(request_id=req.id, kind=req.kind, scope=req.scope, status=status, uses_left=0,
                         expires_at=req.expires_at, revoked=(status == STATUS_REVOKED),
                         revoked_at=(finished.isoformat(timespec='seconds') if status == STATUS_REVOKED else ''),
                         reason=reason, raw_answer=raw)


def authorize_now(approval_cb, *, kind, summary, scope, prompt, risk='sensitive', amount_cny='',
                  ttl_seconds=DEFAULT_SYNC_TTL_SECONDS, should_stop=None, run_id='', now_fn=None):
    """Ask synchronously and immediately consume once through the single consumption entry."""
    grant = ask_now(approval_cb, kind=kind, summary=summary, scope=scope, prompt=prompt, risk=risk,
                    amount_cny=amount_cny, ttl_seconds=ttl_seconds, should_stop=should_stop,
                    run_id=run_id, now_fn=now_fn)
    return consume(grant, expected_kind=kind, expected_scope=scope, should_stop=should_stop, now_fn=now_fn)


def refusal_text(reason, cfg, *, denied_text, unavailable_text='', error_text=''):
    """Render standard refusal text for an unapproved/stopped/expired grant without duplicating branches."""
    if reason == 'not_asked':
        return NOT_ASKED_TEXT
    if reason == 'unavailable' and unavailable_text:
        return identity_text(unavailable_text, cfg)
    if reason == 'error' and error_text:
        return identity_text(error_text, cfg)
    return identity_text(denied_text, cfg)


def capture_deferred_action(pending_approvals, prompt, run_id=''):
    """Autonomy never asks Lan live; record one deferred action and return NOT_ASKED."""
    try:
        if pending_approvals is not None:
            pending_approvals.add(prompt, run_id, kind='action')
    except UserError:
        pass
    return not_asked(prompt)


def request_autonomy_budget_shortfall(controller):
    """Record one concrete budget request for the next autonomous wake; the same gap asks once."""
    from veil.system.ledger_recovery import is_unverified

    approvals = getattr(controller.chat, 'pending_approvals', None)
    if approvals is None or is_unverified(controller.chat.budget.store.root):
        return
    try:
        if approvals.pending_for('budget', 'autonomy') is not None:
            return
        budget = controller.activity.wake_budget(controller.chat.cfg, controller.chat.budget)
        activity_left = Decimal(str(budget['remaining_cny']))
        day_left, month_left = controller.chat.budget.headroom()
        allocated = Decimal(str(getattr(controller.chat, 'autonomy_run_budget', 0) or 0))
        needed = max(allocated, Decimal('0.01'))
        available = min(activity_left, day_left, month_left)
        gap = max(needed - available, Decimal('0.01')).quantize(Decimal('0.01'))
        if gap > MAX_RUN_BUDGET_REQUEST:
            gap = MAX_RUN_BUDGET_REQUEST
        amount = str(gap)
        prompt = (f'自主活动预算不足：这次活动约需 ¥{needed.quantize(Decimal("0.01"))}，'
                  f'现在可用 ¥{available.quantize(Decimal("0.01"))}。'
                  f'同意给下一次自主活动一次性 ¥{amount} 的额度吗？')
        limits = controller.chat.budget
        policy = '/'.join(str(getattr(limits, key, '')) for key in ('autonomy_daily', 'daily', 'monthly'))
        approvals.add(prompt, controller.chat.autonomy_run_id, kind='budget',
                      amount_cny=amount, target={'activity': 'autonomy'},
                      dedupe_key=f'autonomy-budget-{policy}:{amount}')
    except (UserError, ArithmeticError, ValueError):
        pass


def authorize_detail(approval_cb, **kwargs):
    """Run authorize_now; return the refusal detail instead of raising when the grant is denied."""
    try:
        authorize_now(approval_cb, **kwargs)
    except ApprovalDenied as exc:
        return exc.raw_answer or exc.reason
    return None
