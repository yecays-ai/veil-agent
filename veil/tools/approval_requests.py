"""Record one pending decision bound to exactly one submitted matter (B1 2.2)."""
from decimal import Decimal

from veil.core.agent_types import UserError, format_cny
from veil.core.budget import MAX_RUN_BUDGET_REQUEST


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
    from veil.autonomy.autonomy import AUTONOMY_HISTORY_LIMIT, activity_history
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
