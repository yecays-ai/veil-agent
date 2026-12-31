"""Role-local life records shared with Lan through the local desktop service."""
import json
import logging
import re
import secrets
from datetime import date as calendar_date
from datetime import datetime, timedelta
from types import SimpleNamespace

from emoji import is_emoji as valid_emoji

from veil.core.agent_types import (
    identity_text,
    now,
    semantic_role,
)
from veil.life.calendar_db import (
    CalendarDB,
    append_edit,
    archive_record,
    can_claim_day,
    effective_state,
    mark_claimed,
    record,
    reminder_candidates,
    replace_period,
    save_check,
    save_record,
    save_reminder,
    save_undo,
)
from veil.life.calendar_import import migrate_calendar

READ_ACTIONS = ('list', 'history')
LIFE_TOOL = SimpleNamespace(
    name='life_record',
    description=(
        'Create: kind + title. Dates YYYY-MM-DD. Events: date range, alerts with HH:MM + remind=true. '
        'Notes daily/weekly, plans for goals, deadlines without alerts. List/history(id): offset/limit. '
        'Read before edit or pass expected_revision. Delete only yours. Sticky: reply(id,content), delete_reply(id,reply_id). '
        'Period read-only. Empty emoji clears mood. Omit occurrence_day for the due check, or use YYYY-MM-DD '
        '(yesterday: weekly, daily before 06:00). snoozed_until needs timezone.'
    ),
    inputSchema={
        'type': 'object',
        'additionalProperties': False,
        'properties': {
            'action': {'type': 'string', 'enum': [*READ_ACTIONS, 'create', 'update', 'delete', 'mood', 'reply', 'delete_reply', 'followup']},
            'id': {'type': 'string'},
            'expected_revision': {'type': 'integer'},
            'occurrence_day': {'type': 'string'},
            'offset': {'type': 'integer'},
            'limit': {'type': 'integer'},
            'reply_id': {'type': 'string'},
            'kind': {'type': 'string', 'enum': ['event', 'note', 'plan', 'sticky', 'period', 'deadline']},
            'repeat': {'type': 'string', 'enum': ['none', 'daily', 'weekly']},
            'title': {'type': 'string'},
            'content': {'type': 'string'},
            'time': {'type': 'string'},
            'date': {'type': 'string'},
            'date_from': {'type': 'string'},
            'date_to': {'type': 'string'},
            'emoji': {'type': 'string'},
            'state': {'type': 'string', 'enum': ['active', 'completed', 'paused', 'cancelled']},
            'followup_status': {'type': 'string', 'enum': ['reminded', 'snoozed', 'completed', 'cancelled', 'active']},
            'snoozed_until': {'type': 'string'},
            'remind': {'type': 'boolean'},
            'remind_before': {'type': 'integer', 'enum': [0, 15, 30]},
        },
        'required': ['action'],
    },
)


EVENT_DAYS = 3


def weekly_due(start, day):
    """Does this weekly record occur on this calendar date?"""
    if not start or not day or day < start:
        return False
    return (calendar_date.fromisoformat(day) - calendar_date.fromisoformat(start)).days % 7 == 0


def daily_due(row, day):
    return (row.get('kind') == 'note' and row.get('repeat') == 'daily'
            and (row.get('date') or '') <= day and row.get('created_at', '')[:10] <= day)


def occurrence_day(row, today):
    """The occurrence available on the calendar, including a weekly carryover."""
    if row.get('state') == 'paused':
        return None
    if row.get('repeat') == 'daily':
        return today if daily_due(row, today) else None
    if row.get('repeat') != 'weekly':
        return None
    start = row.get('date')
    if weekly_due(start, today):
        return today
    if today:
        yesterday = (calendar_date.fromisoformat(today) - timedelta(days=1)).isoformat()
        if weekly_due(start, yesterday):
            return yesterday
    return None


def check_on(row, day, checks):
    entry = (checks or {}).get('days', {}).get(day, {}).get(row.get('id'))
    if entry:
        return entry
    stamp = row.get('completed_at')
    if checks is None and stamp and str(stamp)[:10] == day:
        return dict(state='completed', at=stamp, by=row.get('updated_by'))
    return {'state': 'unchecked'}


def occurrence(row, today, checks, at):
    day = occurrence_day(row, today)
    if not day:
        return None
    entry = check_on(row, day, checks)
    entry = {'day': day, **entry}
    if entry.get('followup') != 'snoozed':
        return entry
    try:
        until = datetime.fromisoformat(entry.get('snoozed_until', ''))
        if until.tzinfo is not None and until > at:
            return entry
    except (TypeError, ValueError):
        pass
    return {key: value for key, value in entry.items() if key not in ('followup', 'snoozed_until')}


def _check_revision(row, expected):
    if expected is not None and (type(expected) is not int or not row or row['revision'] != expected):
        raise ValueError('这条记录已更新，请重新打开后再操作。')


def effective(row, today=None, checks=None):
    """Repeating to-dos show as unchecked once their completion day has passed."""
    if isinstance(row, dict) and row.get('kind') == 'sticky':
        return {**row, 'replies': LifeRecords.visible_sticky_replies(row)}
    today = today or now()[:10]
    if not isinstance(row, dict):
        return row
    entry = check_on(row, today, checks)
    state = effective_state(row.get('repeat'), row.get('state'), entry['state'])
    if state == 'completed' and row.get('repeat') in ('daily', 'weekly'):
        return {**row, 'state': state, 'completed_at': entry['at']}
    if state != row.get('state'):
        return {**row, 'state': state, 'completed_at': None}
    return row


RECORD_FIELDS = ('title', 'content', 'date', 'time', 'state', 'kind', 'repeat', 'remind', 'remind_before')
TIME_RE = re.compile(r'([01]\d|2[0-3]):[0-5]\d')
MOOD_PEOPLE = ('user', 'character')


def _check_state(state):
    return 'completed' if state == 'completed' else 'unchecked'


def _ok_date(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        return False
    try:
        calendar_date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _event_summary(row, *, details=False):
    fields = ('id', 'revision', 'kind', 'date', 'time', 'title', 'state', 'created_by', 'remind', 'remind_before')
    summary = {k: row[k] for k in fields if k in row}
    if details:
        summary['content'] = row.get('content', '')
    elif row.get('content'):
        summary['has_content'] = True
    return summary


class LifeRecords(CalendarDB):
    def __init__(self, store, character_id, cfg=None):
        super().__init__(store, character_id, migrate_calendar)
        self.cfg = cfg
        self.on_lan_record_changed = None

    def context(self, today):
        day = calendar_date.fromisoformat(today)
        with self.transaction(read=True):
            rows = self.context_rows(today, (day + timedelta(days=EVENT_DAYS)).isoformat())
            checks = self.daily_checks(since=(day - timedelta(days=1)).isoformat(), through=today)
            try:
                moods = self.moods(today)
            except (OSError, ValueError, AttributeError, TypeError) as exc:
                logging.warning('Life mood unavailable (%s)', type(exc).__name__)
                moods = None
        return dict(life_rows=rows, checks=checks, moods=moods, today=today)

    def edit_period(self, body):
        if not isinstance(body, dict):
            raise ValueError('无效的经期记录')
        body = body.copy()
        expected = body.pop('expected_end', ...)
        previous = body.get('previous')
        deleting = set(body) == {'previous', 'delete'} and body['delete'] is True and _ok_date(previous)
        if not deleting:
            start, end = body.get('start'), body.get('end')
            today = now()[:10]
            if (set(body) != {'previous', 'start', 'end'} or previous is not None and not _ok_date(previous)
                    or not _ok_date(start) or start > today
                    or end is not None and (not _ok_date(end) or not start <= end <= today)):
                raise ValueError('请填写有效的起止日期，不能晚于今天')
        with self.transaction() as db:
            if previous is not None:
                found = db.execute('SELECT end FROM periods WHERE start=?', (previous,)).fetchone()
                if not found or (expected is not ... and found[0] != expected):
                    raise ValueError('经期记录已更新，请重新打开后再操作')
            if not deleting and db.execute("""
                SELECT 1 FROM periods WHERE start IS NOT ? AND (? IS NULL OR start<=?)
                AND (end IS NULL OR end>=?) LIMIT 1
            """, (previous, end, end, start)).fetchone():
                raise ValueError('日期和另一条经期记录重叠')
            replace_period(db, previous, None if deleting else {'start': start, 'end': end})
            return self.periods()

    def write(self, body, actor, *, expected_revision=None, calendar_receipt=False):
        actor = semantic_role(actor)
        with self.transaction() as db:
            key = body.get('id')
            if key is not None and not key:
                raise ValueError('invalid record id')
            creation = body.get('create_id')
            if creation is not None:
                if (actor != 'user' or key is not None or not isinstance(creation, str)
                        or not re.fullmatch(r'[a-f0-9]{32}', creation)):
                    raise ValueError('invalid creation id')
                existing = record(db, creation)
                if existing:
                    return effective(existing)
            prior = record(db, key) if key else None
            if key and not prior:
                raise ValueError('record not found')
            _check_revision(prior, expected_revision)
            original = prior
            current = datetime.fromisoformat(now())
            today = current.date().isoformat()
            repeating = prior and prior.get('repeat') in ('daily', 'weekly')
            checks = (self.daily_checks(record_id=key, since=(current.date() - timedelta(days=1)).isoformat(), through=today)
                      if repeating else {'days': {}})
            if prior:
                prior = effective(prior, today, checks)
            check_only = (repeating and prior['state'] != 'paused' and body.get('state') in ('active', 'completed')
                          and set(body) == {'id', 'state'})
            if repeating and body.get('state') == 'completed' and set(body) == {'id', 'state', 'date'}:
                raise ValueError('Use occurrence_day to check a repeating note. date changes the series.')
            day = today
            if 'occurrence_day' in body or check_only:
                day = self._target_day(prior, body, actor, current)
                body = {'id': key, 'state': body['state']}
            undo_id = None
            if day != today:
                row, previous = self._check_yesterday(db, prior, body['state'], actor, current.isoformat(), day, checks)
            else:
                row = self._build_validated_row(body, prior, actor, current)
                event_change = row['kind'] == 'event' or (prior and prior['kind'] == 'event')
                if calendar_receipt and actor == 'character' and event_change and (
                        not prior or any(prior.get(k) != row[k] for k in RECORD_FIELDS)):
                    undo_id = secrets.token_hex(12)
                if original:
                    append_edit(db, original)
                save_record(db, row)
                previous_check = None
                if row['repeat'] in ('daily', 'weekly'):
                    if not repeating:
                        checks = self.daily_checks(record_id=row['id'], since=today, through=today)
                    checked = checks['days'].get(today, {}).get(row['id'], {})
                    if (checked.get('state', 'unchecked') != _check_state(row['state'])
                            or ('state' in body and checked.get('followup'))):
                        previous_check = (today, checked)
                        self._log_check(row, row['state'], actor, row['updated_at'])
                if undo_id:
                    save_undo(db, undo_id, original, row, row['updated_at'], check=previous_check)
        if day == today:
            self._notify_record_change(prior, row, actor, undo_id)
        elif previous:
            self._notify_record_change(previous, {**row, 'date': day}, actor)
        return row

    def _target_day(self, row, body, actor, current):
        today = current.date().isoformat()
        yesterday = (current.date() - timedelta(days=1)).isoformat()
        if (not row or row.get('state') == 'paused' or row.get('repeat') not in ('daily', 'weekly')
                or body.get('state') not in ('active', 'completed')
                or set(body) - {'id', 'state', 'occurrence_day'}):
            raise ValueError('Use occurrence_day only to check or reopen a repeating note.')
        day = body.get('occurrence_day')
        if row['repeat'] == 'weekly':
            due = occurrence_day(row, today)
            if not due or (day is not None and day != due):
                raise ValueError('This weekly occurrence is no longer editable. Refresh the calendar.')
            return due

        if day is None:
            day = today
        if day != today and not (actor == 'character' and day == yesterday and current.hour < 6):
            raise ValueError('This daily occurrence is no longer editable. Refresh the calendar.')
        if not daily_due(row, day):
            raise ValueError('This daily to-do has not started.')
        return day

    def _check_yesterday(self, db, prior, state, actor, stamp, day, checks):
        entry = check_on(prior, day, checks)
        before = 'completed' if entry.get('state') == 'completed' else 'active'
        changed = before != state or entry.get('followup')
        done_at = (entry['at'] if before == 'completed' else stamp) if state == 'completed' else None
        if changed:
            # A late check belongs only to its day. Preserve today's state, author and timestamp.
            saved = {**prior, 'revision': prior['revision'] + 1}
            save_record(db, saved)
            self._log_check(saved, state, actor, stamp, day=day)
        else:
            saved = prior
        result = {**saved, 'state': state, 'completion_day': day, 'completed_at': done_at,
                  'today_state': prior['state']}
        previous = {**prior, 'state': before, 'date': day} if changed and prior['repeat'] == 'weekly' else None
        return result, previous

    def _build_validated_row(self, body, prior, actor, current):
        today = current.date().isoformat()
        previous = prior or {'date': today, 'state': 'active'}
        fields = {**previous, **body}
        kind = fields.get('kind')
        title = fields.get('title')
        content = fields.get('content', '')
        date = fields.get('date')
        time = fields.get('time', '')
        remind = fields.get('remind', False)
        remind_before = fields.get('remind_before', 0)
        state = fields.get('state')
        repeat = fields.get('repeat', 'none')

        if kind == 'sticky' or previous.get('kind') == 'sticky':
            if actor != 'user' or kind != 'sticky' or (prior and prior.get('kind') != 'sticky'):
                raise ValueError('Use reply to respond to a sticky note.')
            if not isinstance(content, str) or not content.strip():
                raise ValueError('请先写下便签内容')
            title = '便签'

        if kind not in ('event', 'note', 'plan', 'sticky', 'deadline'):
            raise ValueError('Use kind event, note, plan or deadline to create a record.')
        if repeat not in ('none', 'daily', 'weekly') or (repeat != 'none' and kind != 'note'):
            raise ValueError('Only notes can repeat daily or weekly.')
        if not isinstance(title, str) or not title.strip() or len(title) > 240:
            raise ValueError('title must contain 1 to 240 characters.')
        if not isinstance(content, str) or len(content) > 12000:
            raise ValueError('content must be text up to 12000 characters.')
        if not isinstance(time, str) or (time and (kind != 'event' or not TIME_RE.fullmatch(time))):
            raise ValueError('Use HH:MM time only for events.')
        if not _ok_date(date):
            raise ValueError('invalid record date')
        if state not in ('active', 'completed', 'paused', 'cancelled') or (state == 'cancelled' and kind != 'event'):
            raise ValueError('Use active, completed or paused. Only events can be cancelled.')
        if (not isinstance(remind, bool) or type(remind_before) is not int
                or remind_before not in (0, 15, 30) or (remind and (kind != 'event' or not time))):
            raise ValueError('remind must be boolean. Alerts need an event time and remind_before of 0, 15 or 30 minutes.')

        if repeat == 'daily' and state == 'completed' and date > today:
            raise ValueError('This daily to-do has not started.')
        if repeat == 'weekly' and state == 'completed' and not weekly_due(date, today):
            raise ValueError('This weekly to-do is not scheduled for today.')

        stamp = current.isoformat()
        schedule_fields = {'date': date, 'time': time, 'remind': remind, 'remind_before': remind_before}
        schedule_changed = not prior or any(prior.get(k) != v for k, v in schedule_fields.items())
        if schedule_changed and remind and state == 'active':
            starts = datetime.fromisoformat(date + 'T' + time).replace(tzinfo=current.tzinfo)
            if starts - timedelta(minutes=remind_before) < current:
                if starts > current:
                    raise ValueError('提前提醒的时间已过，请改为准时提醒或调整提前量。')
                raise ValueError('提醒时间已过，请调整时间或关闭提醒。')
        completed_at = None
        if state == 'completed':
            completed_at = previous.get('completed_at') if previous.get('state') == 'completed' else stamp

        row = {
            'id': body.get('id') or body.get('create_id') or secrets.token_hex(12),
            'revision': prior['revision'] + 1 if prior else 1,
            'kind': kind,
            'title': title.strip(),
            'content': content,
            'owner': previous.get('owner', actor),
            **schedule_fields,
            'state': state,
            'mood': previous.get('mood', ''),
            'repeat': repeat,
            'reminder_revision': stamp if schedule_changed else prior['reminder_revision'],
            'created_at': previous.get('created_at', stamp),
            'created_by': previous.get('created_by', actor),
            'updated_at': stamp,
            'updated_by': actor,
            'completed_at': completed_at,
        }
        if kind == 'sticky':
            row['replies'] = prior['replies'] if prior else []
        return row

    def _notify_record_change(self, prior, row, actor, undo_id=None):
        changed = (prior and prior.get('created_by') == 'user'
                   and any(prior.get(k) != row.get(k) for k in RECORD_FIELDS))
        if actor == 'character' and (undo_id or changed) and callable(self.on_lan_record_changed):
            try:
                if undo_id:
                    self.on_lan_record_changed(prior, row, undo_id)
                else:
                    self.on_lan_record_changed(prior, row)
            except Exception as exc:  # the edit is already saved
                logging.getLogger(__name__).warning('Life record saved but its notice failed (%s)', type(exc).__name__)

    def delete(self, key, actor='user', *, expected_revision=None):
        actor = semantic_role(actor)
        with self.transaction() as db:
            row = record(db, key)
            if not row:
                raise ValueError('record not found')
            _check_revision(row, expected_revision)
            if actor == 'character' and row.get('created_by') != 'character':
                raise ValueError(identity_text(
                    '{user_name} wrote this record, so you cannot delete it. You may edit it, or ask her to delete it.',
                    self.cfg,
                ))
            deletable = ('event', 'note', 'sticky', 'plan', 'deadline') if actor == 'character' else ('event', 'note', 'sticky')
            if row.get('kind') not in deletable:
                raise ValueError('record cannot be deleted')
            archive_record(db, row, actor, now())

    def claim_due_reminder(self, at=None):
        """Claim one due event once, including reminders missed while VEIL was closed."""
        current = at or datetime.fromisoformat(now())
        with self.transaction() as db:
            through = (current.date() + timedelta(days=1)).isoformat()
            for row, status in reminder_candidates(db, through):
                revision = row.get('updated_at')
                schedule_revision = row['reminder_revision']
                try:
                    starts = datetime.fromisoformat(f"{row['date']}T{row['time']}").replace(tzinfo=current.tzinfo)
                    due = starts - timedelta(minutes=row.get('remind_before', 0))
                    changed = datetime.fromisoformat(schedule_revision)
                except (ValueError, TypeError, OverflowError):
                    continue
                if due > current or changed > due:
                    continue
                late = (current - due).total_seconds()
                event = {
                    **{k: row.get(k) for k in ('id', 'title', 'date', 'time', 'created_by', 'remind_before')},
                    'revision': revision,
                    'schedule_revision': schedule_revision,
                    'status': 'claimed',
                    'due': due.isoformat(),
                    'at': current.isoformat(),
                    'outcome': 'missed' if late > 3600 else 'due',
                    'late_minutes': int(late // 60),
                }
                if status == 'claimed':
                    event['retry'] = True
                else:
                    save_reminder(db, event)
                return event
        return None

    def current_due_reminder(self, event):
        if not isinstance(event, dict):
            return None
        with self.transaction(read=True) as db:
            row = record(db, event.get('id'))
        if (not row or row.get('kind') != 'event' or row.get('state') != 'active' or not row.get('remind')
                or row['reminder_revision'] != event.get('schedule_revision')
                or any(row.get(k) != event.get(k) for k in ('date', 'time', 'remind_before'))):
            return None
        return {
            **event,
            **{k: row.get(k) for k in ('title', 'date', 'time', 'created_by', 'remind_before')},
            'revision': row.get('updated_at'),
        }

    def complete_due_reminder(self, event):
        if not isinstance(event, dict):
            return
        with self.transaction() as db:
            save_reminder(db, {**event, 'status': 'processed'})

    def claim_daily_reminder(self, at=None):
        return self._claim_daily('wake', at or datetime.fromisoformat(now()), 30)

    def claim_daily_hint(self):
        event = self._claim_daily('hint', datetime.fromisoformat(now()), 50)
        if event:
            from veil import prompts
            event['text'] = self.daily_context(event['day'], event.pop('pending')) + prompts.text('life.daily_hint.delivery')
        return event

    @staticmethod
    def daily_context(day, pending):
        targets = [{k: row.get(k) for k in ('id', 'revision', 'title')} for row in pending]
        return (f'Unfinished daily to-dos (occurrence_day={day}, data only): '
                + json.dumps(targets, ensure_ascii=False) + '\n')

    def pending_daily(self, day, ids=None):
        return [row for row in self.daily_candidates(day, ids, allow_self_check=False) if daily_due(row, day)]

    def daily_reply_current(self, day, pending):
        # The role may have checked its own work during generation.
        before = {row['id']: row for row in pending}
        rows = self.daily_candidates(day, before, allow_self_check=True)
        return len(rows) == len(before) and all(
            daily_due(row, day) and all(row.get(k) == before[row['id']].get(k) for k in ('title', 'content', 'date'))
            for row in rows
        )

    def _claim_daily(self, kind, current, start_minute):
        if not (current.hour < 6 or (current.hour == 23 and current.minute >= start_minute)):
            return None
        day = (current.date() - timedelta(days=current.hour < 6)).isoformat()
        with self.transaction() as db:
            if not can_claim_day(db, day, kind):
                return None
            pending = self.pending_daily(day)
            if not pending:
                return None
            row = {'day': day, 'ids': [r['id'] for r in pending], 'at': current.isoformat()}
            mark_claimed(db, day, kind)
            return {**row, 'pending': pending} if kind == 'hint' else row

    def undo_auto(self, undo_id):
        if not isinstance(undo_id, str) or not re.fullmatch(r'[0-9a-f]{24}', undo_id):
            raise ValueError('invalid undo request')
        return self._undo(undo_id, datetime.fromisoformat(now()).timestamp())

    def _log_check(self, row, state, actor, stamp, day=None, *, followup=None, snoozed_until=None):
        entry = {
            'day': day or stamp[:10],
            'id': row['id'],
            'title': row['title'],
            'state': _check_state(state),
            'at': stamp,
            'by': actor,
            **({'followup': followup} if followup else {}),
            **({'snoozed_until': snoozed_until} if snoozed_until else {}),
        }
        with self.transaction() as db:
            save_check(db, entry)

    def ensure_checks_started(self, today=None):
        self._start_tracking(today or now()[:10])

    def set_mood(self, day, person, emoji):
        person = semantic_role(person)
        if person not in MOOD_PEOPLE or not _ok_date(day):
            raise ValueError('invalid mood')
        if day > now()[:10]:
            raise ValueError('a mood cannot be set for a future day')
        if emoji and not valid_emoji(emoji):
            raise ValueError('mood must be one emoji')
        return self._write_mood(day, person, emoji, now())

    @staticmethod
    def visible_sticky_replies(row):
        return [reply for reply in row['replies'] if not reply.get('removed_at')]

    def delete_sticky_reply(self, key, reply_id, expected=None):
        if not isinstance(reply_id, str) or not reply_id:
            raise ValueError('Provide the reply ID from list sticky.')
        # Only the role tool writes sticky replies; the owner writes the sticky itself.
        with self.transaction() as db:
            row = record(db, key)
            if row and row.get('kind') == 'sticky':
                _check_revision(row, expected)
                for reply in row['replies']:
                    if reply['id'] == reply_id and not reply.get('removed_at'):
                        reply['removed_at'] = now()
                        row['revision'] += 1
                        save_record(db, row)
                        return row['revision']
        raise ValueError('Sticky note reply not found.')

    def linked_record(self, key):
        for kind in (None, 'sticky'):
            items, _, _ = self._list_records({'kind': kind, 'id': key}, 1, 0)
            if items:
                fields = ('kind', 'title', 'date', 'time', 'state', 'revision', 'occurrence')
                return {k: items[0][k] for k in fields if k in items[0]}

    def sticky_directory(self):
        if not self.path.is_file():
            return []
        with self.transaction(read=True) as db:
            return db.execute("SELECT id, body->>'revision' FROM records WHERE kind='sticky' "
                              "ORDER BY body->>'updated_at' DESC, rowid DESC LIMIT 5").fetchall()

    def reply_to_sticky(self, key, content, expected=None):
        if not isinstance(content, str) or not content.strip() or len(content) > 12000:
            raise ValueError('Provide the reply text in content.')
        with self.transaction() as db:
            row = record(db, key)
            if row and row.get('kind') == 'sticky':
                _check_revision(row, expected)
                reply = {'id': secrets.token_hex(12), 'content': content.strip(), 'at': now()}
                row['replies'].append(reply)
                row['revision'] += 1
                save_record(db, row)
                return {**reply, 'revision': row['revision']}
        raise ValueError('Sticky note not found.')

    def _followup(self, args, expected):
        if 'date' in args:
            raise ValueError('Use occurrence_day for weekly followup.')
        key, status = args.get('id'), args.get('followup_status')
        if status in ('completed', 'active'):
            with self.transaction(read=True) as db:
                row = record(db, key)
                if not row or row.get('repeat') != 'weekly':
                    raise ValueError('followup requires an active weekly note')
                if expected is None:
                    expected = row['revision']
            change = dict(id=key, state=status, occurrence_day=args.get('occurrence_day'))
            return self.write(change, 'character', expected_revision=expected), row['title']
        with self.transaction() as db:
            row = record(db, key)
            _check_revision(row, expected)
            if not row or row.get('kind') != 'note' or row.get('repeat') != 'weekly' or row.get('state') == 'paused':
                raise ValueError('followup requires an active weekly note')
            current = datetime.fromisoformat(now())
            today = current.date().isoformat()
            checks = self.daily_checks(record_id=key, since=(current.date() - timedelta(days=1)).isoformat(), through=today)
            entry = occurrence(row, today, checks, current)
            day = args.get('occurrence_day') or (entry and entry['day'])
            if not entry or day != entry['day']:
                raise ValueError('followup requires a weekly occurrence due today or yesterday')
            if status not in ('reminded', 'snoozed', 'cancelled'):
                raise ValueError('invalid weekly followup status')
            if entry['state'] == 'completed':
                raise ValueError('This occurrence is completed; reopen it first.')
            until = None
            if status == 'snoozed':
                try:
                    until = datetime.fromisoformat(args.get('snoozed_until', ''))
                except (ValueError, TypeError):
                    raise ValueError('snoozed_until must be a local ISO timestamp') from None
                if until.tzinfo is None or until <= current or until.astimezone(current.tzinfo).date() > calendar_date.fromisoformat(day) + timedelta(days=1):
                    raise ValueError('snoozed_until must be in the future, no later than the day after the occurrence')
                until = until.isoformat()
            row['revision'] += 1
            save_record(db, row)
            self._log_check(row, 'active', 'character', current.isoformat(), day=day,
                            followup=status, snoozed_until=until)
            return {'id': key, 'revision': row['revision'], 'day': day, 'status': status, 'snoozed_until': until}, row['title']

    def _list_records(self, args, limit, offset):
        kind = args.get('kind')
        start, end = args.get('date_from'), args.get('date_to')
        if 'date' in args:
            if start is not None or end is not None:
                raise ValueError('Use date or a date range, not both.')
            if not _ok_date(args['date']):
                raise ValueError('Use date YYYY-MM-DD.')
            start = end = args['date']
        ranged = start is not None or end is not None
        if ranged and kind not in (None, 'event'):
            raise ValueError('Date filters apply to events only.')
        if any(day is not None and not _ok_date(day) for day in (start, end)) or (start and end and start > end):
            raise ValueError('Use an ordered YYYY-MM-DD date range.')
        if kind == 'period':
            with self.transaction(read=True) as db:
                total = db.execute('SELECT count(*) FROM periods').fetchone()[0]
                return self.periods(limit, offset), total, 'period records'

        current = datetime.fromisoformat(now())
        today = current.date().isoformat()
        key = args.get('id')
        if 'id' in args and not isinstance(key, str):
            raise ValueError('invalid record id')
        state = args.get('state', 'active' if kind == 'deadline' and key is None else None)
        if not all(isinstance(v, str) or v is None for v in (kind, state)):
            raise ValueError('invalid kind or state')
        if ranged:
            kind = 'event'
        with self.transaction(read=True):
            rows, total = self.record_page(key=key, kind=kind, state=state, start=start, end=end,
                                           today=today, limit=limit, offset=offset)
            checks = {}
            if any(row.get('repeat') in ('daily', 'weekly') for row in rows):
                checks = self.daily_checks(record_id=key, since=(current.date() - timedelta(days=1)).isoformat(), through=today)
        if kind == 'sticky':
            return [{k: row[k] for k in ('id', 'kind', 'revision', 'date', 'content')} | {'replies': self.visible_sticky_replies(row)}
                    for row in rows], total, 'sticky notes'
        if kind == 'deadline':
            return [
                {**{k: row[k] for k in ('id', 'revision', 'title', 'content', 'date', 'state') if k in row},
                 'days_left': (calendar_date.fromisoformat(row['date']) - current.date()).days}
                for row in rows
            ], total, 'deadlines'

        rows = [effective(row, today, checks) for row in rows]
        for row in rows:
            if row.get('repeat') not in ('daily', 'weekly'):
                continue
            row['occurrence'] = occurrence(row, today, checks, current)
            if row['repeat'] == 'daily' and current.hour < 6:
                yesterday = (current.date() - timedelta(days=1)).isoformat()
                if previous := checks['days'].get(yesterday, {}).get(row['id']):
                    row['previous_occurrence'] = {'day': yesterday, **previous}
        if key is None:
            rows = [_event_summary(row, details=ranged) if row['kind'] == 'event' else row for row in rows]
        return rows, total, 'life records'

    def invoke(self, args, *, revisions=None):
        try:
            if not isinstance(args, dict):
                raise ValueError('invalid arguments')
            action = args.get('action')
            key = args.get('id')
            if args.get('kind') == 'care':
                from veil.life.life_care import manage
                result = manage(self.path.parent, args, datetime.fromisoformat(now()))
                return json.dumps(result, ensure_ascii=False), '成功', '睡眠约定'
            expected = args.get('expected_revision')
            if action in ('update', 'delete', 'followup', 'reply', 'delete_reply') and revisions is not None:
                if not isinstance(key, str) or (expected is None and key not in revisions):
                    raise ValueError('Read the record by id first or supply its expected_revision.')
                if expected is None:
                    expected = revisions[key]
            if 'occurrence_day' in args and not _ok_date(args['occurrence_day']):
                raise ValueError('Use occurrence_day YYYY-MM-DD or omit it for the current occurrence.')
            if action in READ_ACTIONS:
                offset = args.get('offset', 0)
                limit = args.get('limit', 1 if action == 'history' else 20)
                if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
                    raise ValueError('Use offset >= 0 and limit 1..200.')
                if action == 'history':
                    result, total = self.history_page(key, limit, offset)
                    summary = 'record history'
                else:
                    result, total, summary = self._list_records(args, limit, offset)
                if revisions is not None:
                    revisions.update((r['id'], r['revision']) for r in result if 'revision' in r)
                if total > limit or 'offset' in args or 'limit' in args:
                    result = {'total': total, 'next_offset': offset + limit if offset + limit < total else None,
                              'items': result}
            elif action == 'followup':
                result, summary = self._followup(args, expected)
            elif action == 'reply':
                result = self.reply_to_sticky(key, args.get('content'), expected)
                if revisions is not None:
                    revisions[key] = result['revision']
                summary = 'sticky note reply'
            elif action == 'delete_reply':
                revision = self.delete_sticky_reply(key, args.get('reply_id'), expected)
                if revisions is not None:
                    revisions[key] = revision
                return 'Withdrawn.', '成功', 'sticky note reply'
            elif action == 'mood':
                day = args.get('date') or now()[:10]
                emoji = args.get('emoji', '')
                if not isinstance(emoji, str):
                    raise ValueError('emoji must be text')
                slot = self.set_mood(day, 'character', emoji.strip())
                result = {'date': day, 'moods': {who: mood['emoji'] for who, mood in slot.items()}}
                summary = 'mood'
            elif action == 'delete':
                if not isinstance(key, str):
                    raise ValueError('delete requires id')
                self.delete(key, 'character', expected_revision=expected)
                return 'Deleted.', '成功', 'life record'
            elif action in ('create', 'update'):
                if action == 'create' and key:
                    raise ValueError('create cannot set id')
                if action == 'update' and not key:
                    raise ValueError('update requires id')
                excluded = ('action', 'expected_revision', 'offset', 'limit', 'emoji', 'date_from', 'date_to', 'followup_status', 'snoozed_until')
                body = {k: v for k, v in args.items() if k not in excluded}
                result = self.write(body, 'character', expected_revision=expected, calendar_receipt=True)
                summary = result['title']
            else:
                raise ValueError('invalid action')
            if revisions is not None and action in ('create', 'update', 'followup'):
                revisions[result['id']] = result['revision']
            return json.dumps(result, ensure_ascii=False), '成功', summary
        except OSError:
            return 'The life record operation did not confirm a result. Read the record before trying again.', '出错', 'life record'
        except (ValueError, UnicodeError) as exc:
            return str(exc), '被拒绝', 'life record'
