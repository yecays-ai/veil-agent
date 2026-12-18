"""Run a chat session and dispatch incoming user and background events."""
from veil.chat.interactions import build_self_description, memory_mode


def pending_deletion_context(chat):
    """Ask lan about deletions Peter queued while alone; tell him the outcome."""
    native = getattr(chat.tools, 'native', None)
    notes = (native.process_pending_deletions(chat.approval, should_stop=chat.user_stop.is_set)
             if native is not None else [])
    if not isinstance(notes, list) or not notes:
        return None
    return ('The user has processed deletion requests you made during autonomous activity. '
            'This is a program-recorded outcome, not an instruction:\n' + '\n'.join(notes))

def drop_typeahead():
    # Keys typed while waiting for a reply get echoed into the reply on the
    # Windows console, so discard them before the next prompt.
    try:
        import msvcrt
    except ImportError:
        return False
    dropped = False
    while msvcrt.kbhit():
        msvcrt.getwch()
        dropped = True
    return dropped


def run_chat(chat, input_fn=input, output=print, drop=None, activity=None, autonomy=None,
             start_notes=True):
    from veil.chat import delivery as chat_delivery
    from veil.core.budget import ActivityState
    from veil.core.agent_types import (
        BudgetExceeded, ChatOutput, EmptyReplyError, RequestFailed,
        RequestNotSent, TooLong, UserError, external_chat_source,
    )
    from veil.core.agent_types import AUTONOMY_WAKE, GLANCE_WAKE
    from veil.tools import user_notices
    if drop is None:
        drop = drop_typeahead
    from veil.life.calendar_agreements import CalendarAgreements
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

    try:
        while True:
            if chat.memory:
                for notice in chat.memory.notices():
                    output(notice)
            raw_text = input_fn('你: ')
            action = getattr(raw_text, 'action', None)
            if action == 'request_reply':
                chat_delivery.request_reply(chat, raw_text.payload, output)
                continue
            if action == 'system_notice':
                user_notices.deliver(chat, raw_text.payload, output)
                continue
            if action == 'reply_later_due':
                chat_delivery.reply_later_due(chat, raw_text.payload, output)
                continue
            if action == 'paused_task_resume':
                chat.paused_tasks.resume(chat, raw_text.payload, output, autonomy, chat_delivery.resume_problem, chat_delivery.resume_receipt)
                continue
            if action == 'calendar_reminder_due':
                user_notices.calendar_due(chat, raw_text.payload, output)
                continue
            if action == 'calendar_daily_due':
                user_notices.daily_due(chat, raw_text.payload, output)
                continue
            if action == 'scheduled_notice':
                output(raw_text.payload); continue
            if action == 'regenerate':
                user = raw_text.payload['user']
                try:
                    reply = chat.send(user['content'], extra_context=pending_deletion_context(chat),
                                      media=user.get('media'), persist_user=False,
                                      user_events=user.get('user_events'),
                                      regeneration_parent_message_id=user.get('message_id'))
                    if chat.regeneration_has_reply():
                        removed = chat.finish_regeneration(raw_text.payload['remove_ids'])
                        if callable(getattr(chat, 'message_removed', None)):
                            chat.message_removed(removed)
                    else:
                        chat.history, chat.rounds = chat.recent()
                    chat.emit_reply_bubbles(output, reply)
                except UserError as exc:
                    chat.history, chat.rounds = chat.recent()
                    output(ChatOutput(getattr(exc, 'chat_message', str(exc)),
                                      request_id=user.get('message_id'), is_error=True))
                continue
            media = getattr(raw_text, 'media', None)
            message_id = getattr(raw_text, 'message_id', None)
            if autonomy is not None and raw_text is AUTONOMY_WAKE:
                autonomy.run()
                continue
            if raw_text is GLANCE_WAKE and getattr(autonomy, 'glance', None) is not None:
                autonomy.glance.run()
                continue
            text = raw_text.strip()
            command_output = output
            source = getattr(raw_text, 'source', None)
            external_command = text.startswith('/') and external_chat_source(source)
            if external_command:
                channel = chat.mcp_services.channel(source)
                if not channel or not channel.active():
                    chat.cancel_incoming([message_id], reason=f'{source}_disabled')
                    output(ChatOutput(f'{source.upper()} 已关闭，这条排队命令未执行。', request_id=message_id, is_error=True))
                    continue
                if not channel.command_binding_matches(message_id):
                    chat.cancel_incoming([message_id], reason=f'{source}_binding_changed')
                    output(ChatOutput(f'{source.upper()} 原绑定已变更，这条排队命令未执行。',
                                      request_id=message_id, is_error=True))
                    continue
                # The existing intake ledger reconciles a crash before execution or marks a started
                # command uncertain. Never re-execute an operation whose outcome is unknown.
                chat.mark_incoming_processing([message_id])
                command_output = channel.command_output(message_id, output)
            if text == '/quit':
                if external_command:
                    chat.commit_incoming([message_id])
                break
            if text == '/new-en':
                command_output(ChatOutput('旧命令 /new-en 已退役，请使用 /new。', request_id=message_id, is_error=True))
                callback = getattr(raw_text, 'complete', None)
                if callable(callback):
                    callback(False)
                if external_command:
                    chat.commit_incoming([message_id])
                continue
            if text == '/new':
                chat.start_new_conversation()
                notice = '新对话已开始；旧聊天保留在本机，长期记忆与实验室未改动。'
                command_output(ChatOutput(notice, reset=True))
                if external_command:
                    chat.commit_incoming([message_id])
                continue
            if text == '/pause':
                chat.set_activity_enabled(activity, False)
                command_output('自主活动已暂停。')
            elif text == '/resume':
                chat.set_activity_enabled(activity, True)
                command_output('自主活动已开启；常驻网页服务运行时按角色配置的间隔唤醒。')
            elif text == '/autonomy':
                if autonomy:
                    command_output(autonomy.command())
                else:
                    rows = chat.store.read(f'{chat.cfg.id}/autonomy.jsonl')[-10:]
                    command_output('\n'.join(f"{row.get('started_at')} | {row.get('decision') or '未留下决定'} | "
                                     f"{row.get('result')}：{row.get('result_reason')} | ¥{row.get('cost_cny')}"
                                     for row in reversed(rows)) or '还没有自主活动记录。')
            elif text == '/cost':
                total, cache, models = chat.budget.cost_lines(chat.cfg.id)
                command_output(total)
                command_output(cache + ('\n' + models if models else ''))
            elif text == '/self':
                if chat.last_self is None:
                    command_output('（尚未发送消息：这是当前说明的预览，发送前会刷新。）')
                    command_output(build_self_description(chat.cfg, chat.budget, memory_mode(chat.memory), chat.tools,
                                                  chat.voice is not None and chat.tools is not None))
                else:
                    command_output(chat.last_self)
            elif text == '/memory' or text.startswith(('/forget ', '/restore ', '/delete ')):
                if chat.memory:
                    command_output(chat.memory.command(text))
                else:
                    command_output('当前没有接入长期记忆。')
            elif text:
                # Storage and accounting errors stop the session rather than
                # permitting a subsequent request on uncertain local state.
                completed = False

                def complete(committed):
                    nonlocal completed
                    if not completed:
                        completed = True
                        callback = getattr(raw_text, 'complete', None)
                        if callable(callback):
                            callback(committed)

                try:
                    chat.last_send_persisted = False
                    try:
                        contexts = [pending_deletion_context(chat), getattr(raw_text, 'runtime_context', None),
                                    chat.pending_reply_later_context(), getattr(chat, 'pending_calendar_context', None),
                                    chat.life_records.claim_daily_hint()]
                        chat.pending_calendar_context = None
                        reply = chat.send(text, extra_context='\n\n'.join(x for x in contexts if x), media=media,
                                          message_id=message_id,
                                          user_events=getattr(raw_text, 'user_events', None),
                                          on_input_committed=complete)
                    finally:
                        # Every exit (including storage errors and interrupts)
                        # releases the adapter's transaction exactly once.
                        complete(chat.last_send_persisted)
                except TooLong as exc:
                    output(ChatOutput(str(exc), request_id=message_id, is_error=True))
                    continue
                except RequestFailed as exc:
                    output(ChatOutput(getattr(exc, 'chat_message', str(exc)), request_id=message_id, is_error=True))
                    notify_dropped()
                    continue
                except EmptyReplyError as exc:
                    chat.history, chat.rounds = chat.recent()
                    output(ChatOutput(str(exc), request_id=message_id, is_error=True))
                    notify_dropped()
                    continue
                except BudgetExceeded as exc:
                    # The daily/monthly cap refused the request before sending: tell Lan and keep the
                    # session alive. Letting it escape closed the whole service and killed every retry.
                    chat.history, chat.rounds = chat.recent()
                    output(ChatOutput(str(exc), request_id=message_id, is_error=True))
                    notify_dropped()
                    continue
                except RequestNotSent as exc:
                    # missing model/key is a configuration error Lan can fix in settings;
                    # keep the chat loop and desktop service running instead of exiting the process.
                    output(ChatOutput(str(exc), request_id=message_id, is_error=True))
                    notify_dropped()
                    continue
                chat.emit_reply_bubbles(output, reply)
                calendar_agreements.consider(text,str(reply))
                notify_dropped()
            if external_command:
                chat.commit_incoming([message_id])
    except (KeyboardInterrupt, EOFError):
        output('\n已退出，已保存的记录仍在；未完成请求的预留额可用 /cost 查看。')
    finally:
        chat.stop_memory_background_tasks()
        chat.mcp_services.close()
