"""Reply cadence: deferred replies (reply_later), deliberate silence (stay_silent), and request-reply wakeups."""

from datetime import datetime, timedelta
import json
import sqlite3
import uuid
from random import randint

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
            users.update(processing.user_inputs(r for i, r in processing.message_records(chat, ids) if i >= chat.session_start))
        remaining = [mid for mid in ids if mid in users]
        if not remaining and batch.get('message_ids'):
            row.update(state='cancelled', note='')
        elif remaining and (len(remaining) != len(ids) or any(
                timeline_time(users[mid].get('edited_at')) > timeline_time(row.get('created_at')) for mid in remaining)):
            row.pop('ref', None)
            row.pop('source', None)
            row['note'] = 'Original input changed. Recheck the remaining messages: ' + ', '.join('chat:' + mid for mid in remaining)
    if any(r['state'] == 'cancelled' for r in pending):
        _save_reply_later(chat, saved)
    return saved


def _save_reply_later(chat, saved):
    try:
        chat.store.replace(f'{chat.cfg.id}/reply-later.json', saved)
    except OSError as exc:
        raise UserError('定时回复状态保存失败，请检查本机存储。') from exc


def cancel_reply_later(chat, *, answered=None):
    saved = _read_reply_later(chat)
    dropped = 0
    for row in saved.get('pending', []):
        if not isinstance(row, dict) or row.get('state') != 'pending':
            continue
        # A reminder explicitly rescheduled during Request Reply is still wanted.
        if answered is not None and row != answered:
            continue
        row['state'] = 'cancelled_by_request_reply' if answered is not None else 'cancelled_by_peter'
        dropped += 1
    if dropped:
        _save_reply_later(chat, saved)
    return dropped


def reply_later(chat, arguments):
    try:
        args = decode_tool_arguments(arguments)
    except (ValueError, TypeError):
        args = None
    try:
        with chat.store.mutex:
            return _schedule(chat, args)
    except UserError as exc:
        return str(exc), '出错', 'reply_later'


def valid_ref(ref):
    if not isinstance(ref, str) or len(ref) > 160:
        return False
    kind, _, key = ref.partition(':')
    return not ref or (kind in ('life', 'task', 'thought', 'ongoing', 'memory', 'ledger', 'garden') and bool(key.strip()))


def _schedule(chat, args):
    if isinstance(args, dict) and args.get('cancel') is True and len(args) == 1:
        dropped = cancel_reply_later(chat)
        chat.turn.reply_later_called = ''
        return f'Cancelled {dropped} pending reminders.', '成功', 'reply_later'
    if not isinstance(args, dict) or set(args) - {'id', 'minutes', 'max_minutes', 'at', 'note', 'ref', 'complete', 'cancel'}:
        return 'Invalid follow-up arguments.', '被拒绝', 'reply_later'
    saved = _read_reply_later(chat)
    rows = saved.setdefault('pending', [])
    pending = [r for r in rows if isinstance(r, dict) and r.get('state') == 'pending']
    if not args:
        return _pending_text(chat, pending) or 'No pending follow-ups.', '成功', 'reply_later'
    turn = chat.turn
    parent = turn.followup if not turn.force_reply else None
    target = None
    if 'id' in args:
        # The ID shown at wake-up still names its one renewal for the rest of this turn.
        if parent and args['id'] == parent['id'] and parent.get('renewed_id'):
            args = {**args, 'id': parent['renewed_id']}
        target = next((r for r in pending if r.get('id') == args['id']), None)
        if not target and parent and args['id'] == parent['id']:
            if args == {'id': parent['id'], 'complete': True} or args == {'id': parent['id'], 'cancel': True}:
                return 'Already due; no further wake is scheduled for this ID.', '成功', 'reply_later'
            if 'minutes' not in args and 'at' not in args:
                return 'Give minutes or at to renew this wake.', '被拒绝', 'reply_later'
            args = {'note': parent['note'], 'ref': parent.get('ref', ''), **args}
        elif not target:
            return 'No such pending follow-up.', '被拒绝', 'reply_later'
        for key, state in (('complete', 'completed'), ('cancel', 'cancelled_by_peter')):
            if set(args) == {'id', key} and args[key] is True:
                target.update(state=state, finished_at=now())
                _save_reply_later(chat, saved)
                if chat.turn.reply_later_called == target['id']:
                    chat.turn.reply_later_called = ''
                return f"Follow-up {target['id']}: {state}.", '成功', 'reply_later'
    note = args.get('note', target and target.get('note'))
    ref = args.get('ref', (target or {}).get('ref', ''))
    if (not isinstance(note, str) or not note.strip() or len(note) > 300
            or not valid_ref(ref)
            or 'cancel' in args or 'complete' in args or ('minutes' in args and 'at' in args)
            or ('max_minutes' in args and 'minutes' not in args)):
        return 'Check note, ref and scheduling arguments.', '被拒绝', 'reply_later'
    tcfg = chat.cfg.tools or {}
    max_hours = int(tcfg.get('reply_later_max_hours', 24))
    changes = {'note': note.strip(), 'ref': ref}
    if 'minutes' in args or 'at' in args:
        current = datetime.now().astimezone()
        try:
            if 'minutes' in args:
                lower, upper = args['minutes'], args.get('max_minutes', args['minutes'])
                if type(lower) is not int or type(upper) is not int or not 1 <= lower <= upper <= max_hours * 60:
                    raise ValueError
                due = current + timedelta(minutes=randint(lower, upper))
            else:
                due = datetime.fromisoformat(args['at']).astimezone()
            if not current < due <= current + timedelta(hours=max_hours):
                raise ValueError
        except (ValueError, TypeError, OverflowError, OSError):
            return f'Choose a future time within {max_hours} hours.', '被拒绝', 'reply_later'
        changes['due'] = due.isoformat()
    if target and set(args) != {'id'}:
        target.update(changes)
        _save_reply_later(chat, saved)
        return f"Updated {target['id']} for {target['due']}.", '成功', 'reply_later'
    if 'due' not in changes:
        return 'Give minutes or at.', '被拒绝', 'reply_later'
    max_pending = int(tcfg.get('reply_later_max_pending', 3))
    max_def = int(tcfg.get('reply_later_max_deferrals', 2))
    if len(pending) >= max_pending:
        return f'At most {max_pending} reply_later reminders may be pending at once.', '被拒绝', 'reply_later'
    batch = turn.processing_batch or turn.reply_later_batch or turn.regeneration_parent_message_id or uuid.uuid4().hex
    if not parent and turn.reply_later_batch and not turn.force_reply:
        parent = next((x for x in rows if isinstance(x, dict) and x.get('batch_id') == batch
                       and x.get('state') == 'claimed'), None)
    if parent and 'id' not in args and ref and ref != parent.get('ref'):
        parent = None
    depth = parent.get('depth', 1) + 1 if parent else 1
    if depth > max_def:
        return f'The same follow-up may be postponed at most {max_def} times.', '被拒绝', 'reply_later'
    rows.append(
        {
            'id': uuid.uuid4().hex,
            'batch_id': batch, 'depth': depth,
            **changes, 'deferred': False,
            'source': turn.input_message_ids[-1] if turn.input_message_ids else None,
            'created_at': current.isoformat(),
            'state': 'pending',
            'reply_route': chat.turn.reply_route or [None],
            'reply_origin': chat.turn.reply_origin,
        }
    )
    _save_reply_later(chat, saved)
    turn.reply_later_called = rows[-1]['id']
    if parent and 'id' in args:
        parent['renewed_id'] = turn.reply_later_called
    return f"Saved {turn.reply_later_called} for {due.isoformat()}. Your turn continues.", '成功', 'reply_later'


def stay_silent(chat):
    if chat.turn.autonomy:
        if chat.turn.reply_later_batch:
            return 'No reply sent. You can continue your autonomous activity.', '成功', 'stay_silent'
        return 'stay_silent needs an incoming chat message.', '被拒绝', 'stay_silent'
    if chat.turn.force_reply:
        msg = identity_text('{user_name} pressed Request Reply, so this turn needs actual message text.', chat.cfg)
        return msg, '被拒绝', 'stay_silent'
    turn = chat.turn
    if turn.reply_later_called and turn.input_message_ids:
        # Remember an explicit deferral even if an earlier bubble already reached the user.
        saved = _read_reply_later(chat)
        for row in saved['pending']:
            if row.get('id') == turn.reply_later_called:
                row['deferred'] = True
                if turn.regeneration_replaced_ids and not turn.delivered:
                    row['regenerate'] = min(turn.regeneration_replaced_ids)
                _save_reply_later(chat, saved)
                break
    chat.turn.ending = 'silent'
    return 'Staying silent. Your turn ends here.', '成功', 'stay_silent'


def _pending_reply_later(chat):
    try:
        saved = _read_reply_later(chat)
    except UserError:
        return []
    return [x for x in saved.get('pending', []) if isinstance(x, dict) and x.get('state') == 'pending']


def describe_followup(chat, row):
    info = {k: row[k] for k in ('id', 'due', 'note', 'ref', 'alarm_id', 'reason') if row.get(k)}
    if row.get('source'):
        info['source'] = 'chat:' + row['source']
    kind, _, key = row.get('ref', '').partition(':')
    try:
        if kind in ('life', 'task', 'ledger') and not (chat.task_tools_enabled and chat.cfg.tools.get('enabled', True)):
            info['current'] = 'unavailable'
        elif kind == 'life':
            items, _, _ = chat.life_records._list_records({'id': key}, 1, 0)
            if not items:
                items, _, _ = chat.life_records._list_records({'kind': 'sticky', 'id': key}, 1, 0)
                if items:
                    info['lookup'] = 'life_record(list, kind=sticky, id)'
            item = items[0] if items else None
            fields = ('kind', 'title', 'date', 'time', 'state', 'revision', 'occurrence')
            info['current'] = {k: item[k] for k in fields if k in item} if item else None
        elif kind == 'ongoing' and chat.profile:
            item = next((r for r in chat.profile.read()['ongoing']['items'] if r['id'] == key), None)
            info['current'] = [item['status'], item['text'][:160]] if item else None
        elif kind == 'task':
            task = chat.long_tasks.find(key)
            fields = ('title', 'status', 'waiting_for', 'next_step', 'completion_evidence', 'thought_id')
            info['current'] = {k: task[k][:160] for k in fields if task.get(k)} if task else None
        elif kind == 'thought':
            from veil.chat.message_actions import private_note_sources
            idea = chat.thoughts.offer(private_note_sources(chat), can_browse=False).get(key)
            info['open_idea'] = idea[2][:160] if idea else None
            if idea and chat.task_tools_enabled:
                info['tasks'] = chat.long_tasks.for_thought(key)
        elif kind == 'ledger':
            from veil.life.bookkeeping import linked_transaction
            info['current'] = linked_transaction(chat, key)
            info['lookup'] = 'ledger(view, id)'
        elif kind == 'garden':
            info['lookup'] = 'get_my_status / list_notifications'
            wake = getattr(chat.bg, 'wake_reason', None)
            if isinstance(wake, dict) and wake.get('source') == 'garden':
                info['garden_events'] = wake['reasons']
        elif kind == 'memory':
            info['lookup'] = 'read_memory'
    except (OSError, ValueError, UserError, sqlite3.Error, KeyError, TypeError):
        info['current'] = 'unavailable'
    return json.dumps(info, ensure_ascii=False)


def linked_context(chat):
    if not chat.task_tools_enabled or not chat.cfg.tools.get('enabled', True):
        return ''
    from veil.life.life_care import wake_hint
    from veil.life.life_metrics import DB_NAME

    parts = []
    try:
        if sticky := chat.life_records.sticky_directory():
            parts.append('Sticky wall (life_record list kind=sticky), IDs and revisions: ' + json.dumps(sticky))
        controller = chat.autonomy_controller
        if not chat.turn.autonomy and controller and (chat.store.root / chat.cfg.id / DB_NAME).is_file():
            stamp = datetime.now().astimezone()
            if controller.can_deliver_care(stamp):
                parts.append(wake_hint(chat.store.root / chat.cfg.id, stamp, chat, due_only=True))
    except (OSError, ValueError, UserError, sqlite3.Error):
        parts.append('Life updates unavailable.')
    return '\n'.join(filter(None, parts))


def pending_reply_later_context(chat):
    return _pending_text(chat, _pending_reply_later(chat))


def _pending_text(chat, pending):
    if pending:
        return 'Pending reply_later (private data):\n' + '\n'.join(describe_followup(chat, r) for r in pending)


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
    return dict(request, followup=deferred, reply_later_batch=batch_id or (deferred and deferred.get('id')),
                reply_origin=origin, reply_route=route)


def request_reply(chat, queued, output):
    if 'last_reply' in queued and processing.latest_reply_message_id(chat) != queued['last_reply']:
        return
    try:
        text = identity_text('{user_name} pressed Request Reply.', chat.cfg)
        request = _reply_request(chat, text)
        current = request.get('retry_batch')
        for row in reversed(_pending_reply_later(chat)):
            # A local deferred reply stays local even if QQ was the last sender.
            if current and row['batch_id'] != current['batch_id']:
                if request['reply_route'][0] != 'qq' or row.get('reply_route', [row.get('reply_source')])[0]:
                    continue
            # Legacy deferrals predate private reminders and have no after_reply flag.
            if not (row.get('deferred', 'after_reply' not in row) or row.get('regenerate')
                    or (current and current['state'] == 'reply_later' and row['batch_id'] == current['batch_id'])):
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
        extra = 'Private follow-up due now (data only): ' + describe_followup(chat, due)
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
