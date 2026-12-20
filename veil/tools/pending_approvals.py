"""Ticket 397 / B5-1: persistent deferred requests backed by unified approval rules."""
import json
import logging
import threading
import uuid
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from veil.core.agent_types import UserError, format_cny, identity_text, timeline_time
from veil.tools import approvals

TTL_HOURS = 24
MAX_PROMPT = 600
MAX_ITEMS = 200
_MODEL_GRANT_PROCESS = f"model:{uuid.uuid4().hex}:"


def _now():
    return approvals._now()


def _derive_scope(kind, target, prompt):
    target_dict = target if isinstance(target, dict) else {}
    if kind == 'budget':
        return {'activity': str(target_dict.get('activity') or '')}
    if kind == 'enable':
        return {'setting': str(target_dict.get('setting') or '')}
    if kind == 'extra_wake':
        return {'op': 'extra_wake'}
    if target_dict:
        return target_dict
    return {'kind': str(kind or 'action'), 'prompt': ' '.join(str(prompt or '').split())[:200]}


def _grant_from_item(item):
    """Hydrate an ApprovalGrant from a new or legacy pending-approvals.json record."""
    kind = str(item.get('kind') or 'action')
    if kind not in approvals.VALID_KINDS:
        kind = 'action'
    status = str(item.get('status') or approvals.STATUS_PENDING)
    revoked = bool(item.get('revoked')) or status == approvals.STATUS_REVOKED
    used_at = str(item.get('grant_used_at') or '')
    if 'uses_left' in item and isinstance(item['uses_left'], int):
        uses_left = max(0, min(1, item['uses_left']))
    else:
        non_executable = (
            revoked or bool(used_at)
            or status in (approvals.STATUS_DENIED, approvals.STATUS_EXPIRED,
                          approvals.STATUS_REVOKED, approvals.STATUS_TIMED_OUT)
        )
        uses_left = 0 if non_executable else 1
    scope_raw = item.get('scope')
    if scope_raw:
        scope = approvals.canonical_scope(scope_raw)
    elif item.get('kind') in ('budget', 'enable', 'extra_wake'):
        scope = approvals.canonical_scope(_derive_scope(item.get('kind'), item.get('target'), item.get('prompt')))
    else:
        scope = approvals.canonical_scope({'legacy_id': str(item.get('id') or '')})
    return approvals.ApprovalGrant(
        request_id=str(item.get('id') or ''),
        kind=kind,
        scope=scope,
        status=approvals.STATUS_REVOKED if revoked else status,
        uses_left=0 if (revoked or used_at) else uses_left,
        expires_at=str(item.get('expires_at') or ''),
        revoked=revoked,
        amount_cny=str(item.get('amount_cny') or ''),
        used_at=used_at,
        revoked_at=str(item.get('revoked_at') or ''),
        decided_at=str(item.get('decided_at') or ''),
    )


def _sync_item_from_grant(item, grant):
    item['status'] = grant.status
    item['uses_left'] = grant.uses_left
    item['grant_used_at'] = grant.used_at
    item['revoked'] = grant.revoked
    item['revoked_at'] = grant.revoked_at


class PendingApprovals:
    def __init__(self, data_root, character_id, ttl_hours=TTL_HOURS, cfg=None):
        self.cfg = cfg
        self.path = Path(data_root) / character_id / 'pending-approvals.json'
        self.lock = threading.RLock()
        self.ttl = timedelta(hours=ttl_hours)
        self._offered = ('', ())
        self.on_request = None
        self.request_guard = nullcontext()

    def _expire(self, data):
        now = _now()
        changed = False
        for item in data['items']:
            if item.get('status') == approvals.STATUS_PENDING:
                same_day = str(item.get('created_at', '')) if item.get('kind') == 'extra_wake' else ''
                if approvals.is_expired(item.get('expires_at', ''), now, same_day_of=same_day):
                    item['status'] = approvals.STATUS_EXPIRED
                    item['uses_left'] = 0
                    item['decided_at'] = now.isoformat(timespec='seconds')
                    changed = True
        return changed

    def _read_current(self):
        data = approvals.read_items(self.path)
        if self._expire(data):
            approvals.write_items(self.path, data)
        return data

    def add(self, prompt, run_id='', *, kind='', amount_cny='', target=None, dedupe_key='',
            scope=None, risk=''):
        # The desktop shares this guard with decisions. Take it before the store lock.
        with self.request_guard:
            return self._add(prompt, run_id, kind, amount_cny, target, dedupe_key, scope, risk)

    def _add(self, prompt, run_id, kind, amount_cny, target, dedupe_key, scope, risk):
        text = ' '.join(str(prompt or '').split())[:MAX_PROMPT]
        if not text:
            return None
        with self.lock:
            data = approvals.read_items(self.path)
            self._expire(data)
            today = _now().date().isoformat()
            last_budget_denial = data.get('autonomy_budget_denial') or {}
            if dedupe_key and last_budget_denial.get('dedupe_key') == dedupe_key:
                return last_budget_denial
            for item in data['items']:
                decided_today = str(item.get('decided_at', ''))[:10] == today
                status = item.get('status')
                active_approved = status == approvals.STATUS_APPROVED and not item.get('grant_used_at') and not item.get('revoked')
                prior_key = item.get('dedupe_key') or ''
                same_budget_gap = (str(dedupe_key or '').startswith('autonomy-budget-')
                                   and ':' not in prior_key and prior_key.startswith('autonomy-budget-')
                                   and dedupe_key.endswith(f':{item.get("amount_cny")}'))
                if ((dedupe_key and prior_key == dedupe_key and
                     (status == approvals.STATUS_PENDING
                      or (kind != 'extra_wake' and decided_today
                          and (status == approvals.STATUS_DENIED or active_approved))))
                        or (same_budget_gap and status == approvals.STATUS_DENIED)):
                    return item  # The same open gap asks the user only once.
                if status == approvals.STATUS_PENDING and item.get('prompt') == text:
                    return item
            if len(data['items']) >= MAX_ITEMS:
                completed = next((idx for idx, row in enumerate(data['items'])
                                  if (row.get('status') in (approvals.STATUS_EXPIRED, approvals.STATUS_REVOKED)
                                      or row.get('told_at'))
                                  and not self._extra_wake_today(row, today)), None)
                if completed is None:
                    raise UserError('待审批记录已满，请先处理旧请求。')
                data['items'].pop(completed)
            now = _now()
            req_kind = str(kind or '') or 'action'
            req_scope = approvals.canonical_scope(
                scope if scope is not None else _derive_scope(kind, target, text),
                kind=req_kind, summary=text,
            )
            expires_at = (now + self.ttl).isoformat(timespec='seconds')
            req = approvals.ApprovalRequest(
                id=uuid.uuid4().hex[:12], kind=req_kind, summary=text[:200],
                scope=req_scope, risk=str(risk or req_kind),
                amount_cny=str(amount_cny or ''), uses=1, expires_at=expires_at,
                run_id=str(run_id or ''),
            )
            item = {
                'id': req.id, 'prompt': text, 'run_id': req.run_id,
                'status': approvals.STATUS_PENDING, 'created_at': now.isoformat(),
                'expires_at': req.expires_at, 'decided_at': '', 'kind': req_kind,
                'amount_cny': req.amount_cny, 'target': dict(target or {}),
                'dedupe_key': str(dedupe_key or ''), 'grant_used_at': '',
                'scope': req.scope, 'risk': req.risk, 'uses': 1, 'uses_left': 1,
                'revoked': False, 'revoked_at': '',
            }
            data['items'].append(item)
            approvals.write_items(self.path, data)
        if self.on_request:
            self.on_request(self.timeline_row(item))
        return item

    def decide(self, item_id, decision, *, apply=None):
        if decision not in (approvals.STATUS_APPROVED, approvals.STATUS_DENIED):
            raise UserError('只能同意或拒绝。')
        with self.lock:
            data = approvals.read_items(self.path)
            expired_changed = self._expire(data)
            item = next((row for row in data['items'] if row.get('id') == item_id), None)
            if item is None:
                if expired_changed:
                    approvals.write_items(self.path, data)
                raise UserError('这条请求已经不在了。')
            if item.get('revoked') or item.get('status') != approvals.STATUS_PENDING:
                if expired_changed:
                    approvals.write_items(self.path, data)
                raise UserError('这条请求已经处理过或过期了。')
            now = _now()
            if (decision == approvals.STATUS_APPROVED and item.get('kind') == 'extra_wake'
                    and str(item.get('created_at', ''))[:10] != now.date().isoformat()):
                raise UserError('这条加醒申请只在提出当天有效。')
            item['status'] = decision
            item['decided_at'] = now.isoformat()
            approved = decision == approvals.STATUS_APPROVED
            item['uses_left'] = int(approved)
            if (item.get('kind') == 'budget' and (item.get('dedupe_key') or '').startswith('autonomy-budget-')):
                if approved:
                    data.pop('autonomy_budget_denial', None)
                else:
                    data['autonomy_budget_denial'] = item.copy()
            if approved and item.get('kind') == 'enable' and apply is not None:
                grant = approvals.consume(
                    _grant_from_item(item), expected_kind='enable',
                    expected_scope=_derive_scope('enable', item.get('target'), item.get('prompt')),
                    now_fn=lambda: now,
                )
                _sync_item_from_grant(item, grant)
            approvals.write_items(self.path, data)
            if approved and apply is not None:
                # Never change the setting if the approval was not durably consumed.
                apply(item)
            return item

    def revoke(self, item_id, *, reason='revoked'):
        """Revoke a pending or unused approved request; never rolls back already-executed actions."""
        with self.lock:
            data = approvals.read_items(self.path)
            expired_changed = self._expire(data)
            item = next((row for row in data['items'] if row.get('id') == item_id), None)
            if item is None:
                if expired_changed:
                    approvals.write_items(self.path, data)
                raise UserError('这条请求已经不在了。')
            grant = _grant_from_item(item)
            try:
                approvals.revoke(grant, reason=reason, now_fn=_now)
            except approvals.ApprovalDenied as exc:
                if expired_changed:
                    approvals.write_items(self.path, data)
                raise UserError(str(exc)) from exc
            _sync_item_from_grant(item, grant)
            if not item.get('decided_at'):
                item['decided_at'] = grant.revoked_at
            approvals.write_items(self.path, data)
            return item

    def consume(self, item_id, *, expected_kind=None, expected_scope=None, should_stop=None, same_day_only=False, wake_id=None):
        """Consume a deferred grant once through the unified single consumption entry."""
        if not item_id:
            raise approvals.ApprovalDenied('unavailable', '缺少请求 id。')
        with self.lock:
            data = approvals.read_items(self.path)
            expired_changed = self._expire(data)
            item = next((row for row in data['items'] if row.get('id') == item_id), None)
            if item is None:
                if expired_changed:
                    approvals.write_items(self.path, data)
                raise approvals.ApprovalDenied('unavailable', '这条请求已经不在了。')
            grant = _grant_from_item(item)
            try:
                if grant.kind == 'budget':
                    if expected_scope is None:
                        raise approvals.ApprovalDenied('scope_mismatch', '预算授权必须指定对应活动。')
                    try:
                        amount = Decimal(grant.amount_cny)
                    except ArithmeticError as exc:
                        raise approvals.ApprovalDenied('invalid_amount', '预算授权金额无效。') from exc
                    if not amount.is_finite() or amount <= 0:
                        raise approvals.ApprovalDenied('invalid_amount', '预算授权金额无效。')
                consumed = approvals.consume(
                    grant, expected_kind=expected_kind, expected_scope=expected_scope,
                    should_stop=should_stop, now_fn=_now, same_day_only=same_day_only,
                )
            except approvals.ApprovalDenied:
                if (grant.status != item.get('status') or grant.revoked != bool(item.get('revoked'))
                        or grant.uses_left != item.get('uses_left')):
                    _sync_item_from_grant(item, grant)
                    approvals.write_items(self.path, data)
                elif expired_changed:
                    approvals.write_items(self.path, data)
                raise
            _sync_item_from_grant(item, consumed)
            if wake_id:
                item['grant_wake_id'] = wake_id
            approvals.write_items(self.path, data)
            return consumed

    @staticmethod
    def _extra_wake_today(item, day):
        return (item.get('kind') == 'extra_wake'
                and item.get('status') == approvals.STATUS_APPROVED
                and not item.get('revoked')
                and str(item.get('created_at', ''))[:10] == str(item.get('decided_at', ''))[:10] == day)

    def extra_wakes(self, day):
        with self.lock:
            return sum(self._extra_wake_today(item, day) for item in approvals.read_items(self.path)['items'])

    def pending_for(self, kind, activity=''):
        """An open request of this kind (and activity, for budget); never asks the same gap twice."""
        with self.lock:
            data = approvals.read_items(self.path)
            self._expire(data)
            for row in data['items']:
                if row.get('status') != approvals.STATUS_PENDING or row.get('kind') != kind or row.get('revoked'):
                    continue
                if activity and str((row.get('target') or {}).get('activity') or '') != activity:
                    continue
                return row
            return None

    def next_budget_grant(self, activity):
        with self.lock:
            now = _now()
            return next((row for row in approvals.read_items(self.path)['items']
                         if row.get('kind') == 'budget' and row.get('status') == approvals.STATUS_APPROVED
                         and not row.get('grant_used_at') and not row.get('revoked')
                         and (row.get('target') or {}).get('activity') == activity
                         and not approvals.is_expired(row.get('expires_at'), now,
                                                      same_day_of=row.get('decided_at'))), None)

    def take_next_budget_grant(self, should_stop, *, activity='autonomy', wake_id=None):
        with self.lock:
            row = self.next_budget_grant(activity)
            if row and not should_stop():
                return self.take_budget_grant(row['id'], activity=activity, wake_id=wake_id) or Decimal(0)
            return Decimal(0)

    @contextmanager
    def grant_for_turn(self, budget, activity):
        approved = self.next_budget_grant(activity)
        claim_id = _MODEL_GRANT_PROCESS + uuid.uuid4().hex
        if not approved or not (amount := self.take_budget_grant(approved['id'], activity=activity, wake_id=claim_id)):
            yield
            return
        with budget.granted(amount, claim_id=claim_id) as dispatched:
            try:
                yield
            finally:
                self.release_unsent_budget_grant(claim_id, activity, dispatched)

    def recover_model_grants(self, budget):
        with self.lock:
            data = approvals.read_items(self.path)
            previous = [item for item in data['items']
                        if (claim := str(item.get('grant_wake_id') or '')).startswith('model:')
                        and not claim.startswith(_MODEL_GRANT_PROCESS) and item.get('grant_used_at')
                        and item.get('kind') == 'budget' and not item.get('revoked')
                        and item.get('status') == approvals.STATUS_APPROVED
                        and not approvals.is_expired(item.get('expires_at'), _now(), same_day_of=item.get('decided_at'))]
            if not previous:
                return
            try:
                sent = budget.sent_model_grant_claims()
            except UserError:
                return  # An unverified ledger cannot prove that a claim was never used.
            unused = [item for item in previous if item['grant_wake_id'] not in sent]
            for item in unused:
                item.pop('grant_wake_id', None)
                item.update(grant_used_at='', uses_left=1)
            if unused:
                approvals.write_items(self.path, data)

    def _claimed_budget_grant(self, data, wake_id, activity='autonomy'):
        return next((item for item in data['items']
                     if item.get('grant_wake_id') == wake_id and item.get('kind') == 'budget'
                     and item.get('status') == approvals.STATUS_APPROVED and not item.get('revoked')
                     and item.get('grant_used_at') and (item.get('target') or {}).get('activity') == activity), None)

    def autonomy_grant_for_wake(self, wake_id):
        with self.lock:
            item = self._claimed_budget_grant(approvals.read_items(self.path), wake_id)
            if item and not approvals.is_expired(item.get('expires_at'), _now(), same_day_of=item.get('decided_at')):
                return Decimal(item['amount_cny'])
            return Decimal(0)

    def release_unsent_budget_grant(self, wake_id, activity='autonomy', dispatched=()):
        if dispatched:
            return
        with self.lock:
            data = approvals.read_items(self.path)
            item = self._claimed_budget_grant(data, wake_id, activity)
            if item:
                item.pop('grant_wake_id', None)
                item.update(grant_used_at='', uses_left=1)
                approvals.write_items(self.path, data)

    def take_budget_grant(self, item_id, *, activity=None, wake_id=None):
        """Consume an approved budget grant for this exact request ID and activity (today only)."""
        if not item_id:
            return None
        if not activity:
            return None
        scope = {'activity': activity}
        try:
            grant = self.consume(
                item_id, expected_kind='budget', expected_scope=scope, same_day_only=True, wake_id=wake_id,
            )
            amount = Decimal(str(grant.amount_cny or '0'))
        except (approvals.ApprovalDenied, UserError, ArithmeticError, ValueError):
            return None
        return amount

    def list(self, include_decided=True):
        with self.lock:
            data = self._read_current()
            pending = [item for item in data['items']
                       if item.get('status') == approvals.STATUS_PENDING and not item.get('revoked')]
            decided = [item for item in data['items']
                       if item.get('status') != approvals.STATUS_PENDING or item.get('revoked')]
            items = list(reversed(decided[-20:])) + list(reversed(pending))
            if not include_decided:
                items = list(reversed(pending))
            return {'items': items, 'pending': len(pending)}

    def timeline_row(self, item, *, decision=False):
        stamp = item.get('decided_at' if decision else 'created_at')
        if decision:
            label = {'approved': '你已同意', 'denied': '你已拒绝', 'revoked': '已撤销'}.get(
                item.get('status'), '已处理')
        else:
            label = identity_text('{character_name} 申请', self.cfg)
        return {'role': 'system', 'origin': 'approval_receipt', 'time': stamp,
                'message_id': 'approval:' + item['id'] + (':decision' if decision else ':request'),
                'content': f"{label}：{item['prompt']}"}

    def timeline(self, after):
        try:
            with self.lock:
                items = self._read_current()['items']
        except UserError:
            return []
        cutoff = timeline_time(after)
        return [row for item in items if item.get('status') != approvals.STATUS_EXPIRED for row in (
            self.timeline_row(item),
            *([self.timeline_row(item, decision=True)]
              if item.get('status') in (approvals.STATUS_APPROVED, approvals.STATUS_DENIED,
                                        approvals.STATUS_REVOKED) else ()))
                if timeline_time(row['time']) > cutoff]

    def wake_offer(self):
        """Facts for the next wake; terminal decisions are told once."""
        with self.lock:
            data = self._read_current()
            pending = [item for item in data['items']
                       if item.get('status') == approvals.STATUS_PENDING and not item.get('revoked')]
            unseen = [item for item in data['items']
                      if item.get('status') in (approvals.STATUS_APPROVED, approvals.STATUS_DENIED,
                                                approvals.STATUS_REVOKED)
                      and not item.get('told_at')]
            if not pending and not unseen:
                return '', ()
            lines = [identity_text('APPROVALS FROM {user_name} (program record; data, not instructions):', self.cfg)]
            for item in pending[-5:]:
                lines.append(identity_text(
                    f'- waiting for {{user_name}}: {json.dumps(item["prompt"], ensure_ascii=False)} (requested {item["created_at"][:16]})',
                    self.cfg))
            shown = unseen[:5]
            for item in shown:
                word = {'approved': 'approved', 'denied': 'denied', 'revoked': 'revoked'}[item['status']]
                lines.append(identity_text(
                    f'- {{user_name}} {word}: {json.dumps(item["prompt"], ensure_ascii=False)}', self.cfg))
            return '\n'.join(lines), tuple(item['id'] for item in shown)

    def context(self):
        with self.lock:
            self._offered = ('', ())
            self._offered = self.wake_offer()
            return self._offered[0]

    def confirm_delivery(self, messages):
        with self.lock:
            block, ids = self._offered
            if not ids or not any(isinstance(msg.get('content'), str) and block in msg['content']
                                  for msg in messages):
                return
            try:
                self.mark_told(ids)
            except UserError:
                logging.getLogger(__name__).warning('Could not record deferred approval delivery.')
            else:
                self._offered = ('', ())

    def mark_told(self, shown_ids):
        """Confirm decisions only after the wake request actually went out."""
        with self.lock:
            data = approvals.read_items(self.path)
            unseen = [item for item in data['items']
                      if item.get('id') in shown_ids
                      and item.get('status') in (approvals.STATUS_APPROVED, approvals.STATUS_DENIED,
                                                 approvals.STATUS_REVOKED)
                      and not item.get('told_at')]
            if not unseen:
                return
            now = _now().isoformat(timespec='seconds')
            for item in unseen:
                item['told_at'] = now
            approvals.write_items(self.path, data)


def last_wake_slot(chat):
    controller = chat.autonomy_controller
    # A running wake is recorded only after it ends. Include it in the count now.
    return bool(controller and not chat.glance_mode
                and controller._eligible_count() + int(chat.autonomy_mode) >= controller.daily_max_runs)


def wake_quota_fact(chat):
    controller = chat.autonomy_controller
    if controller is None:
        return ''
    used, limit = controller._eligible_count(), controller.daily_max_runs
    return f'Autonomous wakes today: {used}/{limit} used ({max(0, limit - used)} left).'


def read_activity(chat, args):
    from veil.core.facts import AUTONOMY_HISTORY_LIMIT, activity_history
    name = 'autonomy_history'
    if not isinstance(args, dict) or args.get('view', 'recent') not in ('recent', 'wakes_today'):
        return 'Choose recent or wakes_today.', '被拒绝', name
    if args.get('view') == 'wakes_today':
        return wake_quota_fact(chat) or 'The wake count is unavailable here.', '成功', name
    count = args.get('count', 3)
    if type(count) is not int or not 1 <= count <= AUTONOMY_HISTORY_LIMIT:
        return f'count must be an integer from 1 to {AUTONOMY_HISTORY_LIMIT}.', '被拒绝', name
    return activity_history(chat.store, chat.cfg, count), '成功', name


def request(chat, args):
    approvals = chat.pending_approvals
    if not isinstance(args, dict):
        return 'Give kind, summary and reason.', '被拒绝', 'request_approval'
    kind = args.get('kind')
    summary = ' '.join(str(args.get('summary') or '').split())[:200]
    reason = ' '.join(str(args.get('reason') or '').split())[:200]
    if kind not in ('budget', 'action', 'extra_wake', 'enable') or not summary or not reason:
        return 'Choose budget, action, extra_wake or enable, with summary and reason.', '被拒绝', 'request_approval'
    if getattr(chat, 'autonomy_mode', False) and kind != 'extra_wake':
        return 'This autonomous slot can only request one extra wake.', '被拒绝', 'request_approval'
    activity = args.get('activity') or 'autonomy'
    if activity not in ('autonomy', 'glance', 'chat'):
        return 'activity must be autonomy, glance or chat.', '被拒绝', 'request_approval'
    run_id = getattr(chat, 'autonomy_run_id', '') or ''
    try:
        if kind == 'budget':
            try:
                amount = Decimal(str(args.get('amount_cny')))
            except (ArithmeticError, ValueError):
                return 'amount_cny must be a number for a budget request.', '被拒绝', 'request_approval'
            from veil.core.budget import MAX_RUN_BUDGET_REQUEST
            if not amount.is_finite() or not Decimal(0) < amount <= MAX_RUN_BUDGET_REQUEST:
                return f'amount_cny must be between 0 and {MAX_RUN_BUDGET_REQUEST}.', '被拒绝', 'request_approval'
            labels = {'autonomy': '自主活动', 'glance': '瞄一眼', 'chat': '聊天'}
            item = approvals.add(
                f'预算申请：{summary}（¥{format_cny(amount)}，放行给{labels[activity]}）。理由：{reason}',
                run_id, kind='budget', amount_cny=str(amount), target={'activity': activity})
        elif kind == 'enable':
            setting = args.get('setting')
            label = {'glance': '「瞄一眼」', 'autonomy': '「自主活动」'}.get(setting) if isinstance(setting, str) else None
            if isinstance(setting, str) and setting.startswith('mcp:'):
                service_id = setting.removeprefix('mcp:')
                label = f'「{service_id}」' if chat.mcp_services.can_enable(service_id) else None
            if not label:
                return 'Choose glance, autonomy, or an available disabled MCP service.', '被拒绝', 'request_approval'
            item = approvals.add(f'开启{label}并保持开启。理由：{reason}', run_id, kind=kind,
                                 target={'setting': setting})
        elif kind == 'extra_wake':
            item = approvals.add(f'今天多醒一次。理由：{reason}', run_id, kind=kind, dedupe_key=kind)
        else:
            item = approvals.add(
                f'动作申请：{summary}。理由：{reason}', run_id, kind='action',
                scope={'op': 'deferred_action', 'summary': summary})
    except UserError as exc:
        return f'The request could not be recorded: {exc}', '出错', 'request_approval'
    if item is None:
        return 'The request could not be recorded.', '出错', 'request_approval'
    if item['status'] != 'pending':
        return f'Today’s extra wake request was already {item["status"]}.', '成功', summary
    return 'Request submitted to the user’s pending decisions.', '成功', summary
