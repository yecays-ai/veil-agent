"""Shared desktop and phone calendar projection and edits."""
from veil.core.agent_types import UserError, semantic_role
from veil.life import life_records
from veil.life.calendar_db import record
from veil.life.life_records import effective, fold_completed, occurrence_day


def _desktop_record(row, today, checks, missed):
    row = effective(row, today, checks)
    if row.get('repeat') in ('daily', 'weekly'):
        row['occurrence_day'] = occurrence_day(row, today)
        row['interval_days'] = 7 if row['repeat'] == 'weekly' else 1
    elif row['kind'] == 'event':
        key = row['id'], row['reminder_revision']
        if key in missed:
            row['reminder_missed'] = missed[key]
    return row


def desktop_records(chat):
    """Project shared records and long tasks for the desktop life view."""
    records = chat.life_records
    with records.transaction(read=True):
        stored = records.read()
        missed, checks, moods = records.missed_reminders(), records.daily_checks(), records.moods()
        periods = records.periods()
        today = life_records.now()[:10]
        rows = [_desktop_record(row, today, checks, missed) for row in stored]
    tasks = chat.long_tasks.read_all()
    rows.extend(_desktop_active_task(task, read_only=True) for task in tasks.values())
    for old in chat.long_tasks.history():
        if old['task_id'] in tasks:
            continue
        status = old.get('status', 'completed')
        row = _desktop_active_task(old, read_only=True)
        row['archived'] = True
        if status == 'completed':
            row['completed_at'] = row['updated_at']
        rows.append(row)
    rows, folded = fold_completed(rows)
    return {'records': rows, 'folded': folded,
            'moods': moods, 'daily_checks': checks, 'periods': periods}


def _desktop_active_task(task, *, read_only):
    progress = task.get('progress', [])
    if task.get('status') == 'completed' and (evidence := task.get('completion_evidence')):
        progress = [*progress, {'time': task.get('updated_at', ''), 'text': evidence}]
    return {'id': 'long-task:' + task['task_id'], 'kind': 'plan',
            'title': task.get('title', ''), 'content': task.get('goal', ''), 'owner': 'character',
            'date': task.get('created_at', '')[:10], 'state': task.get('status', 'completed'), 'created_by': 'character',
            'created_at': task.get('created_at', ''), 'updated_by': semantic_role(task.get('updated_by', 'character')),
            'updated_at': task.get('updated_at', ''), 'source': 'long_task_update',
            'revision': task.get('edit_revision', 0), 'progress': progress, 'read_only': read_only}


def edit_desktop_record(chat, body):
    if 'undo_auto' in body:
        try:
            if len(body) != 1:
                raise ValueError('invalid undo request')
            return 200, {'ok': True, 'record': chat.life_records.undo_auto(body['undo_auto'])}
        except (OSError, ValueError) as exc:
            return 409, {'error': str(exc)}

    if 'find' in body:
        key = body['find']
        if len(body) != 1 or not isinstance(key, str) or not key:
            return 400, {'error': 'invalid lookup'}
        try:
            if key.startswith('long-task:'):
                task = chat.long_tasks.desktop_detail(key.removeprefix('long-task:'))
                return 200, {'found': bool(task), 'record': _desktop_active_task(task, read_only=True) if task else None}
            with chat.life_records.transaction(read=True) as db:
                row = record(db, key)
                if row:
                    checks = chat.life_records.daily_checks(record_id=key) if row.get('repeat') in ('daily', 'weekly') else None
                    missed = chat.life_records.missed_reminders() if row['kind'] == 'event' else {}
                    row = _desktop_record(row, life_records.now()[:10], checks, missed)
        except (OSError, ValueError):
            return 500, {'error': '生活记录无法安全读取。'}
        return 200, {'found': row is not None, 'record': row}

    source_id = body.get('id')
    storage_error = '生活记录未能安全保存。'
    try:
        if 'period' in body:
            storage_error = '经期记录没能保存'
            if len(body) != 1:
                raise ValueError('一次只修改一条经期记录')
            return 200, {'periods': chat.life_records.edit_period(body['period'])}
        if 'mood' in body:
            storage_error = '心情没能安全保存。'
            mood = body['mood']
            if len(body) != 1 or not isinstance(mood, dict) or mood.keys() - {'date', 'emoji'}:
                raise ValueError('invalid mood')
            emoji = mood.get('emoji') or ''
            if not isinstance(emoji, str):
                raise ValueError('invalid mood')
            slot = chat.life_records.set_mood(mood.get('date'), 'user', emoji.strip())
            return 200, {'ok': True, 'date': mood.get('date'), 'moods': slot}
        if isinstance(source_id, str) and source_id.startswith('long-task:'):
            task = chat.long_tasks.edit_from_desktop(source_id.removeprefix('long-task:'), body)
            return 200, {'ok': True, 'record': _desktop_active_task(task, read_only=task['status'] == 'completed')}
        changes = dict(body)
        revision = changes.pop('expected_revision', None)
        if changes.get('delete') is True:
            if changes.keys() != {'id', 'delete'} or not isinstance(source_id, str):
                raise ValueError('invalid delete')
            storage_error = '生活记录未能安全删除。'
            chat.life_records.delete(source_id, expected_revision=revision)
            return 200, {'ok': True, 'deleted': source_id}
        row = chat.life_records.write(changes, 'user', expected_revision=revision)
        return 200, {'ok': True, 'record': effective(row) if row.get('kind') == 'sticky' else row}
    except (OSError, UnicodeError):
        return 500, {'error': storage_error}
    except (ValueError, UserError) as exc:
        return 400, {'error': str(exc)}
