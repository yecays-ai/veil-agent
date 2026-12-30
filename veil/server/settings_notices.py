"""Coalesce saved setting facts and deliver system-originated turns."""
from veil.tools.user_notices import scoped_budget_receipt
import logging
from decimal import Decimal


from veil.autonomy import phone_push
from veil.core.agent_types import identity_text, user_name, UserError, format_cny
from veil.tools.pending_approvals import is_screen_share


def notify_user_action(hub, text):
    """Record one neutral setting fact; a notice failure never undoes the setting."""
    chat = getattr(hub, 'chat', None)
    notices = getattr(chat, 'user_notices', None)
    if notices is None:
        return
    try:
        notices.add(identity_text(text, getattr(chat, 'cfg', None)))
    except Exception:
        logging.getLogger(__name__).exception('Could not record the setting-change notice')


def set_activity(hub, enabled, *, notify=True):
    with hub.cond:
        if hub.stopping or hub.stopped:
            return False
        previous = hub.activity.enabled()
        if previous == enabled:
            return True
        hub.activity_transition(enabled)
        if not enabled and hub.autonomy is not None:
            hub.autonomy.garden_wake_pending = False
        if notify:
            notify_user_action(hub, '{user_name}刚刚开启了「自主活动」。' if enabled else '{user_name}刚刚关闭了「自主活动」。')
        return True


def set_glance(hub, enabled, *, notify=True):
    with hub.cond:
        if hub.stopping or hub.stopped or hub.glance is None:
            return False
        previous = hub.glance.enabled()
        after = hub.glance.set_enabled(enabled)
        if after != previous:
            state = 'on' if after else 'off'
            if hub.chat is not None:
                from veil.chat import tool_schemas as chat_tools
                try:
                    chat_tools.record_capability_change(hub.chat, f'Glance is now {state}.', failure_context='未切换「瞄一眼」状态')
                except Exception:
                    hub.glance.set_enabled(previous)
                    raise
            if notify:
                notify_user_action(hub, '{user_name}刚刚开启了「瞄一眼」。' if after else '{user_name}刚刚关闭了「瞄一眼」。')
        return True


def set_quiet_hours(hub, enabled):
    with hub.cond:
        if hub.stopping or hub.stopped or hub.autonomy is None:
            return False
        previous = hub.autonomy.quiet_enabled()
        result = hub.autonomy.set_quiet_enabled(enabled)
        after = hub.autonomy.quiet_enabled()
        if after != previous:
            bounds = hub.autonomy.quiet_text() or ''
            if after:
                notify_user_action(hub, f'{{user_name}}刚刚开启了夜间静音（{bounds}）。')
            else:
                notify_user_action(hub, '{user_name}刚刚关闭了夜间静音。')
        return result


def budget_changes(chat, before, values):
    """Tell Peter once when a saved budget value really changed."""
    notices = getattr(chat, 'user_notices', None)
    if notices is None:
        return
    actor = user_name(getattr(chat, 'cfg', None))
    for key, new in values.items():
        old_raw = before.get(key)
        try:
            old = Decimal(str(old_raw)) if old_raw is not None else None
        except (ArithmeticError, ValueError):
            old = None
        if old is not None and old == Decimal(str(new)):
            continue
        try:
            if key == 'daily_max_runs':
                text = (f'{actor}把每日唤醒次数设为 {int(new)} 次。' if old is None
                        else f'{actor}把每日唤醒次数从 {int(old)} 次改成 {int(new)} 次。')
            else:
                label = '自主活动日预算' if key == 'autonomy' else '瞄一眼日预算'
                text = (f'{actor}把{label}设为 ¥{format_cny(new)}。' if old is None
                        else f'{actor}把{label}从 ¥{format_cny(old)} 改成 ¥{format_cny(new)}。')
            notices.add(text)
        except (ArithmeticError, ValueError, UserError):
            continue


def mcp_changes(hub, before, after):
    """Only report saved on/off facts, never commands, credentials, or connection tests."""
    if before['enabled'] != after['enabled']:
        state = '开启' if after['enabled'] else '关闭'
        notify_user_action(hub, f'{{user_name}}刚刚{state}了 MCP 总开关。')
    previous = {service['id']: service['enabled'] for service in before['services']}
    for service in after['services']:
        service_id, enabled = service['id'], service['enabled']
        if previous.get(service_id, False) != enabled:
            state = '开启' if enabled else '关闭'
            notify_user_action(hub, f'{{user_name}}刚刚{state}了 MCP 服务「{service_id}」。')


def post_category_budget(hub, body):
    """Save budget limits, then record one neutral fact per real change."""
    with hub.cond:
        if hub.stopping or hub.stopped or hub.chat is None:
            return (409, {'error': '服务正在退出。'})
    try:
        limits, previous = body.get('limits'), body.get('previous_limits')
        with hub.activity.lock:
            before = hub.activity.snapshot()
            if isinstance(previous, dict) and isinstance(limits, dict) and any(
                k in before and previous.get(k) != format_cny(before[k]) for k in limits
            ):
                return 409, {'error': '预算已在另一端修改，请核对后再保存。'}
            values = hub.activity.set_budget_limits(limits)
        hub.activity.bind(hub.chat)
    except (UserError, OSError) as exc:
        return (400 if isinstance(exc, UserError) else 500, {'error': str(exc)})
    budget_changes(hub.chat, before, values)
    return (200, {'ok': True, 'limits': {k: format_cny(v) for k, v in values.items()}})


def approve_setting(hub, item):
    if item.get('kind') != 'enable':
        return
    setting = item['target']['setting']
    if setting == 'autonomy' and set_activity(hub, True, notify=False):
        return
    if setting == 'glance' and set_glance(hub, True, notify=False):
        return
    if setting.startswith('mcp:'):
        from veil.integrations.mcp_services import MCPConfigError
        try:
            hub.chat.mcp_services.enable_service(setting.removeprefix('mcp:'))
        except (MCPConfigError, OSError) as exc:
            raise UserError(str(exc)) from exc
        return
    raise UserError('当前无法开启这项设置。')


def connect_approval_timeline(hub, chat, publish_removed=None):
    if publish_removed is not None:
        chat.message_removed = publish_removed
    chat.pending_approvals.request_guard = hub.cond
    chat.publish_timeline = lambda row: _push_receipt(hub, row)
    chat.pending_approvals.on_request = lambda row: publish_approval_request(hub, row)


def publish_assistant(hub, text, *, is_error, **metadata):
    event_id = hub.push('assistant', text, **metadata)
    if metadata.get('message_id') and not is_error and not metadata.get('virtual_card_event') and not metadata.get('delivery_rejected'):
        phone_push.notify(getattr(hub.chat, 'cfg', None), 'chat', store=getattr(hub.chat, 'store', None),
                          view=(hub, event_id))


def publish_approval_request(hub, row=None, *, live_id=None):
    if row and row.get('screen_share'):
        phone_push.notify(hub.chat.cfg, 'screen_share', store=hub.chat.store,
                          body=identity_text('{character_name} 想查看你的手机屏幕。', hub.chat.cfg))
        return
    if row is not None:
        event_id = _push_receipt(hub, row)
        approval = row['message_id'].removeprefix('approval:').removesuffix(':request')
    else:
        event_id, approval = live_id, f'live-{live_id}'
    phone_push.notify(getattr(hub.chat, 'cfg', None), 'approval',
                      store=getattr(hub.chat, 'store', None), approval=approval, view=(hub, event_id) if event_id else None)


def _push_receipt(hub, row):
    return hub.push('system', row['content'], time=row['time'], message_id=row['message_id'])


def approval_decided(hub, item, action):
    if is_screen_share(item):
        return
    _push_receipt(hub, hub.chat.pending_approvals.timeline_row(item, decision=True))
    if not scoped_budget_receipt(item):
        hub.input_coordinator.enqueue(action('system_notice', item))


def stop_turn(hub, scope=None):
    with hub.cond:
        if hub.chat is None:
            return False
        chat = hub.chat
        stop_wake = hub.autonomy_busy and scope != 'reply'
        active = stop_wake or (hub.busy and not hub.autonomy_busy)
        stop_all = scope == 'all' or (scope is None and not active)
        stopped_job = cancelled = False
        cancelled_wake = scope != 'reply' and getattr(hub.autonomy, 'garden_wake_pending', False) is True
        if cancelled_wake:
            hub.autonomy.garden_wake_pending = False
        if stop_wake:
            if (bg := getattr(chat, 'bg', None)) is not None:
                bg.stopped = True
            hub.background_state.request_interrupt()
        elif active:
            chat.user_stop.set()
            if work := getattr(chat, 'active_host_work', None):
                work.cancelled.set()
                if not stop_all and chat.turn.execution_task_id:
                    chat.user_notices.stop_jobs(chat.turn.execution_task_id)
        if stopped := hub.input_coordinator.stop_pending(active or hub.busy):
            chat.record_incoming_state(stopped, 'user_stop')
            active = True
        hub.cond.notify_all()
        if active and hub.pending is not None:
            hub.answer(hub.pending, 'cancel')  # stopping is distinct from Lan clicking Reject
        outbox = getattr(chat, 'outbox', None)
        cancelled_delivery = outbox and outbox.cancel(hub.cond, reply_only=scope == 'reply')
        if stop_all:
            notices = getattr(chat, 'user_notices', None)
            if notices is not None:
                stopped_job = notices.stop_jobs()
            tasks = getattr(chat, 'paused_tasks', None)
            cancelled = tasks is not None and tasks.cancel_paused_task('user_stop')
        if not active:
            return bool(stopped_job or cancelled or cancelled_delivery or cancelled_wake)
        hub.push('notice', '已叫停，等这一步说完就停。')
        return True
