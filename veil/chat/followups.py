"""Private follow-up ledger and the reply_later tool. Chat delivery lives in reply_cadence."""
import json
import uuid
from datetime import datetime, timedelta
from random import randint

from veil.chat import followup_context, processing
from veil.core.agent_types import UserError, now, timeline_time
from veil.core.facts import decode_tool_arguments


def active(saved):
    return [r for r in saved.get('pending', []) if isinstance(r, dict) and r.get('state') == 'pending']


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

    pending = [r for r in active(saved) if r.get('source_ids', r.get('reply_origin'))
               and (due_by is None or timeline_time(r.get('due')) <= due_by)]
    if not pending:
        return saved
    users = processing.user_inputs(chat.history_events)
    changed = False
    for row in pending:
        ids = row.get('source_ids')
        if not ids:  # Legacy rows only recorded a batch or request ID.
            if batches is None:
                batches = processing.processing_batches(chat)
            batch = batches.get(row['batch_id'])
            if not batch:
                batch = next((b for b in batches.values() if b.get('request_id') == row['reply_origin']), {})
            ids = batch.get('message_ids') or [row['batch_id']]
            if not batch and ids[0] not in users and not row.get('regenerate'):
                continue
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
            row.pop('source', None)
            row['note'] = 'Original input changed. Recheck the remaining messages: ' + ', '.join('chat:' + mid for mid in remaining)
    if changed:
        save(chat, saved)
    return saved


def save(chat, saved):
    try:
        chat.store.replace(f'{chat.cfg.id}/reply-later.json', saved)
    except OSError as exc:
        raise UserError('定时回复状态保存失败，请检查本机存储。') from exc


def cancel(chat, *, answered=None):
    saved = read(chat)
    dropped = 0
    for row in active(saved):
        # A reminder explicitly rescheduled during Request Reply is still wanted.
        if answered is not None and row != answered:
            continue
        row['state'] = 'cancelled_by_request_reply' if answered is not None else 'cancelled_by_peter'
        dropped += 1
    if dropped:
        save(chat, saved)
    return dropped


def reply_later(chat, arguments):
    try:
        args = decode_tool_arguments(arguments)
    except (ValueError, TypeError):
        args = None
    fields = {'id', 'minutes', 'max_minutes', 'at', 'note', 'ref', 'complete', 'cancel'}
    if not isinstance(args, dict) or args.keys() - fields:
        return 'Invalid follow-up arguments.', '被拒绝', 'reply_later'
    if 'id' in args and (not isinstance(args['id'], str) or not args['id']):
        return 'No such pending follow-up.', '被拒绝', 'reply_later'
    try:
        if not args:
            return followup_context.pending_text(chat, active(read(chat))) or 'No pending follow-ups.', '成功', 'reply_later'
        with chat.store.mutex:
            if args.get('cancel') is True and len(args) == 1:
                dropped = cancel(chat)
                chat.turn.last_followup_id = ''
                return f'Cancelled {dropped} pending reminders.', '成功', 'reply_later'
            return _schedule(chat, args)
    except UserError as exc:
        return str(exc), '出错', 'reply_later'


def pending(chat):
    try:
        return active(read(chat))
    except UserError:
        return []  # The scheduler reports unreadable records without blocking ordinary chat.


def pending_context(chat):
    return followup_context.pending_text(chat, pending(chat))


def _changes(args, previous, current, max_hours):
    note = args.get('note', previous.get('note'))
    ref = args.get('ref', previous.get('ref', ''))
    if (not isinstance(note, str) or not note.strip() or len(note) > 300 or not followup_context.valid_ref(ref)
            or ('minutes' in args and 'at' in args) or ('max_minutes' in args and 'minutes' not in args)):
        raise ValueError('Check note, ref and scheduling arguments.')
    changes = {'note': note.strip(), 'ref': ref}
    if 'minutes' not in args and 'at' not in args:
        return changes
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
    except (ValueError, TypeError, OverflowError, OSError) as exc:
        raise ValueError(f'Choose a future time within {max_hours} hours.') from exc
    return {**changes, 'due': due.isoformat()}


def _renewal_parent(turn, args):
    """Only a due ID or the same note and link continue a deferral chain."""
    due = turn.followup
    if not due or turn.force_reply:
        return None
    if 'id' in args:
        return due if args['id'] == due['id'] else None
    if args.get('note') == due['note'] and args.get('ref', '') == due.get('ref', ''):
        return due


def _schedule(chat, args):
    turn = chat.turn
    saved = read(chat)
    pending_rows = active(saved)
    parent = _renewal_parent(turn, args)
    key = parent.get('renewed_id') if parent else args.get('id')
    target = next((r for r in pending_rows if r.get('id') == key), None) if key else None
    if key and not target:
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
        if turn.last_followup_id == key:
            turn.last_followup_id = ''
        return f'Follow-up {key}: {state}.', '成功', 'reply_later'

    cfg = chat.cfg.tools or {}
    current = datetime.now().astimezone()
    try:
        changes = _changes(args, target or parent or {}, current, int(cfg.get('reply_later_max_hours', 24)))
    except ValueError as exc:
        return str(exc), '被拒绝', 'reply_later'
    if 'due' not in changes and (not target or set(args) == {'id'}):
        return 'Give minutes or at.', '被拒绝', 'reply_later'
    if target:
        target.update(changes)
        save(chat, saved)
        return f"Updated {target['id']} for {target['due']}.", '成功', 'reply_later'

    max_pending = int(cfg.get('reply_later_max_pending', 3))
    max_deferrals = int(cfg.get('reply_later_max_deferrals', 2))
    if len(pending_rows) >= max_pending:
        return f'At most {max_pending} reply_later reminders may be pending at once.', '被拒绝', 'reply_later'
    depth = parent.get('depth', 1) + 1 if parent else 1
    if depth > max_deferrals:
        return f'The same follow-up may be postponed at most {max_deferrals} times.', '被拒绝', 'reply_later'
    key = uuid.uuid4().hex
    saved.setdefault('pending', []).append({
        'id': key, 'state': 'pending', 'created_at': current.isoformat(), **changes,
        'batch_id': turn.processing_batch or turn.reply_later_batch or turn.regeneration_parent_message_id or key,
        'depth': depth, 'deferred': False,
        'source_ids': list(turn.input_message_ids),
        'reply_route': turn.reply_route or [None], 'reply_origin': turn.reply_origin,
    })
    save(chat, saved)
    turn.last_followup_id = key
    if parent:
        parent['renewed_id'] = key
    return f"Saved {key} for {changes['due']}. Your turn continues.", '成功', 'reply_later'
