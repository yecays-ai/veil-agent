"""Restore the bounded chat timeline and message receipts at startup."""
from datetime import datetime

from veil.chat.delivery import read_reply_later
from veil.core.agent_types import ChatOutput, UserError, now, timeline_time


PROCESSING_LOG = 'message-processing.jsonl'
REACTION_REPLY_WINDOW_SECONDS = 300


class ChatAction:
    def __init__(self, action, payload):
        self.action = action
        self.payload = payload


def post_message_action(handler, body):
    action, message_id = body.get('action'), body.get('message_id')
    if action in ('read', 'react', 'voice_state'):
        if handler.hub.chat is None:
            handler._send(409, {'ok': False})
            return
        try:
            with handler.hub.cond:
                if action == 'read':
                    from veil.chat.delivery import record_read_receipts
                    record_read_receipts(handler.hub.chat, body.get('message_ids'))
                    extra = {}
                elif action == 'react':
                    from veil.chat.interactions import record_user_reaction
                    reactions = record_user_reaction(handler.hub.chat, message_id, body.get('emoji', ''))
                    handler.hub.push('message_updated', '', message_id=message_id, reactions=reactions)
                    extra = {'reactions': reactions}
                else:
                    from veil.chat.interactions import record_voice_state
                    voice = record_voice_state(handler.hub.chat, message_id, body.get('state'))
                    extra = {'voice': voice}
        except UserError as exc:
            handler._send(400, {'ok': False, 'error': str(exc)})
        except OSError:
            handler._send(503, {'ok': False, 'error': '互动状态未能保存。'})
        else:
            handler._send(200, {'ok': True, **extra})
        return
    if action == 'heart':
        try:
            chat = handler.hub.chat
            if chat is None or not isinstance(message_id, str):
                raise UserError('当前消息不可用。')
            _, row = chat.message_record(message_id)
            if row.get('role') != 'assistant' or row.get('recalled') or chat.is_replaced_reply(row):
                raise UserError('这条消息没有可查看的心情。')
        except UserError as exc:
            handler._send(409, {'ok': False, 'message': str(exc)})
        else:
            handler._send(200, {'ok': True, 'note': row.get('heart_note'), 'time': row.get('time')})
        return
    if action == 'memory':
        try:
            items = handler.hub.message_memory(message_id)
        except UserError as exc:
            handler._send(409, {'ok': False, 'message': str(exc)})
        else:
            handler._send(200, {'ok': True, 'items': items,
                             'kinds': handler.hub.message_memory_kinds(message_id, items)})
        return
    result = handler.hub.message_action(action, message_id, message_ids=body.get('message_ids'),
                                content=body.get('content'), favorite=body.get('favorite'),
                                card=body.get('card'))
    accepted = result in ('已开始重新生成。', '消息已删除。', '已删除所选消息。', '消息已撤回。',
                          '消息已更新。', '已收藏消息。', '已取消收藏。', '虚拟卡片已发送。',
                          '虚拟卡片状态已更新。')
    if accepted and action == 'favorite' and handler.hub.chat is not None:
        from veil.chat.interactions import record_user_favorite_event
        try:
            with handler.hub.cond:
                record_user_favorite_event(handler.hub.chat, message_id, body.get('favorite'))
        except OSError:
            pass
    handler._send(200 if accepted else 409,
               {'ok': accepted, 'message': result, 'action': action if accepted else None})
    return


def _chat_processing(chat):
    """Project ordinary batches onto surviving user messages in the current conversation."""
    users = {row['message_id']: row.get('request_id') for row in chat.history_events
             if row.get('role') == 'user' and not row.get('recalled')}
    latest = {}
    for row in chat.store.read(f'{chat.cfg.id}/{PROCESSING_LOG}'):
        batch = row.get('batch_id')
        if batch and not batch.startswith('reply_later:'):
            previous = latest.get(batch, {})
            latest[batch] = {**previous, **row}
    for batch, row in reversed(latest.items()):
        msg_id = next((key for key in (row.get('message_ids') or [batch]) if key in users), None)
        request_id = row.get('request_id')
        if msg_id or (request_id and request_id in users.values()):
            yield {**row, 'request_id': users.get(msg_id) or request_id or batch}


def latest_user_request(chat):
    return next((row.get('request_id') for row in reversed(chat.history_events)
                 if row.get('role') == 'user' and not row.get('recalled')), None)


def latest_reply_message_id(chat):
    return next((row.get('message_id') for row in reversed(chat.history_events)
                 if row.get('role') == 'assistant' and row.get('origin') == 'reply' and not row.get('recalled')), None)


def queue_request_reply(hub):
    with hub.cond:
        if hub.stopping or hub.stopped:
            return False
        with hub.inbox.mutex:
            if any(isinstance(item, ChatAction) and item.action == 'request_reply'
                   for item in hub.inbox.queue):
                return True
        queued = {}
        if hub.busy and not hub.autonomy_busy and hub.chat is not None:
            queued['last_reply'] = latest_reply_message_id(hub.chat)
        hub.inbox.put(ChatAction('request_reply', queued))
        if hub.autonomy_busy:
            hub.autonomy_interrupted.set()
        hub.busy = True
        return True


def failed_chat_batch(chat, request_id):
    return next((row for row in _chat_processing(chat)
                 if request_id and row['request_id'] == request_id and row['state'] in ('failed', 'pending')), None)


def settle_chat_reply(chat, batch):
    if batch:
        chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}',
                          {'batch_id': batch['batch_id'], 'state': 'replied', 'at': now()})
        chat.model_router.cancel_paused_task('reply_delivered', request_id=batch['request_id'])


def reply_delivered_since(chat, task):
    created = datetime.fromisoformat(task['created_at'])
    return any(row['request_id'] == task.get('request_id') and row['state'] == 'replied'
               and datetime.fromisoformat(row['at']) >= created for row in _chat_processing(chat))


def resume_input_is_current(chat, task):
    request_id = task.get('request_id')
    if not request_id:
        return True
    history = chat._chat_rows()
    rows = {row['message_id']: row for row in history[chat.session_start:]
            if row.get('role') == 'user' and row.get('request_id') == request_id}
    if any(row.get('recalled') for row in rows.values()):
        return False
    processing = chat.store.read(f'{chat.cfg.id}/{PROCESSING_LOG}')
    batch = next((row.get('batch_id') for row in reversed(processing)
                  if row.get('request_id') == request_id and row.get('state') == 'failed'), None)
    if not batch:
        return bool(rows) or not any(row.get('request_id') == request_id and row.get('role') == 'user'
                                     for row in history[:chat.session_start])
    original_ids = next((row['message_ids'] for row in processing
                         if row.get('batch_id') == batch and row.get('message_ids')), ())
    return bool(rows) and {key for key in original_ids if key} <= rows.keys()


def _restore_unresolved(hub, chat):
    latest = next((row for row in reversed(chat.history_events) if row.get('role') == 'user'), None)
    if not latest or latest.get('recalled'):
        return
    request_id = latest.get('request_id') or latest['message_id']
    row = failed_chat_batch(chat, request_id)
    if not row:
        return
    if row['state'] == 'failed':
        reason = row.get('reason') or '上一轮未完成回复。'
    elif any(msg.get('role') == 'assistant' and msg.get('request_id') == request_id
             for msg in chat.history_events):
        reason = '上一轮生成时服务中断，已发出的消息保留。'
    else:
        reason = '上一轮回复在生成中被中断，没有完成。'
    hub.output(ChatOutput(reason, request_id=request_id, is_error=True))


def reconcile_reply_later(chat):
    """Settle reply-later rows left 'claimed' by a crash; silent, never replays a bubble."""
    path = f'{chat.cfg.id}/reply-later.json'
    try:
        saved = read_reply_later(chat)
    except UserError:
        return
    pending = saved.get('pending', [])
    rows = [row for row in pending if isinstance(row, dict) and row.get('state') == 'claimed']
    if not rows:
        return
    last = {}
    for record in chat.store.read(f'{chat.cfg.id}/message-processing.jsonl'):
        if isinstance(record, dict) and record.get('batch_id'):
            last[record['batch_id']] = record.get('state')
    stamp = datetime.now().astimezone().isoformat()
    for row in rows:
        batch = f'reply_later:{row.get("id")}'
        state = last.get(batch)
        if state not in ('replied', 'failed', 'silent', 'reply_later'):
            state = 'failed'
            chat.store.append(f'{chat.cfg.id}/message-processing.jsonl',
                              {'batch_id': batch, 'request_id': batch, 'state': state,
                               'at': stamp, 'reason': '进程中断，未完成投递'})
        row['state'] = state
        row['finished_at'] = stamp
    chat.store.replace(path, saved)


def timeline_attachments(hub, attachments):
    return [info for item in attachments or [] if isinstance(item, dict)
            if (info := hub.attachment_info(item.get('id')))]


def project_timeline_quotes(chat, events):
    references = {row['reply_to'] for row in events if row.get('reply_to')}
    if not references:
        return events
    sources = {row['message_id']: row.get('content', '')[:200] for row in chat._chat_rows()
               if row['message_id'] in references and row.get('role') == 'user' and not row.get('recalled')}
    return [{**row, 'quote_text': sources.get(row['reply_to'])} if row.get('reply_to') else row
            for row in events]


def _offer_reaction_reply(hub, payload):
    # One ordinary chat opportunity; when Lan is already speaking, let her message carry the reaction.
    with hub.cond:
        if not hub.ready or hub.busy or hub.stopping or hub.stopped or hub.is_user_composing():
            return
        last = next((row for row in reversed(hub.events)
                     if row['kind'] in ('user', 'assistant') and row.get('message_id')), None)
        if (last and last['kind'] == 'assistant' and last['message_id'] == payload['message_id']
                and 0 <= timeline_time(payload['time']) - timeline_time(last['time']) <= REACTION_REPLY_WINDOW_SECONDS):
            from veil.chat.request_context import wrap_untrusted_tool_data
            notice = wrap_untrusted_tool_data(
                'chat_reaction', 'Chat reaction:', f"{payload['text']} [chat:{last['message_id']}]")
            reaction = (last['message_id'], payload['time'], payload['emoji'])
            hub.inbox.put(ChatAction('system_notice', (notice, (), reaction)))
            hub.busy = True


def publish_interaction_update(hub, chat, payload):
    """Project interaction updates into the chat UI and send phone push when warranted."""
    kind = payload.get('kind')
    mid = payload.get('message_id')
    name = getattr(getattr(chat, 'cfg', None), 'name', '对方')
    if kind == 'user_activity':
        hub.push('interaction_activity', payload['text'], time=payload['time'])
        if payload.get('offer_reply'):
            _offer_reaction_reply(hub, payload)
        return
    if kind in ('react', 'unreact') and mid:
        hub.push('message_updated', '', message_id=mid, reactions=payload.get('reactions') or {})
    elif kind in ('favorite', 'unfavorite') and mid:
        hub.push('message_updated', '', message_id=mid,
                 character_favorite=bool(payload.get('character_favorite')))
    excerpt = payload.get('excerpt') or ''
    quote = f'「{excerpt}」' if excerpt else ''
    text = ''
    if kind == 'favorite' and payload.get('soft_notice'):
        text = f'{name} 收藏了你的消息{("：" + quote) if quote else ""}'
    elif kind == 'react' and payload.get('soft_notice'):
        text = f'{name} 给消息贴了 {payload.get("emoji", "")}{(" " + quote) if quote else ""}'
    elif kind == 'chat_review' and payload.get('soft_notice'):
        period = payload.get('period') or ''
        text = f'{name} 正在回顾过去的聊天{("（" + period + "）") if period else ""}'
    if text:
        event_id = hub.push('interaction_notice', text, message_id=mid, interaction_kind=kind)
        if kind in ('favorite', 'react'):
            from veil.autonomy import phone_push
            phone_push.notify(chat.cfg, 'interaction', store=chat.store, body=text, view=(hub, event_id))


def restore_chat_timeline(hub, chat):
    from veil.chat.interactions import project_message_states, recent_interaction_activity
    chat.interaction_updated = lambda payload: publish_interaction_update(hub, chat, payload)
    states = project_message_states(chat)
    cutoff = getattr(chat, 'history_window', {}).get('cutoff', '')
    activities = [{'role': 'interaction_activity', 'content': item['text'], 'time': item['time']}
                  for item in recent_interaction_activity(chat, after=cutoff)]
    for message in sorted([*chat.history_events, *activities], key=lambda row: timeline_time(row['time'])):
        if message['role'] == 'interaction_activity':
            hub.push('interaction_activity', message['content'], time=message['time'], history=True)
            continue
        media = message.get('media') or (hub.media_for_request(message.get('request_id'))
                                         if message['role'] == 'user' else None)
        if message['role'] == 'assistant' and isinstance(media, dict):
            media = hub.register_voice_media(media)
        attachments = timeline_attachments(hub, message.get('attachments'))
        state = states.get(message['message_id']) or {}

        hub.push(message['role'], message['content'], time=message['time'], history=True,
                 message_id=message['message_id'], request_id=message.get('request_id'),
                 favorite=message.get('favorite') is True,
                 memory_refs=message.get('memory_refs', []),
                 **({'reactions': state['reactions']} if state.get('reactions') else {}),
                 **({'character_favorite': True} if state.get('character_favorite') else {}),
                 **({'attachments': attachments} if attachments else {}),
                 **({'recalled': True} if message.get('recalled') else
                    {'reply_to': message['reply_to']} if message.get('reply_to') else {}),
                 **({'media': media} if media else {}),
                 **({'virtual_card': message['virtual_card']} if isinstance(message.get('virtual_card'), dict) else {}),
                 **({'virtual_card_event': message['virtual_card_event']} if isinstance(message.get('virtual_card_event'), dict) else {}))
    processing = chat.store.read(f'{chat.cfg.id}/message-processing.jsonl')
    # A pending record can be left by a stopped process. Only the live chat loop
    # may announce processing; replay only durable read receipts.
    read_message_id = next((row.get('read_message_id') for row in reversed(processing)
                            if row.get('read_message_id')), None)
    if read_message_id and any(row.get('message_id') == read_message_id for row in chat.history_events):
        hub.push('message_read', '', message_id=read_message_id)
    _restore_unresolved(hub, chat)
    reconcile_reply_later(chat)
