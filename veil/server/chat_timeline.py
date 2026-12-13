"""Restore the bounded chat timeline and message receipts at startup."""
from datetime import datetime

from veil.chat.delivery import read_reply_later
from veil.core.agent_types import ChatOutput, UserError, now


PROCESSING_LOG = 'message-processing.jsonl'


def post_message_action(handler, body):
    action, message_id = body.get('action'), body.get('message_id')
    if action == 'read':
        from veil.chat.delivery import record_read_receipts
        if handler.hub.chat is None:
            handler._send(409, {'ok': False})
            return
        try:
            with handler.hub.cond:
                record_read_receipts(handler.hub.chat, body.get('message_ids'))
        except UserError as exc:
            handler._send(400, {'ok': False, 'error': str(exc)})
        except OSError:
            handler._send(503, {'ok': False, 'error': '已读未能保存。'})
        else:
            handler._send(200, {'ok': True})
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


def restore_chat_timeline(hub, chat):
    for message in chat.history_events:
        media = message.get('media') or (hub.media_for_request(message.get('request_id'))
                                         if message['role'] == 'user' else None)
        if message['role'] == 'assistant' and isinstance(media, dict):
            media = hub.register_voice_media(media)
        attachments = timeline_attachments(hub, message.get('attachments'))

        hub.push(message['role'], message['content'], time=message['time'], history=True,
                 message_id=message['message_id'], request_id=message.get('request_id'),
                 favorite=message.get('favorite') is True,
                 memory_refs=message.get('memory_refs', []),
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
