"""Coalesce saved setting facts and deliver system-originated turns."""
from veil.tools.user_notices import scoped_budget_receipt
import logging
from datetime import datetime, timedelta
from decimal import Decimal


from veil.autonomy import phone_push
from veil.core.agent_types import identity_text, user_name, UserError, format_cny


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
            recorder = getattr(hub.chat, 'record_capability_change', None)
            if callable(recorder):
                try:
                    recorder(f'Glance is now {state}.')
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


def post_category_budget(routes, body):
    """Save budget limits, then record one neutral fact per real change."""
    hub = routes.hub
    with hub.cond:
        if hub.stopping or hub.stopped or hub.chat is None:
            routes._send(409, {'error': '服务正在退出。'})
            return
    try:
        before = hub.activity.snapshot()
        values = hub.activity.set_budget_limits(body.get('limits'))
        hub.activity.bind(hub.chat)
    except (UserError, OSError) as exc:
        routes._send(400 if isinstance(exc, UserError) else 500, {'error': str(exc)})
        return
    budget_changes(hub.chat, before, values)
    routes._send(200, {'ok': True, 'limits': {k: format_cny(v) for k, v in values.items()}})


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
    if metadata.get('message_id') and not is_error and not metadata.get('virtual_card_event'):
        phone_push.notify(getattr(hub.chat, 'cfg', None), 'chat', store=getattr(hub.chat, 'store', None),
                          view=(hub, event_id))


def publish_approval_request(hub, row=None):
    if row is not None:
        event_id = _push_receipt(hub, row)
        approval = row['message_id'].removeprefix('approval:').removesuffix(':request')
    else:
        event_id = hub.pending
        approval = f'live-{hub.pending}' if hub.pending is not None else None
    phone_push.notify(getattr(hub.chat, 'cfg', None), 'approval',
                      store=getattr(hub.chat, 'store', None), approval=approval, view=(hub, event_id) if event_id else None)


def _push_receipt(hub, row):
    return hub.push('system', row['content'], time=row['time'], message_id=row['message_id'])


def chat_status(hub):
    notices = getattr(hub.chat, 'user_notices', None)
    return {'runtime_status': hub.runtime_status(),
            'started_at': getattr(hub, 'started_at', 0),
            'maintenance_attention': notices.maintenance_attention() if notices is not None else 0}


def start_maintenance(hub):
    from veil.brain.brain_health import start_health_scheduler

    return start_health_scheduler(hub, after_tick=publish_maintenance)


def publish_maintenance(hub):
    """Project existing maintenance facts after the scheduled tick; never request a wake."""
    from veil.brain.brain_health import load_health_settings, load_latest_report, load_scheduler_status, runtime_identity
    from veil.brain.experience_memory import TICK_SECONDS
    from veil.chat.chat_search import unresolved_autonomous_actions, unresolved_foreground_actions
    from veil.system.ledger_recovery import is_unverified
    from veil.system.runtime_monitor import RuntimeMonitor

    chat = hub.chat
    root, role = chat.store.root, chat.cfg.id
    now = datetime.now().astimezone()

    def emit(source, state, text):
        chat.user_notices.maintenance_transition(source, state, '维护：' + text)

    def health():
        settings = load_health_settings(root, role)
        if not settings.get('enabled') or settings.get('schedule') == 'manual_only':
            message = '自动巡检已关闭或改为仅手动。此前巡检结果仍可在诊断查看。'
            emit('health', '', message)
            emit('recall_health', '', message)
            return
        report = load_latest_report(root, role) or {}
        scheduler = load_scheduler_status(root, role) or {}
        stamp = report.get('scanned_at') or ''
        current = runtime_identity()
        h8 = next((check for check in report.get('checks') or [] if check.get('id') == 'H-8'), {})
        if h8.get('runtime') == current and h8.get('scope') == 'current+retained-history':
            if h8.get('severity') in ('error', 'warn'):
                emit('recall_health', 'warning', '当前进程的运行巡检有提醒。历史窗口与当前进程明细见 Brain 健康页 H-8。')
            elif h8.get('severity') == 'good':
                emit('recall_health', '', '本次巡检未发现当前进程的运行异常，历史问题的恢复仍以实际回执为准。')
        elif h8.get('runtime') and h8.get('runtime') != current:
            emit('recall_health', '', '当前进程尚无运行巡检结果；以前的巡检保留在 Brain 健康页。')
        if scheduler.get('status') == 'error' and (scheduler.get('time') or '') >= stamp:
            emit('health', 'error', '定时巡检失败。请在诊断查看失败原因。')
        elif report.get('incomplete'):
            emit('health', 'incomplete', '最近的巡检不完整，部分项目尚未验证。')
        elif (report.get('summary') or {}).get('error_count'):
            emit('health', 'findings', '巡检发现异常。请打开 Brain 健康页核查。')
        elif (report.get('summary') or {}).get('warn_count', 0) > sum(
                check.get('severity') == 'warn' and check.get('id') in ('H-8', 'H-9')
                for check in report.get('checks') or []):
            emit('health', 'warning', '巡检发现需要关注的项目。请打开 Brain 健康页查看。')
        elif stamp:
            age = now - datetime.fromisoformat(stamp).astimezone()
            interval = 6 if settings.get('schedule') == 'every_6h' else 24
            if age > timedelta(hours=interval, minutes=10):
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
        last = state.get('last') or {}
        thread = worker._thread
        tick = getattr(worker, '_tick_started', None)
        recovery = state.get('recovery') or {}
        if state.get('enabled') and state.get('available'):
            if thread and (not thread.is_alive() or tick and now - tick > timedelta(seconds=3 * TICK_SECONDS)):
                emit('experience', 'worker_stalled', '经历整理后台没有按期推进。请查看诊断。')
            elif (last.get('kind') == 'error' and state.get('pending_chars') == 0
                  and recovery.get('pending') == 0 and recovery.get('needs-review') == 0
                  and recovery.get('needs-source') == 0):
                emit('experience', '', '旧整理失败有记录，但当前没有遇阻的整理任务。')
            elif last.get('kind') == 'error':
                emit('experience', 'error', '经历整理失败，已保留进度。请查看 Brain 健康页。')
            elif last.get('kind') == 'checkpoint':
                emit('experience', '', '经历整理已写入新的检查点。')
        elif not state.get('enabled'):
            emit('experience', '', '自动经历整理已关闭。先前的失败记录仍可回查。')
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
            elif service.get('status') == 'connected' and name in services.recovered:
                emit(key, '', f'MCP 服务 {name} 已重新连接。此前未核实的操作仍需核实。')

    def runtime():
        if is_unverified(chat.budget.store.root):
            emit('budget', 'unverified', '费用账本待人工核实，付费请求已暂停。请查看诊断。')
        else:
            emit('budget', '', '费用账本的待核实标记已解除。')
        ledger = root / role / 'tools.jsonl'
        stat = ledger.stat() if ledger.is_file() else None
        active_run = getattr(chat, 'autonomy_run_id', None)
        change = (stat.st_size, stat.st_mtime_ns, active_run) if stat else None
        cached = getattr(hub, '_maintenance_tool_actions', None)
        if not cached or cached[0] != change:
            cached = change, [*unresolved_autonomous_actions(chat.store, role, active_run),
                              *unresolved_foreground_actions(chat.store, role)]
            hub._maintenance_tool_actions = cached
        pending = cached[1]
        emit('unverified_actions', [pending[-1]['call_id'], len(pending)] if pending else '',
             f'有 {len(pending)} 项工具操作待核实，已保留目标并阻止重发。请在诊断核实。'
             if pending else '诊断已收到自主操作的核实证据。')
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


def _discard_experience_draft(worker, item):
    source, ref = item['source_key'], item['ref']
    matches, refs = [], {ref}
    for index, row in enumerate(worker.store.read(worker.failures_path)):
        if (row.get('source_key') or '') != source or not row.get('draft'):
            continue
        legacy_ref = worker.legacy_failure_ref(row)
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
        elif row.get('kind') == 'update-pending-review':
            if (row.get('ref') or f"update:{row.get('memory_id') or ''}") in refs:
                worker.store.update_record(worker.path, index, {'draft': None, 'seen': None, 'dismissed_at': stamp})


def memory_review_action(routes, body=None):
    """List or close drafts in the original recovery ledger, never in diagnostics exports."""
    from veil.brain.content_safety import contains_secret, safe_tool_activity_detail

    worker = getattr(routes.hub.chat, 'experience', None)
    if worker is None or not callable(getattr(worker, 'recovery_items', None)):
        routes._send(503, {'error': '经历整理记录还没准备好。'})
        return
    statuses = {'needs-review', 'needs-source'}
    if body is not None:
        if body.get('action') != 'dismiss' or not all(isinstance(body.get(k), str) for k in ('source_key', 'ref')):
            routes._send(400, {'error': '未指定要关闭的整理草稿。'})
            return
        with worker._lock:
            item = next((row for row in worker.recovery_items()
                         if row['status'] in statuses and row['ref'] == body['ref']
                         and row['source_key'] == body['source_key']), None)
            if item is None:
                routes._send(409, {'error': '这条草稿已处理，请刷新清单。'})
                return
            try:
                _discard_experience_draft(worker, item)
            except (UserError, OSError):
                routes._send(500, {'error': '没能关闭经历草稿，请重试。'})
                return
        routes._send(200, {'ok': True})
        return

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
    routes._send(200, {'items': rows})


def post_maintenance_action(routes, path, body):
    """Handle a user handoff or evidence entry after normal loopback request authorization."""
    from veil.chat.chat_search import verify_autonomous_action

    chat = routes.hub.chat
    notices = getattr(chat, 'user_notices', None)
    if notices is None:
        routes._send(503, {'error': '维护记录尚未准备好。'})
        return
    try:
        if path == '/api/diagnostics/handoff':
            item = notices.take_maintenance(body.get('id'))
        else:
            arguments = [body.get(key) for key in ('request_id', 'call_id', 'outcome')]
            if not all(isinstance(value, str) and value for value in arguments):
                raise UserError('缺少操作标识或核实结果。')
            monitor = getattr(chat, 'runtime_monitor', None)
            item = verify_autonomous_action(chat.store, chat.cfg.id, *arguments, body.get('evidence'),
                                            active_run=getattr(chat, 'autonomy_run_id', None),
                                            allow_foreground=not routes.hub.busy)
            if item and monitor is not None:
                monitor.verify_tool_receipt(f'receipt:{arguments[0]}:{arguments[1]}')
    except UserError as exc:
        routes._send(400, {'error': str(exc)})
        return
    if item:
        routes._send(200, {'item': item, 'ok': True})
    else:
        routes._send(409, {'error': '状态已变化，请重新读取诊断。'})


def approval_decided(hub, item, action):
    _push_receipt(hub, hub.chat.pending_approvals.timeline_row(item, decision=True))
    if not scoped_budget_receipt(item):
        hub.inbox.put(action('system_notice', item))


def stop_turn(hub):
    with hub.cond:
        if hub.chat is None:
            return False
        cancel_delivery = getattr(hub.chat, 'cancel_autonomy_messages', None)
        cancelled_delivery = cancel_delivery() if cancel_delivery else False
        stopped_job = False
        active = hub.busy or hub.autonomy_busy
        if hub.autonomy_busy:
            hub.autonomy_interrupted.set()
        elif active:
            hub.chat.user_stop.set()
        if host_jobs := getattr(getattr(hub.chat, 'user_notices', None), 'host_jobs', None):
            stopped_job = host_jobs.stop_all() or stopped_job
        if subagents := getattr(getattr(hub.chat, 'user_notices', None), 'subagents', None):
            stopped_job = subagents.stop_all() or stopped_job
        tasks = getattr(hub.chat, 'paused_tasks', None)
        try:
            cancelled = tasks is not None and tasks.cancel_paused_task('user_stop')
        except UserError:
            cancelled = False
        if not active:
            return bool(stopped_job or cancelled or cancelled_delivery)
        if hub.pending is not None:
            hub.answers.put('cancel')  # stopping is distinct from Lan clicking Reject
        hub.push('notice', '已叫停，等这一步说完就停。')
        return True
