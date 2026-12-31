"""Deliver deferred replies and handle explicit silence or Request Reply."""
from datetime import datetime

from veil.chat import delivery as chat_delivery
from veil.chat import followup_context, followups, processing
from veil.core.agent_types import ChatOutput, RequestFailed, TooLong, UserError, identity_text, is_shared_chat_message, now


def stay_silent(chat):
    turn = chat.turn
    if turn.autonomy and not turn.steered_message_ids:
        return 'stay_silent needs an incoming chat message.', '被拒绝', 'stay_silent'
    if turn.force_reply:
        msg = identity_text('{user_name} pressed Request Reply, so this turn needs actual message text.', chat.cfg)
        return msg, '被拒绝', 'stay_silent'
    if turn.last_followup_id and turn.input_message_ids:
        saved = followups.read(chat)
        for row in followups.active(saved):
            if row.get('id') == turn.last_followup_id:
                row['deferred'] = True
                if turn.regeneration_replaced_ids and not turn.delivered:
                    row['regenerate'] = min(turn.regeneration_replaced_ids)
                followups.save(chat, saved)
                break
    turn.ending = 'silent'
    if turn.autonomy:
        return 'No reply sent. You can continue your autonomous activity.', '成功', 'stay_silent'
    return 'Staying silent. Your turn ends here.', '成功', 'stay_silent'


def reconcile_reply_later(chat, batches):
    try:
        saved = followups.read(chat, batches)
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
    followups.save(chat, saved)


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
    saved = followups.read(chat, due_by=current.timestamp())
    wakes = [s for s in saved.get('wake_log', []) if isinstance(s, str) and _same_local_day(s, current)]
    daily = int((chat.cfg.tools or {}).get('reply_later_daily_wakes', 20))
    ctrl = chat.autonomy_controller
    for row in followups.active(saved):
        try:
            due = datetime.fromisoformat(row['due']).astimezone()
        except (ValueError, TypeError, KeyError, OverflowError):
            continue
        if ctrl and ctrl.quiet_enabled() and (bounds := ctrl._quiet_bounds(due)):
            due, row['due'] = bounds[1], bounds[1].isoformat()
        if due > current:
            continue
        if len(wakes) >= daily:
            return {'daily_cap': current.date().isoformat()}
        row['state'] = 'claimed'
        saved['wake_log'] = [*wakes, current.isoformat()][-100:]
        followups.save(chat, saved)
        batch_id = f'reply_later:{row.get("id")}'
        processing.record_processing(chat, batch_id, 'pending', request_id=batch_id)
        return row
    return None


def _finish_reply_later(chat, due, state, reason=''):
    batch_id = f'reply_later:{due.get("id")}'
    processing.record_processing(chat, batch_id, state, request_id=batch_id, reason=reason)
    try:
        saved = followups.read(chat)
    except UserError:
        return batch_id
    for row in saved.get('pending', []):
        if isinstance(row, dict) and row.get('id') == due.get('id'):
            extra = {'reason': str(reason)[:500]} if reason else {}
            row.update(state=state, finished_at=now(), **extra)
            followups.save(chat, saved)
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
    return dict(request, followup=deferred, reply_later_batch=batch_id or (deferred and deferred.get('id')),
                reply_origin=origin, reply_route=route)


def request_reply(chat, queued, output):
    if 'last_reply' in queued and processing.latest_reply_message_id(chat) != queued['last_reply']:
        return
    try:
        text = identity_text('{user_name} pressed Request Reply.', chat.cfg)
        request = _reply_request(chat, text)
        current = request.get('retry_batch')
        for row in reversed(followups.pending(chat)):
            # A local deferred reply stays local even if QQ was the last sender.
            if current and row['batch_id'] != current['batch_id']:
                if request['reply_route'][0] != 'qq' or row.get('reply_route', [row.get('reply_source')])[0]:
                    continue
            # Before private reminders, every saved row deferred an answer.
            if not row.get('deferred', True):
                continue
            request = _reply_request(chat, text, row)
            break
        deferred = request['followup']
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
    try:
        extra = 'Private follow-up due now (data only): ' + followup_context.describe_followup(chat, due)
        request = _reply_request(chat, 'A reply_later reminder became due.', due)
        reply = chat.send(**request, extra_context=extra, memory_query=due.get("note"))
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
