"""Reply cadence: deferred replies (reply_later), deliberate silence (stay_silent), and request-reply wakeups."""

from datetime import datetime, timedelta
import json
import uuid

from veil.chat import delivery as chat_delivery, processing
from veil.core.agent_types import ChatOutput, RequestFailed, TooLong, UserError, identity_text, is_shared_chat_message, now, timeline_time
from veil.core.facts import decode_tool_arguments


def _read_reply_later(chat, batches=None, *, due_by=None):
    path = chat.store.root / chat.cfg.id / 'reply-later.json'
    try:
        saved = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(saved, dict) or any(not isinstance(saved.get(k, []), list) for k in ('pending', 'wake_log')):
            raise ValueError('invalid reply-later ledger')
    except FileNotFoundError:
        return {'pending': [], 'wake_log': []}
    except (OSError, ValueError) as exc:
        raise UserError('定时回复记录读不到，原记录未改动。') from exc

    pending = [r for r in saved.get('pending', []) if isinstance(r, dict) and r.get('state') == 'pending'
               and r.get('reply_origin') and (due_by is None or timeline_time(r.get('due')) <= due_by)]
    if not pending:
        return saved
    if batches is None:
        batches = processing.processing_batches(chat)
    users = processing.user_inputs(chat.history_events)
    for row in pending:
        batch = batches.get(row['batch_id'])
        if not batch:  # Older reminders used a random batch ID.
            batch = next((b for b in batches.values() if b.get('request_id') == row['reply_origin']), {})
        ids = batch.get('message_ids') or [row['batch_id']]
        if not batch and ids[0] not in users and not row.get('regenerate'):
            continue  # A legacy wake without a traceable input keeps its original note.
        if target := row.get('regenerate'):
            if ids[0] not in users or not any(r['message_id'] == target for r in processing.latest_reply_group(chat.history_events, ids)):
                row.update(state='cancelled', note='')
                continue
        elif any(mid not in users for mid in ids):
            # Messages outside the recent window are still valid sources.
            users.update((r['message_id'], r) for r in chat.store.read_incremental(chat.path)[chat.session_start:]
                         if r.get('role') == 'user' and r.get('message_id') in ids and is_shared_chat_message(r))
        remaining = [mid for mid in ids if mid in users]
        if not remaining and batch.get('message_ids'):
            row.update(state='cancelled', note='')
        elif remaining and (len(remaining) != len(ids) or any(
                timeline_time(users[mid].get('edited_at')) > timeline_time(row.get('created_at')) for mid in remaining)):
            row['note'] = 'Original input changed. Recheck the remaining messages: ' + ', '.join('chat:' + mid for mid in remaining)
    if any(r['state'] == 'cancelled' for r in pending):
        _save_reply_later(chat, saved)
    return saved


def _save_reply_later(chat, saved):
    try:
        chat.store.replace(f'{chat.cfg.id}/reply-later.json', saved)
    except OSError as exc:
        raise UserError('定时回复状态保存失败，请检查本机存储。') from exc


def cancel_reply_later(chat, *, answered_batch=None):
    saved = _read_reply_later(chat)
    dropped = 0
    for row in saved.get('pending', []):
        if not isinstance(row, dict) or row.get('state') != 'pending':
            continue
        if answered_batch and row.get('batch_id') != answered_batch:
            continue
        row['state'] = 'cancelled_by_request_reply' if answered_batch else 'cancelled_by_peter'
        dropped += 1
    if dropped:
        _save_reply_later(chat, saved)
    return dropped


def reply_later(chat, arguments):
    try:
        args = decode_tool_arguments(arguments)
    except (ValueError, TypeError):
        args = None
    if chat.turn.force_reply:
        msg = identity_text('reply_later is unavailable because {user_name} requested an actual reply now.', chat.cfg)
        return msg, '被拒绝', 'reply_later'
    if isinstance(args, dict) and args.get('cancel') is True and set(args) == {'cancel'}:
        try:
            dropped = cancel_reply_later(chat)
        except UserError as exc:
            return str(exc), '出错', 'reply_later'
        chat.turn.reply_later_called = False
        msg = f'Cancelled {dropped} pending reply_later reminder(s).' if dropped else 'No reply_later is pending.'
        return msg, '成功', 'reply_later'
    valid_args = (
        isinstance(args, dict)
        and not (set(args) - {'minutes', 'at', 'note'})
        and isinstance(args.get('note'), str)
        and bool(args['note'].strip())
        and (('minutes' in args) != ('at' in args))
    )
    if not valid_args:
        return 'Give exactly one of minutes or at, plus a non-empty note.', '被拒绝', 'reply_later'
    current = datetime.now().astimezone()
    try:
        if 'minutes' in args:
            if type(args['minutes']) is not int or args['minutes'] < 1:
                raise ValueError
            due = current + timedelta(minutes=args['minutes'])
        else:
            parsed = datetime.fromisoformat(args['at'])
            due = (parsed.replace(tzinfo=current.tzinfo) if parsed.tzinfo is None else parsed).astimezone()
    except (ValueError, TypeError, OverflowError):
        return 'The reply_later time is invalid.', '被拒绝', 'reply_later'
    tcfg = chat.cfg.tools or {}
    max_hours = int(tcfg.get('reply_later_max_hours', 24))
    if due <= current or due > current + timedelta(hours=max_hours):
        return f'reply_later must be in the future and no more than {max_hours} hours away.', '被拒绝', 'reply_later'
    try:
        saved = _read_reply_later(chat)
    except UserError as exc:
        return str(exc), '出错', 'reply_later'
    rows = [x for x in saved.get('pending', []) if isinstance(x, dict)]
    max_pending = int(tcfg.get('reply_later_max_pending', 3))
    max_def = int(tcfg.get('reply_later_max_deferrals', 2))
    if sum(x.get('state') == 'pending' for x in rows) >= max_pending:
        return f'At most {max_pending} reply_later reminders may be pending at once.', '被拒绝', 'reply_later'
    turn = chat.turn
    batch = turn.processing_batch or turn.reply_later_batch or turn.regeneration_parent_message_id or uuid.uuid4().hex
    if sum(x.get('batch_id') == batch for x in rows) >= max_def:
        return f'The same message batch may be postponed at most {max_def} times.', '被拒绝', 'reply_later'
    rows.append(
        {
            'id': uuid.uuid4().hex,
            'batch_id': batch,
            **({'regenerate': min(turn.regeneration_replaced_ids)} if turn.regeneration_replaced_ids else {}),
            'due': due.isoformat(),
            'note': args['note'].strip(),
            'created_at': current.isoformat(),
            'state': 'pending',
            'reply_route': chat.turn.reply_route or [None],
            'reply_origin': chat.turn.reply_origin,
        }
    )
    _save_reply_later(chat, {'pending': rows, 'wake_log': saved.get('wake_log', [])})
    turn.reply_later_called = True
    return f'Reminder saved for {due.isoformat()}.', '成功', 'reply_later'


def stay_silent(chat):
    if chat.turn.autonomy:
        if chat.turn.reply_later_batch:
            return 'No reply sent. You can continue your autonomous activity.', '成功', 'stay_silent'
        return 'stay_silent needs an incoming chat message.', '被拒绝', 'stay_silent'
    if chat.turn.force_reply:
        msg = identity_text('{user_name} pressed Request Reply, so this turn needs actual message text.', chat.cfg)
        return msg, '被拒绝', 'stay_silent'
    chat.turn.ending = 'silent'
    return 'Staying silent. Your turn ends here.', '成功', 'stay_silent'


def _pending_reply_later(chat):
    try:
        saved = _read_reply_later(chat)
    except UserError:
        return []
    return [x for x in saved.get('pending', []) if isinstance(x, dict) and x.get('state') == 'pending']


def pending_reply_later_context(chat):
    pending = _pending_reply_later(chat)
    if not pending:
        return None
    lines = '\n'.join(f'- due {r.get("due")}: {r.get("note")}' for r in pending)
    return 'Pending reply_later choices from earlier turns:\n' + lines


def reconcile_reply_later(chat, batches):
    try:
        saved = _read_reply_later(chat, batches)
    except UserError:
        return
    rows = [r for r in saved.get('pending', []) if isinstance(r, dict) and r.get('state') == 'claimed']
    if not rows:
        return
    stamp = now()
    for row in rows:
        batch = f'reply_later:{row.get("id")}'
        state = batches.get(batch, {}).get('state')
        if state not in ('replied', 'failed', 'silent', 'reply_later'):
            state = 'failed'
            processing.record_processing(chat, batch, state, request_id=batch, reason='进程中断，未完成投递')
        row.update(state=state, finished_at=stamp)
    _save_reply_later(chat, saved)


def resume_receipt(chat, task, output, *, terminal):
    prefix = '自动续跑失败' if terminal['status'] == 'exhausted' else '自动续跑已停止'
    reason = str(terminal.get('failure_reason') or terminal.get('cancel_reason') or '').strip()
    suffix = f'原因：{reason}' if reason else ''
    output(
        ChatOutput(
            prefix + '，这条消息没有完成。' + suffix, request_id=terminal.get('request_id') or None, is_error=True
        )
    )


def _same_local_day(stamp, current):
    try:
        return datetime.fromisoformat(stamp).astimezone().date() == current.date()
    except ValueError:
        return False


def claim_due_reply_later(chat):
    current = datetime.now().astimezone()
    saved = _read_reply_later(chat, due_by=current.timestamp())
    wakes = [s for s in saved.get('wake_log', []) if isinstance(s, str) and _same_local_day(s, current)]
    daily = int((chat.cfg.tools or {}).get('reply_later_daily_wakes', 20))
    ctrl = chat.autonomy_controller
    for row in saved.get('pending', []):
        if not isinstance(row, dict) or row.get('state') != 'pending':
            continue
        try:
            due = datetime.fromisoformat(row['due']).astimezone()
        except (ValueError, TypeError, KeyError):
            continue
        if ctrl and ctrl.quiet_enabled() and (bounds := ctrl._quiet_bounds(due)):
            due, row['due'] = bounds[1], bounds[1].isoformat()
        if due > current:
            continue
        if len(wakes) >= daily:
            return {'daily_cap': current.date().isoformat()}
        row['state'] = 'claimed'
        saved['wake_log'] = [*wakes, current.isoformat()][-100:]
        _save_reply_later(chat, saved)
        batch_id = f'reply_later:{row.get("id")}'
        processing.record_processing(chat, batch_id, 'pending', request_id=batch_id)
        return row
    return None


def _finish_reply_later(chat, due, state, reason=''):
    batch_id = f'reply_later:{due.get("id")}'
    processing.record_processing(chat, batch_id, state, request_id=batch_id, reason=reason)
    try:
        saved = _read_reply_later(chat)
    except UserError:
        return batch_id
    for row in saved.get('pending', []):
        if isinstance(row, dict) and row.get('id') == due.get('id'):
            extra = {'reason': str(reason)[:500]} if reason else {}
            row.update(state=state, finished_at=now(), **extra)
            _save_reply_later(chat, saved)
            break
    return batch_id


def _reply_request(chat, text, deferred=None):
    if deferred:
        origin = deferred.get('reply_origin')
        batch_id = deferred.get('batch_id')
        route = deferred.get('reply_route', [deferred.get('reply_source')])
    else:
        origin = next((r.get('request_id') for r in reversed(chat.history_events)
                       if r.get('role') == 'user' and is_shared_chat_message(r)), None)
        batch_id, route = None, chat.reply_route_for_request(origin)

    if deferred and (target := deferred.get('regenerate')):
        request = processing.prepare_regeneration(chat, target, batch_id=batch_id)
    else:
        batch = processing.reply_input_batch(chat, origin, batch_id=batch_id)
        retry_id = batch['request_id'] if batch else (origin if chat.investigation.resumes(origin) else None)
        request = dict(text=text, persist_user=False, retry_batch=batch, retry_of_request_id=retry_id)
    return dict(request, reply_later_batch=batch_id or (deferred and deferred.get('id')),
                reply_origin=origin, reply_route=route)


def request_reply(chat, queued, output):
    if 'last_reply' in queued and processing.latest_reply_message_id(chat) != queued['last_reply']:
        return
    try:
        pending = _pending_reply_later(chat)
        deferred = pending[-1] if pending else None
        request = _reply_request(chat, identity_text('{user_name} pressed Request Reply.', chat.cfg), deferred)
        notice = identity_text('{user_name} pressed Request Reply: she wants an actual reply now.', chat.cfg)
        if deferred:
            notice += f'\nYour reply_later note: {deferred.get("note")}'
        chat.send(**request, force_reply=True, extra_context=notice)
        chat_delivery.emit_reply_bubbles(chat, output)
        if (batch := request.get('retry_batch')) and chat.turn.delivered:
            chat.paused_tasks.cancel_paused_task('reply_delivered', request_id=batch['request_id'])
    except (TooLong, RequestFailed, UserError) as exc:
        output(ChatOutput(getattr(exc, 'chat_message', str(exc)), is_error=True))


def interrupted_wake(chat, reply, output, text, event_id):
    if not (chat.user_stop.is_set() and not str(reply or '').strip() and not chat.turn.delivered):
        return False
    entry = chat.user_notices.record_timeline(text, kind='interrupted_wake', event_id=event_id)
    if entry:
        publish = getattr(chat, 'publish_timeline', None)
        if callable(publish):
            publish(entry)
        else:
            output(ChatOutput(entry['content']))
        chat.history, chat.rounds = chat.recent()
    return True


def reply_later_due(chat, due, output):
    batch_id = due.get('batch_id')
    extra = f'Your reply_later reminder is due now. Your note: {due.get("note")}\n' + (
        pending_reply_later_context(chat) or ''
    )
    try:
        request = _reply_request(chat, 'A reply_later reminder became due.', due)
        reply = chat.send(**request, extra_context=extra)
        failure = None
    except (TooLong, RequestFailed, UserError) as exc:
        reply, failure = None, exc
    event_id = f'interrupted:reply:{batch_id}' if batch_id else None
    if interrupted_wake(chat, reply, output, '系统通知：定时回复唤醒被用户打断，未发出回复。', event_id):
        _finish_reply_later(chat, due, 'failed', reason='用户叫停')
    elif failure:
        rid = _finish_reply_later(chat, due, 'failed', reason=str(failure))
        output(ChatOutput(str(failure), request_id=rid, is_error=True))
    else:
        state, _, reason = chat.turn.resolve_outcome(stopped=chat.user_stop.is_set())
        rid = _finish_reply_later(chat, due, state, reason)
        if reason:
            output(ChatOutput(reason, request_id=rid, is_error=True))
        chat_delivery.emit_reply_bubbles(chat, output)
