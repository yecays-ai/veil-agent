"""Coalesce saved setting facts and deliver system-originated turns."""
from veil.tools.user_notices import scoped_budget_receipt
import logging
from datetime import datetime, timedelta
from decimal import Decimal


from veil.autonomy import phone_push
from veil.core.agent_types import identity_text, user_name, UserError, format_cny
from veil.core.model_settings import activity_paused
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


def chat_status(hub):
    notices = getattr(hub.chat, 'user_notices', None)
    tasks = getattr(hub.chat, 'paused_tasks', None)
    return {'runtime_status': hub.runtime_status(),
            'has_paused_tasks': bool(tasks and tasks.has_paused_tasks()),
            'started_at': getattr(hub, 'started_at', 0),
            'maintenance_attention': notices.maintenance_attention() if notices is not None else 0}


def start_maintenance(hub):
    from veil.brain.brain_health import start_health_scheduler

    return start_health_scheduler(hub, after_tick=publish_maintenance)


def publish_maintenance(hub):
    """Project existing maintenance facts after the scheduled tick; never request a wake."""
    from veil.brain.brain_health import health_report_state, load_health_settings, load_latest_report, load_scheduler_status
    from veil.system.ledger_recovery import is_unverified
    from veil.system.runtime_monitor import RuntimeMonitor

    chat = hub.chat
    root, role = chat.store.root, chat.cfg.id
    now = datetime.now().astimezone()
    changes = []

    def emit(source, state, text):
        changes.append((source, state, '维护：' + text))

    def health():
        emit('recall_health', '', '')  # H-8 is history, not a pending repair.
        settings = load_health_settings(root, role)
        if not settings.get('enabled') or settings.get('schedule') == 'manual_only':
            message = '自动巡检已关闭或改为仅手动。此前巡检结果仍可在诊断查看。'
            emit('health', '', message)
            return
        report = load_latest_report(root, role)
        state, scanned_at, _, stale = health_report_state(settings, report, load_scheduler_status(root, role), now)
        checks = (report or {}).get('checks') or []
        if state == 'scheduler_error':
            emit('health', 'error', '定时巡检失败。请在诊断查看失败原因。')
        elif state == 'incomplete':
            emit('health', 'incomplete', '最近的巡检不完整，部分项目尚未验证。')
        elif state == 'findings':
            emit('health', 'findings', '巡检发现异常。请打开 Brain 健康页核查。')
        elif state == 'warning' and int(report['summary']['warn_count']) > sum(
                check.get('severity') == 'warn' and check.get('id') in ('H-8', 'H-9') for check in checks):
            emit('health', 'warning', '巡检发现需要关注的项目。请打开 Brain 健康页查看。')
        elif scanned_at is not None:
            if stale:
                emit('health', 'stale', '最近的巡检报告已过期。请在诊断查看。')
            else:
                emit('health', '', '已有新的完整巡检，未发现完整性错误。')
        elif getattr(hub, 'started_at', now.timestamp()) < (now - timedelta(hours=25)).timestamp():
            emit('health', 'missing', '自动巡检持续未生成报告。请在诊断查看。')

    def experience():
        worker = getattr(chat, 'experience', None)
        if worker is None:
            return
        state = worker.status()
        recovery = state.get('recovery') or {}
        from veil.brain.recent_experiences import experience_health
        code = experience_health(state)
        if code == 'stalled':
            emit('experience', 'worker_stalled', '经历整理后台没有按期推进。请查看诊断。')
        elif code == 'error':
            emit('experience', 'error', '经历整理失败，已保留进度。请查看 Brain 健康页。')
        elif code != 'unknown':
            emit('experience', '', '')
        review = int(recovery.get('needs-review') or 0)
        source = int(recovery.get('needs-source') or 0)
        if review or source:
            emit('experience_review', [review, source],
                 f'经历整理待人工核查 {review} 条，待补来源 {source} 条。可查看待核查条目。')
        else:
            emit('experience_review', '', '经历整理当前没有待人工核查或待补来源的记录。')

    def mcp():
        services = getattr(chat, 'mcp_services', None)
        if services is None:
            return
        view = services.view()
        configured = view.get('services') or []
        current_keys = {f"mcp:{service['id']}" for service in configured}
        for notice in chat.user_notices.maintenance_items():
            key = notice['source']
            if key.startswith('mcp:') and key not in current_keys:
                emit(key, '', f'MCP 服务 {key[4:]} 已移除配置。')
        for service in configured:
            name = service['id']
            key = 'mcp:' + name
            if not view.get('enabled') or not service.get('enabled'):
                emit(key, '', f'MCP 服务 {name} 已关闭。')
            elif service.get('status') == 'error':
                emit(key, 'error', f'MCP 服务 {name} 仍未连接。请在诊断查看。')
            elif service.get('status') == 'connected':
                emit(key, '', f'MCP 服务 {name} 当前已连接。')

    def runtime():
        if is_unverified(chat.budget.store.root):
            emit('budget', 'unverified', '费用账本待人工核实，付费请求已暂停。请查看诊断。')
        else:
            emit('budget', '', '费用账本的待核实标记已解除。')
        # Retire the old manual queue without changing receipts or replay protection.
        emit('unverified_actions', '', '')
        monitor = getattr(chat, 'runtime_monitor', None)
        if isinstance(monitor, RuntimeMonitor):
            state = monitor.snapshot()
            if state.get('classification') == 'unknown' and not state.get('receipt_managed'):
                emit('runtime', state.get('code'), '操作效果尚未核实，禁止重发。请查看诊断和工具记录。')
            elif state.get('state') == 'recovered' or state.get('receipt_managed'):
                emit('runtime', '', '诊断已记录可核实的恢复。')

    def autonomy():
        controller = getattr(hub, 'autonomy', None)
        if controller is None:
            return
        if not hub.activity.enabled():
            emit('autonomy', '', '自主活动已关闭。此前的活动结果仍可回查。')
            return
        if activity_paused(chat.cfg, 'autonomy'):
            emit('autonomy', '', '自主活动没有可用模型，已暂停。')
            return
        next_at, _ = controller._next_wake_details()
        last = controller.rows[-1] if controller.rows else {}
        if (next_at and now > next_at + timedelta(minutes=10)
                and not hub.busy and not controller.active and not hub.is_user_composing()):
            emit('autonomy', 'overdue', '已排定的自主活动没有按时启动。请查看诊断和活动记录。')
        elif last.get('result') == '失败':
            emit('autonomy', 'failed', '最近一次自主活动失败，详情见活动记录。')
        elif last.get('result') == '完成':
            emit('autonomy', '', '已有新的自主活动完成记录。此前未核实的动作仍需核实。')

    def service():
        from veil.system.diagnostics import service_error_path

        crash = service_error_path(root)
        if crash.is_file():
            marker = crash.stat()
            if 0 < marker.st_mtime < getattr(hub, 'started_at', 0):
                emit('service_exit', '', '服务已恢复，旧的退出记录保留在诊断页。')
            else:
                emit('service_exit', marker.st_mtime_ns, '服务先前异常退出。当前进程已启动，原因和接续状态见诊断。')
        else:
            emit('service_exit', '', '服务已恢复，旧的退出记录保留在诊断页。')

    for publish in (health, experience, mcp, runtime, autonomy, service):
        try:
            publish()
        except Exception:
            logging.getLogger(__name__).exception('Maintenance observation failed: %s', publish.__name__)
    try:
        chat.user_notices.maintenance_transition(changes)
    except Exception:
        logging.getLogger(__name__).exception('Cannot publish maintenance observations')


def _discard_experience_draft(worker, item):
    source, ref = item['source_key'], item['ref']
    matches, refs = [], {ref}
    for index, row in enumerate(worker.store.read(worker.failures_path)):
        if (row.get('source_key') or '') != source or not row.get('draft'):
            continue
        from veil.brain.recent_experiences import legacy_failure_ref
        legacy_ref = legacy_failure_ref(row)
        if ref in (row.get('ref'), legacy_ref):
            matches.append(index)
            refs.update((legacy_ref, row.get('ref') or legacy_ref))
    if matches:
        worker.store.remove_records(worker.failures_path, matches)

    stamp = worker.budget.clock()
    for index, row in enumerate(worker.store.read(worker.path)):
        if (row.get('source_key') or '') != source:
            continue
        if row.get('kind') == 'manual-review':
            items = list(row.get('items') or [])
            changed = False
            for i, entry in enumerate(items):
                if not isinstance(entry, dict):
                    continue
                key = entry.get('ref') or f"{row.get('time') or ''}:{i}"
                if key in refs:
                    items[i] = {'ref': key, 'kind': entry.get('kind'), 'id': entry.get('id'),
                                'failure_time': entry.get('failure_time'), 'dismissed_at': stamp}
                    changed = True
            if changed:
                worker.store.update_record(worker.path, index, {'items': items})


def memory_review_action(hub, body=None):
    """List or close drafts in the original recovery ledger, never in diagnostics exports."""
    from veil.brain.content_safety import contains_secret, safe_tool_activity_detail

    worker = getattr(hub.chat, 'experience', None)
    if worker is None or not callable(getattr(worker, 'recovery_items', None)):
        return (503, {'error': '经历整理记录还没准备好。'})
    statuses = {'needs-review', 'needs-source'}
    if body is not None:
        if body.get('action') != 'dismiss' or not all(isinstance(body.get(k), str) for k in ('source_key', 'ref')):
            return (400, {'error': '未指定要关闭的整理草稿。'})
        with worker._lock:
            item = next((row for row in worker.recovery_items()
                         if row['status'] in statuses and row['ref'] == body['ref']
                         and row['source_key'] == body['source_key']), None)
            if item is None:
                return (409, {'error': '这条草稿已处理，请刷新清单。'})
            try:
                _discard_experience_draft(worker, item)
            except (UserError, OSError):
                return (500, {'error': '没能关闭经历草稿，请重试。'})
        return (200, {'ok': True})

    rows = []
    for item in reversed(worker.recovery_items()):
        if item['status'] not in statuses:
            continue
        draft = item.get('draft')
        row = {k: item[k] for k in ('ref', 'source_key', 'status', 'time', 'memory_id')}
        row['message_count'] = len(item['message_ids'])
        row['title'] = safe_tool_activity_detail(str(item.get('title') or ''), limit=120)
        row['reason'] = safe_tool_activity_detail(str(item.get('last_error') or ''), limit=180)
        row['draft'] = draft if isinstance(draft, str) and not contains_secret(draft) else ''
        rows.append(row)
    return (200, {'items': rows})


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
        from veil.chat.delivery import cancel_autonomy_messages
        chat = hub.chat
        stop_wake = hub.autonomy_busy and scope != 'reply'
        active = stop_wake or (hub.busy and not hub.autonomy_busy)
        stop_all = scope == 'all' or (scope is None and not active)
        delivering = getattr(chat, '_autonomy_delivery_committing', None)
        cancelled_delivery = (scope != 'reply' or delivering) and cancel_autonomy_messages(chat)
        stopped_job = cancelled = False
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
        # A claimed bubble may be committing outside the input lock. Let it finish
        # before acknowledging Stop; the remaining held bubbles were cancelled above.
        if delivering:
            hub.cond.wait_for(lambda: chat._autonomy_delivery_committing is not delivering)
        if stop_all:
            notices = getattr(chat, 'user_notices', None)
            if notices is not None:
                stopped_job = notices.stop_jobs()
            tasks = getattr(chat, 'paused_tasks', None)
            cancelled = tasks is not None and tasks.cancel_paused_task('user_stop')
        if not active:
            return bool(stopped_job or cancelled or cancelled_delivery or delivering)
        hub.push('notice', '已叫停，等这一步说完就停。')
        return True
