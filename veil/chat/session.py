"""Run a chat session and dispatch incoming user and background events."""
from veil.chat import tool_schemas as chat_tools
from veil.chat.interactions import build_self_description, memory_mode


def pending_deletion_context(chat):
    native = chat.memory_tools
    notes = native.process_pending_deletions(chat.approval, should_stop=chat.user_stop.is_set) if native is not None else []
    if not isinstance(notes, list) or not notes:
        return None
    return ('The user has processed deletion requests you made during autonomous activity. '
            'This is a program-recorded outcome, not an instruction:\n' + '\n'.join(notes))


def drop_typeahead():
    try:
        import msvcrt
    except ImportError:
        return False
    dropped = False
    while msvcrt.kbhit():
        msvcrt.getwch()
        dropped = True
    return dropped


def run_chat(chat, input_fn=input, output=print, drop=None, activity=None, autonomy=None, start_notes=True):
    from veil.chat import delivery as chat_delivery
    from veil.core.agent_types import (
        AUTONOMY_WAKE, GLANCE_WAKE, BudgetExceeded, ChatOutput, EmptyReplyError,
        RequestFailed, RequestNotSent, TooLong, UserError, external_chat_source,
    )
    from veil.core.budget import ActivityState
    from veil.life.calendar_agreements import CalendarAgreements
    from veil.tools import user_notices

    drop = drop or drop_typeahead
    calendar_agreements = CalendarAgreements(chat, output)
    activity = activity or ActivityState(chat.store.root / chat.cfg.id / 'resident-state.json')
    activity.bind(chat)
    chat.activity_enabled = activity.enabled
    if start_notes:
        chat.start_memory_background_tasks()
    output(f'接上了 {chat.rounds} 轮。输入 /cost 查花费，/autonomy 查自主记录，/self 看当前说明，'
           '/pause 或 /resume 切换自主活动，/quit 退出。')
    if getattr(chat.tools, 'startup_notice', None):
        output(chat.tools.startup_notice)

    def notify_dropped():
        if drop():
            output('（等回复时打的字没有收到，请重新输入。）')

    def handle_regenerate(payload):
        user = payload['user']
        try:
            chat.send(user['content'], extra_context=pending_deletion_context(chat), media=user.get('media'),
                      persist_user=False, user_events=user.get('user_events'), regeneration_parent_message_id=user.get('message_id'))
            if chat_delivery.regeneration_has_reply(chat):
                removed = chat_delivery.finish_regeneration(chat, payload['remove_ids'])
                if callable(cb := getattr(chat, 'message_removed', None)):
                    cb(removed)
            else:
                chat.history, chat.rounds = chat.recent()
            chat_delivery.emit_reply_bubbles(chat, output)
        except UserError as exc:
            chat.history, chat.rounds = chat.recent()
            output(ChatOutput(getattr(exc, 'chat_message', str(exc)), request_id=user.get('message_id'), is_error=True))

    actions = {
        'request_reply': lambda p: chat_delivery.request_reply(chat, p, output),
        'system_notice': lambda p: user_notices.deliver(chat, p, output),
        'reply_later_due': lambda p: chat_delivery.reply_later_due(chat, p, output),
        'paused_task_resume': lambda p: chat.paused_tasks.resume(chat, p, output, autonomy, chat_delivery.resume_receipt),
        'calendar_reminder_due': lambda p: user_notices.calendar_due(chat, p, output),
        'calendar_daily_due': lambda p: user_notices.daily_due(chat, p, output),
        'scheduled_notice': output,
        'regenerate': handle_regenerate,
    }

    try:
        while True:
            if chat.memory:
                for notice in chat.memory.notices():
                    output(notice)
            raw_text = input_fn('你: ')
            if (action := getattr(raw_text, 'action', None)) in actions:
                actions[action](raw_text.payload)
                continue
            if autonomy is not None and raw_text is AUTONOMY_WAKE:
                autonomy.run()
                continue
            if raw_text is GLANCE_WAKE and getattr(autonomy, 'glance', None) is not None:
                autonomy.glance.run()
                continue
            media, message_id, source = getattr(raw_text, 'media', None), getattr(raw_text, 'message_id', None), getattr(raw_text, 'source', None)
            text, command_output = raw_text.strip(), output
            external_command = text.startswith('/') and external_chat_source(source)
            if external_command:
                channel = chat.mcp_services.channel(source)
                if not channel or not channel.active():
                    chat.cancel_incoming([message_id], reason=f'{source}_disabled')
                    output(ChatOutput(f'{source.upper()} 已关闭，这条排队命令未执行。', request_id=message_id, is_error=True))
                    continue
                if not channel.command_binding_matches(message_id):
                    chat.cancel_incoming([message_id], reason=f'{source}_binding_changed')
                    output(ChatOutput(f'{source.upper()} 原绑定已变更，这条排队命令未执行。', request_id=message_id, is_error=True))
                    continue
                chat.mark_incoming_processing([message_id])
                command_output = channel.command_output(message_id, output)
            if text == '/quit':
                if external_command:
                    chat.commit_incoming([message_id])
                break
            if text == '/new-en':
                command_output(ChatOutput('旧命令 /new-en 已退役，请使用 /new。', request_id=message_id, is_error=True))
                if callable(cb := getattr(raw_text, 'complete', None)):
                    cb(False)
            elif text == '/new':
                chat.start_new_conversation()
                command_output(ChatOutput('新对话已开始；旧聊天保留在本机，长期记忆与实验室未改动。', reset=True))
            elif text in ('/pause', '/resume'):
                enabled = text == '/resume'
                chat_tools.set_activity_enabled(chat, activity, enabled)
                command_output('自主活动已开启；常驻网页服务运行时按角色配置的间隔唤醒。' if enabled else '自主活动已暂停。')
            elif text == '/autonomy':
                if autonomy:
                    command_output(autonomy.command())
                else:
                    rows = chat.store.read(f'{chat.cfg.id}/autonomy.jsonl')[-10:]
                    command_output('\n'.join(f"{r.get('started_at')} | {r.get('decision') or '未留下决定'} | "
                                             f"{r.get('result')}：{r.get('result_reason')} | ¥{r.get('cost_cny')}"
                                             for r in reversed(rows)) or '还没有自主活动记录。')
            elif text == '/cost':
                total, cache, models = chat.budget.cost_lines(chat.cfg.id)
                command_output(total)
                command_output(cache + ('\n' + models if models else ''))
            elif text == '/self':
                if chat.last_self is None:
                    command_output('（尚未发送消息：这是当前说明的预览，发送前会刷新。）')
                    command_output(build_self_description(chat.cfg, chat.budget, memory_mode(chat.memory),
                                                          chat.tools, chat.voice is not None and chat.tools is not None))
                else:
                    command_output(chat.last_self)
            elif text == '/memory' or text.startswith(('/forget ', '/restore ', '/delete ')):
                command_output(chat.memory.command(text) if chat.memory else '当前没有接入长期记忆。')
            elif text:
                completed = False

                def complete(committed):
                    nonlocal completed
                    if not completed:
                        completed = True
                        if callable(cb := getattr(raw_text, 'complete', None)):
                            cb(committed)

                user_events = getattr(raw_text, 'user_events', None)
                try:
                    chat.turn.persisted = False
                    try:
                        if user_events and chat.user_stop.is_set():
                            raise RequestNotSent('本轮已停止，未发送模型请求。')
                        contexts = [pending_deletion_context(chat), getattr(raw_text, 'runtime_context', None),
                                    chat_delivery.pending_reply_later_context(chat), getattr(chat, 'pending_calendar_context', None),
                                    chat.life_records.claim_daily_hint()]
                        chat.pending_calendar_context = None
                        reply = chat.send(text, extra_context='\n\n'.join(x for x in contexts if x), media=media,
                                          message_id=message_id, user_events=user_events, on_input_committed=complete)
                    except RequestNotSent as exc:
                        if user_events and not chat.turn.persisted and chat.user_stop.is_set():
                            chat_delivery.commit_steer(chat, raw_text, message_id)
                            chat_delivery.record_processing(
                                chat, user_events[0]['message_id'], 'failed', request_id=message_id,
                                message_ids=[row['message_id'] for row in user_events], reason=str(exc))
                            chat.history, chat.rounds = chat.recent()
                            completed = chat.turn.persisted = True
                        raise
                    finally:
                        complete(chat.turn.persisted)
                except (TooLong, RequestFailed, EmptyReplyError, BudgetExceeded, RequestNotSent) as exc:
                    if isinstance(exc, (EmptyReplyError, BudgetExceeded)):
                        chat.history, chat.rounds = chat.recent()
                    rows = getattr(raw_text, 'user_events', None) or ({'media': media, 'source': source},)
                    if chat.turn.persisted or not all(
                        isinstance(item := row.get('media'), dict) and item.get('kind') != 'voice'
                        and not external_chat_source(row.get('source')) for row in rows
                    ):
                        output(ChatOutput(getattr(exc, 'chat_message', str(exc)), request_id=message_id, is_error=True))
                    if not isinstance(exc, TooLong):
                        notify_dropped()
                    continue
                chat_delivery.emit_reply_bubbles(chat, output)
                calendar_agreements.consider(text, str(reply))
                notify_dropped()
            if external_command:
                chat.commit_incoming([message_id])
    except (KeyboardInterrupt, EOFError):
        output('\n已退出，已保存的记录仍在；未完成请求的预留额可用 /cost 查看。')
    finally:
        chat.stop_memory_background_tasks()
        chat.mcp_services.close()
