"""Restore the bounded chat timeline and message receipts at startup."""
import json
from datetime import datetime

from veil.core.agent_types import ChatOutput


def _unresolved_tail(processing):
    """Newest consecutive failed/pending batches, oldest first; a resolved batch ends the search."""
    batches, order = {}, []
    for row in reversed(processing):
        batch = row.get('batch_id')
        if not batch or batch in batches:
            continue
        batches[batch] = row
        order.append(batch)
    unresolved = []
    for batch in order:  # newest batch first, stop at the first one that already ended well
        if batches[batch].get('state') not in ('failed', 'pending'):
            break
        unresolved.append(batches[batch])
    return list(reversed(unresolved[-5:]))


def _restore_unresolved(hub, chat, processing):
    seen = set()
    user_requests = {row.get('message_id'): row.get('request_id') for row in chat.history_events
                     if row.get('role') == 'user'}
    replies = {row.get('request_id') for row in chat.history_events if row.get('role') == 'assistant'}
    for row in _unresolved_tail(processing):
        batch = row.get('batch_id')
        request_id = row.get('request_id') or user_requests.get(batch) or batch
        if not request_id or request_id in seen:
            continue
        seen.add(request_id)
        if row.get('state') == 'failed':
            text = row.get('reason') or '上一轮未完成回复。'
        elif request_id in replies:
            text = '上一轮生成时服务中断，已发出的消息保留。'
        else:
            text = '上一轮回复在生成中被中断，没有完成。'
        hub.output(ChatOutput(text, request_id=request_id, is_error=True))


def reconcile_reply_later(chat):
    """Settle reply-later rows left 'claimed' by a crash; silent, never replays a bubble."""
    path = f'{chat.cfg.id}/reply-later.json'
    try:
        saved = json.loads((chat.store.root / path).read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return
    if not isinstance(saved, dict):
        return
    rows = [row for row in saved.get('pending', [])
            if isinstance(row, dict) and row.get('state') == 'claimed']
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
        if state not in ('replied', 'failed', 'silent'):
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
    _restore_unresolved(hub, chat, processing)
    reconcile_reply_later(chat)
