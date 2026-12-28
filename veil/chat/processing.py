"""Bind input batches to their persistent receipts, including supplements, retries and regeneration."""
import uuid

from veil.chat import interactions as chat_interactions
from veil.chat.message_media import compact_media
from veil.core.agent_types import (
    ChatOutput,
    UserError,
    identity_text,
    is_shared_chat_message,
    now,
)
from veil.system.ledger_recovery import saving

PROCESSING_STATES = frozenset({'pending', 'replied', 'reply_later', 'silent', 'failed'})


def incoming_rows(rows):
    unique, seen = [], set()
    for row in rows:
        mid = row.get('message_id')
        if not mid or mid not in seen:
            if mid:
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
    ids.discard(None)
    ids.discard('')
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
    turn.input_message_ids = ids = context.mids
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
        chat.mark_incoming_processing(tracked)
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


def finish_steer(chat, request_id, *, failed=False):
    turn = chat.turn
    if ids := turn.steered_message_ids:
        state, _, _ = turn.resolve_outcome(failed=failed)
        record_processing(chat, ids[-1], state, request_id=request_id)
        turn.input_message_ids = ()


def record_processing(chat, batch_id, state, *, message_ids=None, request_id=None, reason='',
                      read_message_id=None, receipt_message_id=None):
    if state not in PROCESSING_STATES:
        raise ValueError(f'invalid processing state: {state!r}')
    record = {'batch_id': batch_id, 'state': state, 'at': now(),
              **({'message_ids': list(message_ids)} if message_ids is not None else {}),
              **({'request_id': request_id} if request_id is not None else {}),
              **({'reason': str(reason)[:500]} if reason else {}),
              **({'read_message_id': read_message_id} if read_message_id else {})}
    chat.store.append(f'{chat.cfg.id}/{chat_interactions.PROCESSING_LOG}', record)
    if state == 'pending' and receipt_message_id:
        publish_message_receipt(chat, 'message_processing', receipt_message_id)
    elif read_message_id:
        publish_message_receipt(chat, 'message_read', read_message_id)
    return record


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


def processing_batches(chat, records=None):
    latest = {}
    for row in chat_interactions.processing_records(chat, records):
        if batch := row.get('batch_id'):
            latest.setdefault(batch, {}).update(row)
    return latest


def reply_input_batch(chat, request_id, *, batch_id=None, batches=None):
    users = {r['message_id']: r.get('request_id') for r in chat.history_events
             if r.get('role') == 'user' and is_shared_chat_message(r)}
    latest = processing_batches(chat) if batches is None else batches
    if batch_id in latest:
        latest = {batch_id: latest[batch_id]}
    for batch, row in reversed(latest.items()):
        # An explicit reminder can follow a first bubble. A general retry cannot reopen that answer.
        if batch.startswith('reply_later:') or (row['state'] == 'replied' and batch != batch_id):
            continue
        mids = [mid for mid in row.get('message_ids') or [batch] if mid in users]
        if not mids and not row.get('message_ids') and row.get('request_id'):
            mids = [mid for mid, rid in users.items() if rid == row['request_id']]
        if mids and (batch == batch_id or request_id == (users[mids[-1]] or row.get('request_id') or batch)):
            return {**row, 'message_ids': mids, 'request_id': users[mids[0]] or request_id}
    return None


def latest_read_message_id(chat, batches=None):
    read = set()
    if batches is None:
        batches = processing_batches(chat)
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
    has_reply = any(chat_interactions.answers(m, latest) for m in chat.history_events)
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
        if chat_interactions.replaceable_reply(latest):
            break
        if (latest.get('role') == 'user' and latest.get('message_id') not in pending_ids
                and not latest.get('recalled') and not latest.get('virtual_card') and not latest.get('virtual_card_event')):
            return []
    else:
        return []
    if not latest.get('request_id') or latest.get('autonomy_run_id'):
        return []
    return [r for r in rows if r.get('request_id') == latest['request_id'] and chat_interactions.replaceable_reply(r)
            and (r.get('input_message_ids') or []) == (latest.get('input_message_ids') or [])]


def prepare_regeneration(chat, message_id, *, batch_id=None):
    rows = chat_interactions.chat_rows(chat)[chat.session_start:]
    if message_id not in {r.get('message_id') for r in chat.history_events}:
        raise UserError('这条消息不在当前对话中，请重新打开菜单后再试。')
    selected = next((r for r in rows if r.get('message_id') == message_id), None)
    rid = selected and selected.get('request_id')
    if not isinstance(rid, str) or not rid or not chat_interactions.replaceable_reply(selected):
        raise UserError(identity_text('这条 {character_name} 回复无法重新生成。', chat.cfg))
    if selected.get('autonomy_run_id'):
        raise UserError(identity_text('{character_name} 自己主动发的消息无法重新生成。', chat.cfg))
    # A supplement received while regenerating already belongs to the deferred answer.
    batch = reply_input_batch(chat, None, batch_id=batch_id) if batch_id else None
    replies = latest_reply_group(rows, batch['message_ids'] if batch else ())
    if selected not in replies:
        raise UserError(identity_text('只能重新生成最近一轮 {character_name} 回复。', chat.cfg))

    users = [r for r in rows if r.get('role') == 'user' and is_shared_chat_message(r)]
    # A retry can take supplements under a new request ID. Its first input still owns the original effects.
    input_ids = batch['message_ids'] if batch else selected.get('input_message_ids') or []
    parent_id = input_ids[0] if input_ids else selected.get('regeneration_parent_message_id')
    # Older replies identify the original batch by its request and the regenerated version by its parent.
    parent = next((r for r in users if r['message_id'] == parent_id), None)
    if parent_id and not parent:
        raise UserError('这轮回复对应的用户消息已删除，无法重新生成。')
    requests = set() if input_ids else {rid, parent.get('request_id') if parent else None} - {None}
    inputs = [dict(r, persisted=True) for r in users if r['message_id'] in input_ids
              or r['message_id'] == parent_id or r.get('request_id') in requests]
    if not inputs:
        raise UserError('找不到这轮回复对应的用户消息。')
    parent_id = parent_id or inputs[0]['message_id']
    if not any(r.get('message_id') == parent_id for r in chat.model_history_events):
        raise UserError('找不到这轮回复对应的上下文。')
    return dict(text='\n'.join(r['content'] for r in inputs), persist_user=False, user_events=inputs,
                regeneration_parent_message_id=parent_id, replaced_replies=replies, retry_batch=batch)
