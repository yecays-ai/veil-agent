"""Private follow-up ledger and the reply_later tool. Chat delivery lives in reply_cadence."""
import json
import uuid
from datetime import datetime, timedelta
from random import randint

from veil.chat import followup_context, processing
from veil.core.agent_types import UserError, identity_text, now, timeline_time


def reminders(saved, state='pending'):
    return [r for r in saved.get('pending', []) if isinstance(r, dict) and r.get('state') == state]


def read(chat, batches=None, *, due_by=None):
    """Reconcile pending reminders with the messages they were created from."""
    path = chat.store.root / chat.cfg.id / 'reply-later.json'
    try:
        saved = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(saved, dict) or any(not isinstance(saved.get(k, []), list) for k in ('pending', 'wake_log')):
            raise ValueError('invalid reply-later ledger')
    except FileNotFoundError:
        return {'pending': [], 'wake_log': []}
    except (OSError, ValueError) as exc:
        raise UserError('定时回复记录读不到，原记录未改动。') from exc

    changed = False
    users = None
    for row in reminders(saved):
        if 'source_ids' not in row or 'reply_route' not in row:
            if batches is None:
                batches = processing.processing_batches(chat)
            _upgrade(row, batches, chat)
            changed = True
        ids = row['source_ids']
        if not ids or (due_by is not None and timeline_time(row.get('due')) > due_by):
            continue
        if users is None:
            users = processing.user_inputs(chat.history_events)
        if not row.get('regenerate') and any(mid not in users for mid in ids):
            # Messages outside the recent window are still valid sources.
            records = processing.message_records(chat, ids)
            users.update(processing.user_inputs(r for i, r in records if i >= chat.session_start))
        remaining = [mid for mid in ids if mid in users]
        if target := row.get('regenerate'):
            replies = processing.latest_reply_group(chat.history_events, ids)
            if ids[0] not in users or not any(r['message_id'] == target for r in replies):
                remaining = []
        if not remaining:
            row.update(state='cancelled', note='')
            changed = True
            continue
        checked = timeline_time(row.get('checked_at', row.get('created_at')))
        if len(remaining) != len(ids) or any(timeline_time(users[mid].get('edited_at')) > checked for mid in remaining):
            row.update(source_ids=remaining, checked_at=now())
            changed = True
            row.pop('ref', None)
            row['note'] = 'Original input changed. Recheck the remaining messages: ' + ', '.join('chat:' + mid for mid in remaining)
    if changed:
        save(chat, saved)
    return saved


def _upgrade(row, batches, chat):
    """Convert unfinished reminders once. Completed history stays untouched."""
    key = row['batch_id']
    batch = batches.get(key)
    if not batch and row.get('reply_origin'):
        batch = next((b for b in batches.values() if b.get('request_id') == row['reply_origin']), None)
        if batch:
            row['batch_id'] = batch['batch_id']
    ids = (batch or {}).get('message_ids')
    if not ids and (row.get('regenerate') or key in processing.user_inputs(chat.history_events)):
        ids = [key]
    row.setdefault('source_ids', ids or [])
    row.setdefault('reply_route', [row.pop('reply_source', None)])
    row.setdefault('deferred', True)


def save(chat, saved):
    try:
        chat.store.replace(f'{chat.cfg.id}/reply-later.json', saved)
    except OSError as exc:
        raise UserError('定时回复状态保存失败，请检查本机存储。') from exc


def cancel(chat, *, answered=None):
    saved = read(chat)
    rows = reminders(saved)
    if answered:
        rows = [r for r in rows if r['id'] == answered['id'] and r['due'] == answered['due']]
    for row in rows:
        row['state'] = 'cancelled_by_request_reply' if answered else 'cancelled_by_peter'
    if rows:
        save(chat, saved)
    return len(rows)


def invoke(chat, name, args):
    try:
        with chat.store.mutex:
            if name == 'stay_silent':
                return _stay_silent(chat, args)
            if args.get('cancel') is True and len(args) == 1:
                dropped = cancel(chat)
                chat.turn.new_followups.clear()
                chat.turn.renewed_followup_id = None
                return f'Cancelled {dropped} pending reminders.', '成功', name
            if args.keys() - {'offset', 'limit', 'version'}:
                return _schedule(chat, args)
            rows = reminders(read(chat))
        return followup_context.schedule_page(chat, args, name, sorted(rows, key=lambda r: timeline_time(r['due'])))
    except UserError as exc:
        return str(exc), '出错', name


def _stay_silent(chat, args):
    turn = chat.turn
    if turn.autonomy and not turn.steered_message_ids:
        return 'stay_silent needs an incoming chat message.', '被拒绝', 'stay_silent'
    if turn.force_reply:
        msg = identity_text('{user_name} pressed Request Reply, so this turn needs actual message text.', chat.cfg)
        return msg, '被拒绝', 'stay_silent'
    key = args.get('id', next(reversed(turn.new_followups), None))
    if args and (set(args) != {'id'} or not isinstance(key, str) or key not in turn.new_followups):
        return 'Choose a reminder saved in this exchange.', '被拒绝', 'stay_silent'
    if key:
        saved = read(chat)
        row = next((r for r in reminders(saved) if r['id'] == key), None)
        if not row:
            return 'No such pending follow-up.', '被拒绝', 'stay_silent'
        row['deferred'] = True
        if turn.regeneration_replaced_ids and not turn.delivered:
            row['regenerate'] = min(turn.regeneration_replaced_ids)
        save(chat, saved)
    turn.ending = 'silent'
    return 'No reply sent. Continue your activity.' if turn.autonomy else 'Staying silent. Your turn ends here.', '成功', 'stay_silent'


def _same_local_day(stamp, current):
    try:
        return datetime.fromisoformat(stamp).astimezone().date() == current.date()
    except ValueError:
        return False


def wake_usage(chat, saved, current):
    wakes = [s for s in saved.get('wake_log', []) if isinstance(s, str) and _same_local_day(s, current)]
    daily = int((chat.cfg.tools or {}).get('reply_later_daily_wakes', 20))
    return wakes, max(0, daily - len(wakes))


def _pending_ledger(chat):
    try:
        return read(chat)
    except UserError:
        return {}  # Scheduling errors should not prevent ordinary chat.


def pending(chat):
    return reminders(_pending_ledger(chat))


def pending_context(chat):
    saved = _pending_ledger(chat)
    if rows := reminders(saved):
        first = min(rows, key=lambda r: timeline_time(r.get('due')))
        _, left = wake_usage(chat, saved, datetime.now().astimezone())
        return f'Pending reply_later ({len(rows)} private, nearest; {left} wakes left today):\n' + followup_context.describe_followup(chat, first)


def _changes(args, previous, current, sources):
    note = args.get('note', previous.get('note', ''))
    ref = args.get('ref', previous.get('ref', ''))
    if (not isinstance(note, str) or not (note.strip() or sources or ref)
            or not followup_context.valid_ref(ref)
            or ('minutes' in args and 'at' in args) or ('max_minutes' in args and 'minutes' not in args)):
        raise ValueError('Check note, ref and scheduling arguments.')
    changes = {'note': note.strip(), 'ref': ref}
    if 'minutes' not in args and 'at' not in args:
        return changes
    try:
        if 'minutes' in args:
            lower, upper = args['minutes'], args.get('max_minutes', args['minutes'])
            if type(lower) is not int or type(upper) is not int or not 1 <= lower <= upper:
                raise ValueError
            due = current + timedelta(minutes=randint(lower, upper))
        else:
            due = followup_context.local_time(args['at'])
        if due <= current:
            raise ValueError
    except (ValueError, TypeError, OverflowError, OSError) as exc:
        raise ValueError('Choose a valid future time.') from exc
    return {**changes, 'due': due.isoformat()}


def _renewal_parent(turn, args):
    """Only a due ID or the same note and link continue a deferral chain."""
    due = turn.followup
    if not due or turn.force_reply:
        return None
    if 'id' in args:
        return due if args['id'] == due['id'] else None
    note = args.get('note')
    if isinstance(note, str) and note.strip() == due['note'] and args.get('ref', '') == due.get('ref', ''):
        return due


def _schedule(chat, args):
    if args.keys() - {'id', 'minutes', 'max_minutes', 'at', 'note', 'ref', 'complete', 'cancel'}:
        return 'Invalid follow-up arguments.', '被拒绝', 'reply_later'
    turn = chat.turn
    saved = read(chat)
    pending_rows = reminders(saved)
    parent = _renewal_parent(turn, args)
    key = args.get('id')
    if parent:
        key = turn.renewed_followup_id
    target = next((r for r in pending_rows if r.get('id') == key), None) if key else None
    if not target and 'id' in args and not parent:
        return 'No such pending follow-up.', '被拒绝', 'reply_later'

    if 'cancel' in args or 'complete' in args:
        action = 'cancel' if 'cancel' in args else 'complete'
        if 'id' not in args or len(args) != 2 or args[action] is not True:
            return 'Use id and either cancel:true or complete:true.', '被拒绝', 'reply_later'
        if not target:
            return 'Already due; no further wake is scheduled for this ID.', '成功', 'reply_later'
        state = 'completed' if action == 'complete' else 'cancelled_by_peter'
        target.update(state=state, finished_at=now())
        save(chat, saved)
        turn.new_followups.pop(key, None)
        if key == turn.renewed_followup_id:
            turn.renewed_followup_id = None
        return f'Follow-up {key}: {state}.', '成功', 'reply_later'

    current = datetime.now().astimezone()
    try:
        prior = target or parent or {}
        sources = prior.get('source_ids', list(turn.input_message_ids))
        changes = _changes(args, prior, current, sources)
    except ValueError as exc:
        return str(exc), '被拒绝', 'reply_later'
    if 'due' not in changes and (not target or set(args) == {'id'}):
        return 'Give minutes or at.', '被拒绝', 'reply_later'
    if target:
        target.update(changes)
        save(chat, saved)
        return f"Updated {target['id']} for {target['due']}.", '成功', 'reply_later'

    key = uuid.uuid4().hex
    saved.setdefault('pending', []).append({
        'id': key, 'state': 'pending', 'created_at': current.isoformat(), **changes,
        'batch_id': turn.processing_batch or turn.reply_later_batch or turn.regeneration_parent_message_id or key,
        'deferred': False,
        'source_ids': sources,
        'reply_route': turn.reply_route or [None], 'reply_origin': turn.reply_origin,
    })
    save(chat, saved)
    turn.new_followups[key] = None
    if parent:
        turn.renewed_followup_id = key
    return f"Saved {key} for {changes['due']}. Your turn continues.", '成功', 'reply_later'
