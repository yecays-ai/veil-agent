"""Bind input batches to their persistent receipts, including supplements, retries and regeneration."""
import hashlib
import uuid
from datetime import datetime

from veil.chat.attachment_utils import media_ids
from veil.chat.message_media import compact_media
from veil.core.agent_types import (
    MESSAGE_ID_RE,
    ChatOutput,
    UserError,
    identity_text,
    is_shared_chat_message,
    message_id_for,
    now,
    whisper_payload,
)
from veil.system.ledger_recovery import saving

PROCESSING_STATES = frozenset({'pending', 'replied', 'reply_later', 'silent', 'failed'})


def incoming_rows(rows):
    unique, seen = [], set()
    for row in rows:
        mid = row.get('message_id')
        if mid and mid in seen:
            continue
        seen.add(mid)
        unique.append(row)
    return unique


def incoming_times(chat, message_id, events):
    from veil.life.life_state import _time

    stamp = chat.budget.clock()
    if chat.turn.autonomy:
        return {}, stamp
    parent = chat.turn.regeneration_parent_message_id
    ids = {message_id, parent} | {row.get('message_id') for row in events or () if isinstance(row, dict)}
    ids.difference_update((None, ''))
    if not ids:
        return {}, stamp
    received = {r['message_id']: r['time'] for r in chat.history_events
                if r.get('message_id') in ids and _time(r.get('time'))}
    original = received.get(parent)
    received.update((mid, t) for mid, t in _submission_times(chat, ids, events) if _time(t))
    return received, original or min(received.values(), key=_time, default=stamp)


def _submission_times(chat, ids, events):
    for event in events or ():
        if (mid := event.get('message_id')) in ids and event.get('received_at'):
            ids.remove(mid)
            yield mid, event['received_at']
    if not ids:
        return
    for row in chat.store.read_incremental(f'{chat.cfg.id}/incoming-submissions.jsonl'):
        if isinstance(row, dict) and row.get('state') == 'received' and (mid := row.get('message_id')) in ids:
            yield mid, row.get('time')


def commit_input(chat, context, request_id, received, stamp, persist_user, on_input_committed):
    turn = chat.turn
    turn.reply_origin = turn.reply_origin or request_id
    # Autonomous wake IDs are not chat inputs. Only commit_steer adds incoming messages to a wake.
    turn.input_message_ids = ids = () if turn.autonomy else context.mids
    if not turn.autonomy and persist_user:
        with saving():
            turn.processing_batch = ids[0] if ids else uuid.uuid4().hex
            _save_inputs(chat, context.rows, request_id, received, chat.history_events, stamp)
            record_processing(chat, turn.processing_batch, 'pending', message_ids=ids, request_id=request_id)
            turn.persisted = True
    turn.request_id = request_id
    context.bind_recall_request()
    if turn.persisted:
        if callable(on_input_committed):
            on_input_committed(True)
        if ids:
            publish_message_receipt(chat, 'message_processing', ids[-1])


def _save_inputs(chat, rows, request_id, received, history, stamp=None):
    in_history = {r.get('message_id') for r in history}
    for row in rows:
        mid = row.get('message_id') or uuid.uuid4().hex
        if mid in in_history:
            continue
        chat.store.append(chat.path, {
            'role': 'user', 'content': row['content'], 'request_id': request_id, 'message_id': mid, 'source': row.get('source'),
            **({'time': t} if (t := received.get(mid) or stamp) else {}),
            **({'reply_to': row['reply_to']} if row.get('reply_to') else {}),
            **({'media': compact_media(row['media'])} if isinstance(row.get('media'), dict) else {}),
        })
        in_history.add(mid)
    if tracked := [m for r in rows if (m := r.get('message_id')) and m in received]:
        chat.commit_incoming(tracked)


def commit_steer(chat, events, request_id, complete, *, read_ids=()):
    with saving():
        ids = {e['message_id'] for e in events if e.get('message_id')}
        received = dict(_submission_times(chat, ids, events))
        _save_inputs(chat, events, request_id, received, chat.store.read_incremental(chat.path))
    complete(True)
    if read_ids:
        turn = chat.turn
        turn.input_message_ids = read_ids
        turn.begin_supplement()
        record_processing(chat, read_ids[-1], 'pending', message_ids=read_ids, request_id=request_id, read_message_id=read_ids[-1])


def finish_steer(chat, *, failed=False):
    turn = chat.turn
    if ids := turn.steered_message_ids:
        state, _, _ = turn.resolve_outcome(failed=failed)
        record_processing(chat, ids[-1], state, request_id=turn.request_id)
        turn.input_message_ids = ()
        if turn.ending == 'silent':
            turn.ending = None


def record_processing(chat, batch_id, state, *, message_ids=None, request_id=None, reason='',
                      read_message_id=None, receipt_message_id=None):
    if state not in PROCESSING_STATES:
        raise ValueError(f'invalid processing state: {state!r}')
    record = {'batch_id': batch_id, 'state': state, 'at': now()}
    if message_ids is not None:
        record['message_ids'] = list(message_ids)
    if request_id is not None:
        record['request_id'] = request_id
    if reason:
        record['reason'] = str(reason)[:500]
    if read_message_id:
        record['read_message_id'] = read_message_id
    chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', record)
    if state == 'pending' and receipt_message_id:
        publish_message_receipt(chat, 'message_processing', receipt_message_id)
    elif read_message_id:
        turn = getattr(chat, 'turn', None)
        if turn is None or turn.read_message_id != read_message_id:
            publish_message_receipt(chat, 'message_read', read_message_id)
            if turn is not None:
                turn.read_message_id = read_message_id


def mark_input_read(chat):
    # Reading an input and successfully replying to it are independent facts.
    turn = chat.turn
    if not turn.autonomy and turn.processing_batch and turn.input_message_ids:
        mid = turn.input_message_ids[-1]
        if mid != turn.read_message_id:
            record_processing(chat, turn.processing_batch, 'pending', request_id=turn.request_id, read_message_id=mid)


def finish_processing(chat, *, failure='', request_id=None):
    turn = chat.turn
    if not turn.processing_batch:
        return
    stopped = chat.user_stop.is_set()
    state, read_id, reason = turn.resolve_outcome(stopped=stopped, failed=bool(failure))
    if state == 'failed':
        reason = failure or ('已停止，未发送新回复。' if stopped else reason)
    record_processing(chat, turn.processing_batch, state, request_id=request_id, read_message_id=read_id, reason=reason)


def extend_processing(chat, added):
    turn = chat.turn
    # The model keeps the full conversation. A previous bubble only settles inputs already seen.
    if turn.answered:
        finish_processing(chat)
        turn.processing_batch, turn.input_message_ids = None, ()
        turn.regeneration_parent_message_id = None
    turn.begin_supplement()
    if not added:
        return
    turn.input_message_ids += added
    turn.processing_batch = turn.processing_batch or added[0]
    record_processing(chat, turn.processing_batch, 'pending', message_ids=turn.input_message_ids,
                      request_id=turn.request_id, receipt_message_id=added[-1])


def publish_message_receipt(chat, kind, message_id):
    if (sink := getattr(chat, 'message_receipt_output', None)) is not None:
        sink(ChatOutput('', message_id=message_id, receipt=kind))


class ReceiptIndex:
    """Derived from message-processing.jsonl, discarded by Store on rewrite."""
    def __init__(self, generation=None):
        self.generation = generation
        self.cursor = 0
        self.batches, self.viewed, self.by_message = {}, {}, {}
        self.interactions = []

    def extend(self, rows):
        for row in rows:
            if not isinstance(row, dict):
                continue
            if batch := row.get('batch_id'):
                self.batches[batch] = {**self.batches.get(batch, {}), **row}
            for mid in row.get('viewed_message_ids', ()):
                self.viewed.setdefault(mid, row['time'])
            event = row.get('interaction')
            if isinstance(event, dict) and isinstance(event.get('kind'), str) and isinstance(event.get('at'), str):
                self.interactions.append(event)
                if mid := event.get('message_id'):
                    self.by_message.setdefault(mid, []).append(event)
        self.cursor += len(rows)


def receipt_index(chat):
    # Callers take their snapshot under the store mutex. A partial last line is never indexed twice.
    ledger, extra = chat.store.incremental_state(f'{chat.cfg.id}/{PROCESSING_LOG}')
    if not ledger:
        return ReceiptIndex()
    index = ledger.get('receipts') if not extra else None
    if index is None:
        index = ReceiptIndex((ledger['gen'], extra))
    index.extend(ledger['rows'][index.cursor:] + extra)
    if not extra:
        ledger['receipts'] = index
    return index


def processing_batches(chat):
    with chat.store.mutex:
        latest = receipt_index(chat).batches.copy()
    # A held reply may reach disk before or after the wake closes its input batch.
    # Only a delivered reply to these exact inputs can supersede the earlier outcome.
    for event in chat.history_events:
        ids = event.get('input_message_ids')
        if not ids or not event.get('autonomy_run_id') or event.get('role') != 'assistant':
            continue
        row = latest.get(ids[-1])
        if not row or row.get('request_id') != event.get('request_id'):
            continue
        if row.get('message_ids') == ids and is_shared_chat_message(event):
            latest[ids[-1]] = {**row, 'state': 'replied'}
            latest[ids[-1]].pop('reason', None)
    return latest


def user_inputs(rows):
    return {r['message_id']: r for r in rows if r.get('role') == 'user' and is_shared_chat_message(r)}


def reply_input_batch(chat, request_id, *, batch_id=None, batches=None):
    batches = processing_batches(chat) if batches is None else batches
    users = user_inputs(chat.history_events)
    # Only a named reminder may reopen an already answered batch.
    candidates = (batches[batch_id],) if batch_id in batches else reversed(batches.values())
    for row in candidates:
        batch = row['batch_id']
        if batch.startswith('reply_later:') or (row['state'] == 'replied' and batch != batch_id):
            continue
        source = row.get('request_id')
        if row.get('message_ids') or batch in users:
            ids = [mid for mid in row.get('message_ids') or (batch,) if mid in users]
        elif source and (batch == batch_id or source == request_id):
            ids = [mid for mid, user in users.items() if user.get('request_id') == source]
        else:
            continue
        if not ids:
            continue
        last_request = users[ids[-1]].get('request_id') or source or batch
        if batch == batch_id or last_request == request_id:
            return {**row, 'message_ids': ids, 'request_id': users[ids[0]].get('request_id') or request_id}


def latest_read_message_id(chat, batches=None):
    read = set()
    batches = processing_batches(chat) if batches is None else batches
    for row in batches.values():
        if mid := row.get('read_message_id'):
            read.add(mid)
            ids = row.get('message_ids') or []
            if mid in ids:
                read.update(ids[:ids.index(mid)])
    return next((r['message_id'] for r in reversed(chat.history_events) if r.get('message_id') in read
                 and r.get('role') == 'user' and is_shared_chat_message(r)), None)


def unresolved_chat_notice(chat, batches):
    latest = next((r for r in reversed(chat.history_events) if r.get('role') == 'user'), None)
    if not latest or latest.get('recalled'):
        return None
    rid = latest.get('request_id') or latest['message_id']
    row = reply_input_batch(chat, rid, batches=batches)
    if not row or row['state'] not in ('failed', 'pending'):
        return None
    if row['state'] == 'failed':
        return rid, row.get('reason') or '上一轮未完成回复。'
    has_reply = any(answers(m, latest) for m in chat.history_events)
    if has_reply:
        return rid, '上一轮生成时服务中断，已发出的消息保留。'
    return rid, '上一轮回复在生成中被中断，没有完成。'


def latest_reply_message_id(chat):
    return next(
        (r.get('message_id') for r in reversed(chat.history_events)
         if r.get('role') == 'assistant' and r.get('origin') == 'reply' and not r.get('recalled')),
        None,
    )


def latest_reply_group(rows, pending_ids=()):
    # A single request can answer another group after an interruption.
    for latest in reversed(rows):
        if replaceable_reply(latest):
            break
        if (latest.get('role') == 'user' and latest.get('message_id') not in pending_ids
                and not latest.get('recalled') and not latest.get('virtual_card') and not latest.get('virtual_card_event')):
            return []
    else:
        return []
    if not latest.get('request_id') or latest.get('autonomy_run_id'):
        return []
    return [r for r in rows if r.get('request_id') == latest['request_id'] and replaceable_reply(r)
            and (r.get('input_message_ids') or []) == (latest.get('input_message_ids') or [])]


def _regeneration_inputs(rows, reply, batch):
    users = user_inputs(rows)
    ids = batch['message_ids'] if batch else reply.get('input_message_ids')
    parent = ids[0] if ids else reply.get('regeneration_parent_message_id')
    if parent and parent not in users:
        raise UserError('这轮回复对应的用户消息已删除，无法重新生成。')

    # Legacy versions only name a request, sometimes via the original parent.
    if not ids:
        requests = {reply['request_id'], users.get(parent, {}).get('request_id')} - {None}
        ids = [mid for mid, row in users.items() if mid == parent or row.get('request_id') in requests]
    wanted = set(ids)
    inputs = [dict(row, persisted=True) for mid, row in users.items() if mid in wanted]
    if not inputs:
        raise UserError('找不到这轮回复对应的用户消息。')
    return parent or inputs[0]['message_id'], inputs


def prepare_regeneration(chat, message_id, *, batch_id=None):
    if not any(r.get('message_id') == message_id for r in chat.history_events):
        raise UserError('这条消息不在当前对话中，请重新打开菜单后再试。')
    rows = chat_rows(chat, start=chat.session_start)
    selected = next((r for r in reversed(rows) if r['message_id'] == message_id), None)
    rid = selected and selected.get('request_id')
    if not isinstance(rid, str) or not rid or not replaceable_reply(selected):
        raise UserError(identity_text('这条 {character_name} 回复无法重新生成。', chat.cfg))
    if selected.get('autonomy_run_id'):
        raise UserError(identity_text('{character_name} 自己主动发的消息无法重新生成。', chat.cfg))

    batch = reply_input_batch(chat, None, batch_id=batch_id) if batch_id else None
    replies = latest_reply_group(rows, batch['message_ids'] if batch else ())
    if selected not in replies:
        raise UserError(identity_text('只能重新生成最近一轮 {character_name} 回复。', chat.cfg))
    parent, inputs = _regeneration_inputs(rows, selected, batch)
    if not any(r.get('message_id') == parent for r in chat.model_history_events):
        raise UserError('找不到这轮回复对应的上下文。')
    return dict(text='\n'.join(r['content'] for r in inputs), persist_user=False, user_events=inputs,
                regeneration_parent_message_id=parent, replaced_replies=replies, retry_batch=batch)


PROCESSING_LOG = 'message-processing.jsonl'


def _clean_message_id(value):
    mid = value.strip().removeprefix('chat:') if isinstance(value, str) else ''
    return mid if MESSAGE_ID_RE.fullmatch(mid) else ''


def _parse_iso(stamp):
    try:
        return datetime.fromisoformat(stamp.replace('Z', '+00:00')) if isinstance(stamp, str) and stamp else None
    except ValueError:
        return None


def _is_voice_row(row):
    media = row.get('media') if isinstance(row, dict) else None
    return isinstance(media, dict) and (media.get('kind') == 'voice' or str(media.get('mime') or '').startswith('audio/'))


def submission_digest(text, ids, reply_to=None):
    payload = text.encode('utf-8') + b'\0' + ','.join(ids).encode()
    if reply_to:
        payload += b'\0' + reply_to.encode()
    return hashlib.sha256(payload).digest()


def receipt_digest(row, media_info=None):
    digest = row.get('submission_digest')
    if not digest and media_info and 'state' not in row and row.get('media'):
        # Legacy media can predate the journal. Only its own upload proves the original text.
        info = media_info(row['media'].get('id')) or {}
        if info.get('request_id') == row['message_id']:
            digest = info.get('submission_digest')
    if digest:
        return bytes.fromhex(digest)
    return submission_digest(row.get('content') or '', media_ids(row.get('media')), row.get('reply_to'))


def chat_event(row):
    # Old printer receipts live in chat.jsonl. Derive the ID before changing their display role.
    event = {**row, 'message_id': message_id_for(row)}
    if row.get('print_receipt'):
        event.update(role='system', origin='tool_receipt')
    return event


def conversation_groups(events, start, *, notices=None, ledger=None):
    # Ledger state is discarded on rewrite. Only append-only sessions may reuse groups.
    previous = ledger.pop('conversation', None) if ledger is not None else None
    cursor, groups = start, []
    if previous and previous[0] == start:
        _, cursor, groups, prior_notices = previous
        notices.extend(prior_notices)
        if groups and cursor < len(events):
            groups[-1] = groups[-1].copy()
    for row in events[cursor:]:
        if row.get('deleted'):
            continue
        role = row['role']
        if role not in ('user', 'assistant') or not isinstance(row['content'], str):
            raise ValueError('invalid chat record')
        if row.get('print_receipt'):
            if notices is not None:
                notices.append(chat_event(row))
            continue
        if (role == 'user' and not row.get('delivery_rejected')) or not groups:
            groups.append([])
        groups[-1].append(row)
    if ledger is not None:
        ledger['conversation'] = start, len(events), groups, notices
        return groups.copy()
    return groups


def chat_rows(chat, *, start=0):
    rows = chat.store.read_incremental(chat.path)
    return [chat_event(row) for row in (rows[start:] if start else rows)]


def message_records(chat, ids):
    """Resolve IDs once per ledger generation. Never retain a mutable row across edits."""
    if not ids:
        return []
    with chat.store.mutex:
        ledger, extra = chat.store.incremental_state(chat.path)
        if ledger is None:
            return []
        rows = ledger['rows']
        cursor, positions = ledger.get('message_positions', (0, {}))
        for i in range(cursor, len(rows)):
            if not rows[i].get('deleted'):
                positions.setdefault(message_id_for(rows[i]), []).append(i)
        ledger['message_positions'] = len(rows), positions
        indexes = sorted(i for mid in set(ids) for i in positions.get(mid, ()))
        result = [(i, chat_event(rows[i])) for i in indexes]
        result.extend((i, chat_event(row)) for i, row in enumerate(extra, len(rows))
                      if not row.get('deleted') and message_id_for(row) in ids)
        return result


def quote_sources(chat, rows):
    """Resolve only the quoted messages. Never store a copy of the original text."""
    sources = {}
    for _, row in message_records(chat, {r['reply_to'] for r in rows if r.get('reply_to')}):
        if row.get('role') not in ('user', 'assistant') or not is_shared_chat_message(row) or is_replaced_reply(chat, row):
            continue
        content = row.get('content', '')
        if card := whisper_payload(content):
            hint = card.get('hint')
            content = hint if isinstance(hint, str) and hint else '悄悄话'
        sources[row['message_id']] = (row['role'], content[:200])
    return sources


def find_chat_row(chat, message_id):
    if (mid := _clean_message_id(message_id)) and (matches := message_records(chat, [mid])):
        return matches[-1][1]


def replaceable_reply(row):
    return (row.get('role') == 'assistant' and is_shared_chat_message(row)
            and not any(row.get(k) for k in ('print_receipt', 'virtual_card', 'virtual_card_event')))


def is_replaced_reply(chat, row):
    return bool(chat.turn.regeneration_parent_message_id and row.get('message_id') in chat.turn.regeneration_replaced_ids)


def current_assistant_reply(chat, row):
    return row.get('role') == 'assistant' and not row.get('recalled') and not is_replaced_reply(chat, row)


def answers(reply, row):
    if reply.get('role') != 'assistant' or reply.get('print_receipt'):
        return False
    if ids := reply.get('input_message_ids'):
        return row['message_id'] in ids
    return bool(row.get('request_id') and reply.get('request_id') == row['request_id'])
