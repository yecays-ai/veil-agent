"""Restore the bounded chat timeline and message receipts at startup."""
from datetime import datetime

from veil.chat.delivery import read_reply_later
from veil.core.agent_types import ChatOutput, UserError, now, timeline_time


PROCESSING_LOG = 'message-processing.jsonl'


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
    failures = []
    for row in _chat_processing(chat):
        if row['state'] not in ('failed', 'pending'):
            break
        failures.append(row)
        if len(failures) == 5:
            break
    replies = {row.get('request_id') for row in chat.history_events if row.get('role') == 'assistant'}
    for row in reversed(failures):
        request_id = row['request_id']
        if row['state'] == 'failed':
            reason = row.get('reason') or '上一轮未完成回复。'
        elif request_id in replies:
            reason = '上一轮生成时服务中断，已发出的消息保留。'
        else:
            reason = '上一轮回复在生成中被中断，没有完成。'
        hub.output(ChatOutput(reason, request_id=request_id, is_error=True))


def _restore_scheduled_failures(hub, chat, rows):
    cutoff = timeline_time(getattr(chat, 'history_cutoff', ''))
    recent = sorted((row for row in rows if isinstance(row, dict) and row.get('id') and row.get('finished_at')),
                    key=lambda row: timeline_time(row['finished_at']), reverse=True)
    failures = []
    for row in recent:
        if timeline_time(row['finished_at']) <= cutoff or row.get('state') in ('replied', 'silent', 'reply_later'):
            break
        # Corrupt/legacy crash cleanups have no live failure reason on the scheduled record.
        if row.get('state') == 'failed' and row.get('reason') and row['reason'] != '用户叫停':
            failures.append(row)
            if len(failures) == 5:
                break
    for row in reversed(failures):
        hub.output(ChatOutput(row['reason'], request_id=f"reply_later:{row['id']}", is_error=True))


def reconcile_reply_later(chat, hub):
    """Settle reply-later rows left 'claimed' by a crash; silent, never replays a bubble."""
    path = f'{chat.cfg.id}/reply-later.json'
    try:
        saved = read_reply_later(chat)
    except UserError:
        return
    pending = saved.get('pending', [])
    _restore_scheduled_failures(hub, chat, pending)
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


def restore_chat_timeline(hub, chat):
    for message in chat.history_events:
        media = message.get('media') or (hub.media_for_request(message.get('request_id'))
                                         if message['role'] == 'user' else None)
        if message['role'] == 'assistant' and isinstance(media, dict):
            media = hub.register_voice_media(media)
        attachments = [hub.attachment_info(item.get('id')) for item in message.get('attachments', [])
                       if isinstance(item, dict)]
        attachments = [item for item in attachments if item]
        hub.push(message['role'], message['content'], time=message['time'], history=True,
                 message_id=message['message_id'], request_id=message.get('request_id'),
                 favorite=message.get('favorite') is True,
                 memory_refs=message.get('memory_refs', []),
                 **({'attachments': attachments} if attachments else {}),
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
    reconcile_reply_later(chat, hub)
