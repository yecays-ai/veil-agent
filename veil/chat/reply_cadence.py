"""Reply cadence: deferred replies (reply_later), deliberate silence (stay_silent), and request-reply wakeups."""

from datetime import datetime, timedelta
import json
import uuid

from veil.chat import delivery as chat_delivery
from veil.core.agent_types import ChatOutput, RequestFailed, TooLong, UserError, identity_text, now
from veil.core.facts import decode_tool_arguments


def _read_reply_later(chat):
    path = chat.store.root / chat.cfg.id / 'reply-later.json'
    try:
        saved = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(saved, dict) or any(not isinstance(saved.get(k, []), list) for k in ('pending', 'wake_log')):
            raise ValueError('invalid reply-later ledger')
    except FileNotFoundError:
        return {'pending': [], 'wake_log': []}
    except (OSError, ValueError) as exc:
        raise UserError('定时回复记录读不到，原记录未改动。') from exc

    # A replacement stays bound to the latest answer. Ordinary reminders survive partial input deletion.
    pending = [r for r in saved.get('pending', []) if isinstance(r, dict) and r.get('state') == 'pending' and r.get('reply_origin')]
    if not pending:
        return saved
    recent = {r.get('message_id') for r in chat.history_events if r.get('role') == 'user' and not r.get('recalled')}
    missing = [r for r in pending if not r.get('regenerate') and r.get('batch_id') not in recent]
    replacements = [r for r in pending if r.get('regenerate')]
    if not missing and not replacements:
        return saved
    batches = chat_delivery.processing_batches(chat)
    for row in replacements:
        batch_id = row['batch_id']
        ids = batches.get(batch_id, {}).get('message_ids') or [batch_id]
        latest = chat_delivery.latest_reply_group(chat.history_events, ids)
        if batch_id not in recent or ids[0] not in recent or not any(r['message_id'] == row['regenerate'] for r in latest):
            row.update(state='cancelled', note='')
    if missing:
        visible = {r.get('message_id') for r in chat.store.read_incremental(chat.path)[chat.session_start:]
                   if r.get('role') == 'user' and not r.get('recalled') and not r.get('delivery_rejected')}
        for row in missing:
            batch = batches.get(row.get('batch_id'))
            if not batch:  # Older reminders used a random batch ID.
                batch = next((b for b in batches.values() if b.get('request_id') == row['reply_origin']), None)
            if batch and (ids := batch.get('message_ids')) and visible.isdisjoint(ids):
                row.update(state='cancelled', note='')
    if any(r['state'] == 'cancelled' for r in pending):
        _save_reply_later(chat, saved)
    return saved


def _save_reply_later(chat, saved):
    try:
        chat.store.replace(f'{chat.cfg.id}/reply-later.json', saved)
    except OSError as exc:
        raise UserError('定时回复状态保存失败，请检查本机存储。') from exc


def _cancel_reply_later(chat):
    try:
        saved = _read_reply_later(chat)
    except UserError as exc:
        return str(exc), '出错', 'reply_later'
    dropped = 0
    for row in saved.get('pending', []):
        if isinstance(row, dict) and row.get('state') == 'pending':
            row['state'] = 'cancelled_by_peter'
            dropped += 1
    if dropped:
        _save_reply_later(chat, saved)
    if chat.turn.reply_later_called:
        chat.turn.reply_later_called = False
        if not chat.turn.message_turn_done and not chat.turn.silent_chosen:
            chat.turn.turn_done = False
    msg = f'Cancelled {dropped} pending reply_later reminder(s).' if dropped else 'No reply_later is pending.'
    return msg, '成功', 'reply_later'


def reply_later(chat, arguments):
    try:
        args = decode_tool_arguments(arguments)
    except (ValueError, TypeError):
        args = None
    if chat.turn.force_reply:
        msg = identity_text('reply_later is unavailable because {user_name} requested an actual reply now.', chat.cfg)
        return msg, '被拒绝', 'reply_later'
    if isinstance(args, dict) and args.get('cancel') is True and set(args) == {'cancel'}:
        return _cancel_reply_later(chat)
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
    chat.turn.reply_later_called = True
    if not chat.turn.autonomy:
        chat.turn.turn_done = True
    return f'Reminder saved for {due.isoformat()}.', '成功', 'reply_later'


def stay_silent(chat):
    if chat.turn.autonomy:
        if chat.turn.reply_later_batch:
            return 'No reply sent. You can continue your autonomous activity.', '成功', 'stay_silent'
        return 'stay_silent needs an incoming chat message.', '被拒绝', 'stay_silent'
    if chat.turn.force_reply:
        msg = identity_text('{user_name} pressed Request Reply, so this turn needs actual message text.', chat.cfg)
        return msg, '被拒绝', 'stay_silent'
    chat.turn.silent_chosen = chat.turn.turn_done = True
    return 'Staying silent. Your turn ends here.', '成功', 'stay_silent'


def _pending_reply_later(chat, cancel=False):
    try:
        saved = _read_reply_later(chat)
    except UserError:
        return None, None
    pending = [x for x in saved.get('pending', []) if isinstance(x, dict) and x.get('state') == 'pending']
    if not pending:
        return None, None
    if cancel:
        for row in pending:
            row['state'] = 'cancelled_by_request_reply'
        _save_reply_later(chat, saved)
    lines = '\n'.join(f'- due {r.get("due")}: {r.get("note")}' for r in pending)
    return 'Pending reply_later choices from earlier turns:\n' + lines, pending[-1]


def pending_reply_later_context(chat, cancel=False):
    return _pending_reply_later(chat, cancel)[0]


def reconcile_reply_later(chat, records=None):
    try:
        saved = _read_reply_later(chat)
    except UserError:
        return
    rows = [r for r in saved.get('pending', []) if isinstance(r, dict) and r.get('state') == 'claimed']
    if not rows:
        return
    last = chat_delivery.processing_batches(chat, records)
    stamp = now()
    for row in rows:
        batch = f'reply_later:{row.get("id")}'
        state = last.get(batch, {}).get('state')
        if state not in ('replied', 'failed', 'silent', 'reply_later'):
            state = 'failed'
            chat_delivery.record_processing(chat, batch, state, request_id=batch, reason='进程中断，未完成投递')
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
    saved = _read_reply_later(chat)
    current = datetime.now().astimezone()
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
        chat_delivery.record_processing(chat, batch_id, 'pending', request_id=batch_id)
        return row
    return None


def _finish_reply_later(chat, due, state, reason=''):
    batch_id = f'reply_later:{due.get("id")}'
    chat_delivery.record_processing(chat, batch_id, state, request_id=batch_id, reason=reason)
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


def request_reply(chat, queued, output):
    if 'last_reply' in queued and chat_delivery.latest_reply_message_id(chat) != queued['last_reply']:
        return
    try:
        pending_later, deferred = _pending_reply_later(chat)
        current = next((r for r in reversed(chat.history_events)
                        if r.get('role') == 'user' and not r.get('recalled') and not r.get('delivery_rejected')), {})
        current_req = current.get('request_id')
        batch = chat_delivery.unanswered_chat_batch(chat, current_req)
        cp = chat.investigation.read()
        resume = bool(
            current_req and cp and cp.get('request_id') == current_req and cp.get('status') in ('active', 'interrupted')
        )
        reply_route = (
            deferred.get('reply_route', [deferred.get('reply_source')])
            if deferred
            else chat.reply_route_for_request(current_req)
        )
        retry_id = batch['request_id'] if batch else (current_req if resume else None)
        notice = identity_text('{user_name} pressed Request Reply: she wants an actual reply now.', chat.cfg)
        if deferred and deferred.get('regenerate'):
            request = chat_delivery.prepare_regeneration(chat, deferred['regenerate'], batch_id=deferred['batch_id'])
        else:
            request = dict(text=identity_text('{user_name} pressed Request Reply.', chat.cfg),
                           persist_user=False, retry_batch=batch, retry_of_request_id=retry_id)
        chat.send(
            **request, requested_reply=True,
            reply_route=reply_route,
            reply_origin=deferred.get('reply_origin') if deferred else current_req,
            extra_context='\n\n'.join(filter(None, (notice, pending_later))),
        )
        chat_delivery.emit_reply_bubbles(chat, output)
        if batch and chat.turn.delivered:
            chat.paused_tasks.cancel_paused_task('reply_delivered', request_id=retry_id)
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
    origin = due.get('reply_origin')
    extra = f'Your reply_later reminder is due now. Your note: {due.get("note")}\n' + (
        pending_reply_later_context(chat) or ''
    )
    try:
        if target := due.get('regenerate'):
            request = chat_delivery.prepare_regeneration(chat, target, batch_id=batch_id)
        else:
            batch = chat_delivery.unanswered_chat_batch(chat, origin, batch_id=batch_id) if origin else None
            request = dict(text='A reply_later reminder became due.', persist_user=False, retry_batch=batch,
                           retry_of_request_id=batch['request_id'] if batch else None)
        reply = chat.send(**request, reply_later_batch=batch_id, extra_context=extra, reply_origin=origin,
                          reply_route=due.get('reply_route', [due.get('reply_source')]))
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
        state, _, reason = chat.turn.resolve_outcome(stopped=chat.user_stop.is_set(), require_delivery=True)
        rid = _finish_reply_later(chat, due, state, reason)
        if reason:
            output(ChatOutput(reason, request_id=rid, is_error=True))
        chat_delivery.emit_reply_bubbles(chat, output)
