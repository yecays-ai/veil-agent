"""Record one pending decision bound to exactly one submitted matter (B1 2.2)."""
from decimal import Decimal

from veil.core.agent_types import UserError, format_cny
from veil.core.budget import MAX_RUN_BUDGET_REQUEST


def request(chat, args):
    approvals = chat.pending_approvals
    run_id = getattr(chat, 'autonomy_run_id', '') or ''
    if not isinstance(args, dict):
        return 'Give kind, summary and reason.', '被拒绝', 'request_approval'
    kind = args.get('kind')
    summary = ' '.join(str(args.get('summary') or '').split())[:200]
    reason = ' '.join(str(args.get('reason') or '').split())[:200]
    if kind not in ('budget', 'action') or not summary or not reason:
        return ('kind must be "budget" or "action"; summary and reason are required.', '被拒绝', 'request_approval')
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
            if not amount.is_finite() or not Decimal(0) < amount <= MAX_RUN_BUDGET_REQUEST:
                return f'amount_cny must be between 0 and {MAX_RUN_BUDGET_REQUEST}.', '被拒绝', 'request_approval'
            labels = {'autonomy': '自主活动', 'glance': '瞄一眼', 'chat': '聊天'}
            item = approvals.add(
                f'预算申请：{summary}（¥{format_cny(amount)}，放行给{labels[activity]}）。理由：{reason}',
                run_id, kind='budget', amount_cny=str(amount), target={'activity': activity})
        else:
            item = approvals.add(
                f'动作申请：{summary}。理由：{reason}', run_id, kind='action')
    except UserError as exc:
        return f'The request could not be recorded: {exc}', '出错', 'request_approval'
    if item is None:
        return 'The request could not be recorded.', '出错', 'request_approval'
    return ('Approval request submitted to the user. It is waiting in the existing pending-decisions card; '
            'one approval only covers this submitted matter, once.', '成功', summary)
