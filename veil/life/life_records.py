"""Role-local life records shared with Lan through the local desktop service."""
from datetime import date as calendar_date, datetime, timedelta
import json
import logging
import os
from pathlib import Path
import re
import secrets
from types import SimpleNamespace
import unicodedata

from veil.core.agent_types import UserError, identity_fields, identity_text, now, preserve_identity_rows, semantic_role
from veil.paths import atomic_write_bytes

LIFE_TOOL = SimpleNamespace(
    name='life_record',
    description=(
        'List by kind/id, offset/limit. Events: date or date_from/date_to, time for reminders. '
        'Deadlines never remind. Across turns pass revision as expected_revision. Delete only yours. '
        'Repeats: state covers series, occurrence the due check. Daily: date starts series; check via '
        'state + occurrence_day (today or yesterday before 06:00). Weekly followup: today/yesterday, '
        'snooze with timezone. Sticky: reply by id/content, withdraw own by id/reply_id. '
        'Empty mood clears. Period read-only, null end unknown.'
    ),
    inputSchema={
        'type': 'object',
        'additionalProperties': False,
        'properties': {
            'action': {'type': 'string', 'enum': ['list', 'create', 'update', 'delete', 'mood', 'reply', 'delete_reply', 'followup']},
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


def _local_day(value):
    text = str(value or '').strip()
    if not text:
        return ''
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
        if parsed.tzinfo is not None:
            return parsed.astimezone().date().isoformat()
    except ValueError:
        pass
    return text[:10]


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
    # Before the check log existed only the last completion was known.
    stamp = row.get('completed_at') or row.get('last_completed_at')
    if stamp and (row.get('last_completion_day') or _local_day(stamp)) == day:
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
    if expected is not None and (type(expected) is not int or not row or row.get('revision', 0) != expected):
        raise ValueError('这条记录已更新，请重新打开后再操作。')


def effective(row, today=None, checks=None):
    """Repeating to-dos show as unchecked once their completion day has passed."""
    if isinstance(row, dict) and row.get('kind') == 'sticky':
        return {**row, 'replies': LifeRecords.visible_sticky_replies(row)}
    today = today or now()[:10]
    if not isinstance(row, dict) or row.get('repeat') not in ('daily', 'weekly') or row.get('state') == 'paused':
        return row
    entry = check_on(row, today, checks)
    if entry['state'] == 'completed':
        return {**row, 'state': 'completed', 'completed_at': entry['at']}
    if row.get('state') == 'completed':
        return {**row, 'state': 'active', 'completed_at': None, 'last_completed_at': row.get('completed_at')}
    return row


RECORD_FIELDS = ('title', 'content', 'date', 'time', 'state', 'kind', 'repeat', 'remind', 'remind_before')
FOLD_AFTER = 30


def fold_completed(rows):
    """Keep the newest completed one-off notes visible; return (visible rows, folded count)."""
    done = sorted(
        (r for r in rows if r.get('kind') == 'note' and r.get('repeat') not in ('daily', 'weekly') and r.get('state') == 'completed'),
        key=lambda r: str(r.get('completed_at') or ''),
        reverse=True,
    )
    hidden = {r['id'] for r in done[FOLD_AFTER:]}
    return [r for r in rows if r.get('id') not in hidden], len(hidden)


TIME_RE = re.compile(r'([01]\d|2[0-3]):[0-5]\d')
MOOD_PEOPLE = ('user', 'character')
MAX_MOOD_CHARS = 16
EMOJI_PUNCTUATION = '\u303d\u2139\u203c\u2049\u3030'  # emoji whose base character is a letter or punctuation


def _emoji_category(ch):
    # Python's own Unicode tables lag behind (3.11 knows Unicode 14): a newer emoji such as 🫨 reads as unassigned.
    # The pictograph planes hold nothing but symbols, so an unassigned code point there counts as one.
    kind = unicodedata.category(ch)
    return 'So' if kind == 'Cn' and 0x1F000 <= ord(ch) <= 0x1FAFF else kind


def valid_emoji(value):
    """Accept emoji sequences, including skin tones, ZWJ families, flags and keycaps."""
    if not isinstance(value, str) or not value or len(value) > MAX_MOOD_CHARS:
        return False
    keycap = '\u20e3' in value
    for ch in value:
        kind = _emoji_category(ch)
        if (kind[0] in 'SPM' and not ch.isascii()) or ch == '\u200d' or ch in EMOJI_PUNCTUATION or 0xE0020 <= ord(ch) <= 0xE007F:
            continue
        if keycap and ch in '0123456789#*':
            continue
        return False
    return any(_emoji_category(ch) in ('So', 'Sm') or ch in EMOJI_PUNCTUATION for ch in value) or keycap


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


def _iter_jsonl(path):
    """Yield valid dict entries from a JSONL file, skipping truncated or malformed lines."""
    if not path.exists():
        return
    for line in path.read_bytes().splitlines():
        try:
            entry = json.loads(line.decode('utf-8'))
        except (ValueError, UnicodeError):
            continue
        if isinstance(entry, dict):
            yield entry


def _append_jsonl(path, row, *, close_torn_line=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    broken = False
    if close_torn_line and path.exists() and path.stat().st_size:
        with path.open('rb') as handle:
            handle.seek(-1, os.SEEK_END)
            broken = handle.read(1) != b'\n'
    with path.open('a', encoding='utf-8') as handle:
        if broken:
            handle.write('\n')
        handle.write(json.dumps(row, ensure_ascii=False) + '\n')
        handle.flush()
        os.fsync(handle.fileno())


def _event_summary(row, *, details=False):
    fields = ('id', 'revision', 'kind', 'date', 'time', 'title', 'state', 'created_by', 'remind', 'remind_before')
    summary = {k: row[k] for k in fields if k in row}
    if details:
        summary['content'] = row.get('content', '')
    elif row.get('content'):
        summary['has_content'] = True
    return summary


class LifeRecords:
    """Shared calendar. Characters can edit owner records but cannot delete them."""

    def __init__(self, store, character_id, cfg=None):
        self.store, self.cfg = store, cfg
        self.revision = 0
        self.path = Path(store.root) / character_id / 'life-records.json'
        self.checks_path = self.path.with_name('life-daily-checks.jsonl')
        self.reminders_path = self.path.with_name('calendar-reminders.jsonl')
        self.daily_reminder_path = self.path.with_name('calendar-daily-reminders.jsonl')
        self.daily_hint_path = self.path.with_name('calendar-daily-hints.jsonl')
        self.moods_path = self.path.with_name('life-moods.json')
        self.on_lan_record_changed = None
    def _document(self):
        if not self.path.exists():
            return {'records': []}
        value = json.loads(self.path.read_text(encoding='utf-8'))
        if not isinstance(value, dict) or not isinstance(value.get('records'), list):
            raise ValueError('life records are damaged')
        return value

    def read(self):
        with self.store.mutex:
            return [identity_fields(row) for row in self._document()['records']]

    def periods(self):
        with self.store.mutex:
            return self._document().get('periods', [])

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
        with self.store.mutex:
            document = self._document()
            existing = document.get('periods', [])
            if previous is not None and not any(
                    row['start'] == previous and (expected is ... or expected == row['end']) for row in existing):
                raise ValueError('经期记录已更新，请重新打开后再操作')
            periods = [row for row in existing if row['start'] != previous]
            if not deleting:
                if any((end is None or row['start'] <= end)
                       and (row['end'] is None or row['end'] >= start) for row in periods):
                    raise ValueError('日期和另一条经期记录重叠')
                periods.append({'start': start, 'end': end})
                periods.sort(key=lambda row: row['start'])
            document['periods'] = periods
            self._save_document(document)
            return periods

    def _save(self, rows, document=None):
        if document is None:
            document = self._document()
        document['records'] = preserve_identity_rows(rows, document['records'])
        self._save_document(document)

    def _save_document(self, document):
        atomic_write_bytes(self.path, (json.dumps(document, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
        self.revision += 1

    def write(self, body, actor, *, expected_revision=None, calendar_receipt=False):
        actor = semantic_role(actor)
        with self.store.mutex:
            document = self._document()
            rows = [identity_fields(row) for row in document['records']]
            key = body.get('id')
            creation = body.get('create_id')
            if creation is not None:
                if (actor != 'user' or key is not None or not isinstance(creation, str)
                        or not re.fullmatch(r'[a-f0-9]{32}', creation)):
                    raise ValueError('invalid creation id')
                existing = next((r for r in rows if r.get('id') == creation), None)
                if existing:
                    return effective(existing)
            prior = next((r for r in rows if r.get('id') == key), None) if key else None
            if key and not prior:
                raise ValueError('record not found')
            _check_revision(prior, expected_revision)
            original = prior
            current = datetime.fromisoformat(now())
            today = current.date().isoformat()
            repeating = prior and prior.get('repeat') in ('daily', 'weekly')
            checks = self.daily_checks([prior], record_id=key, repair=True) if repeating else {'days': {}}
            if prior:
                prior = effective(prior, today, checks)
            check_only = (repeating and prior['state'] != 'paused' and (
                body.get('state') == 'completed' and set(body) <= {'id', 'state', 'date'}
                or body.get('state') == 'active' and set(body) == {'id', 'state'}))
            if 'occurrence_day' in body or check_only:
                day = self._target_day(prior, body, actor, current)
                if day != today:
                    return self._check_yesterday(rows, document, original, prior, body['state'], actor,
                                                 current.isoformat(), day, checks)
                body = {'id': key, 'state': body['state']}
            row = self._build_validated_row(body, prior, original, actor, current)
            undo_id = None
            event_change = row['kind'] == 'event' or (prior and prior['kind'] == 'event')
            if calendar_receipt and actor == 'character' and event_change and (
                    not prior or any(prior.get(k) != row[k] for k in RECORD_FIELDS)):
                # Stage before committing. An interrupted write can never undo a different record.
                undo_id = secrets.token_hex(12)
                _append_jsonl(self.path.with_name('calendar-agreements.jsonl'),
                              {'at': row['updated_at'], 'undo_id': undo_id, 'before': original, 'after': row},
                              close_torn_line=True)
            if original:
                rows[rows.index(original)] = row
            else:
                rows.append(row)
            self._save(rows, document)
            if row['repeat'] in ('daily', 'weekly'):
                checked = checks['days'].get(today, {}).get(row['id'], {})
                if (checked.get('state', 'unchecked') != _check_state(row['state'])
                        or ('state' in body and checked.get('followup'))):
                    self._log_check(row, row['state'], actor, row['updated_at'])
        self._notify_record_change(prior, row, actor, undo_id)
        return row

    def _target_day(self, row, body, actor, current):
        today = current.date().isoformat()
        yesterday = (current.date() - timedelta(days=1)).isoformat()
        if (not row or row.get('state') == 'paused' or row.get('repeat') not in ('daily', 'weekly')
                or body.get('state') not in ('active', 'completed')
                or set(body) - {'id', 'state', 'occurrence_day', 'date'}
                or ('date' in body and 'occurrence_day' in body)):
            raise ValueError('Use occurrence_day only to check or reopen a repeating note.')
        day = body.get('occurrence_day', body.get('date'))
        if row['repeat'] == 'weekly':
            due = occurrence_day(row, today)
            if not due or (day is not None and day != due):
                raise ValueError('This weekly occurrence is no longer editable. Refresh the calendar.')
            return due

        # Old tools omitted the day when responding to a late-night prompt.
        if actor == 'character' and current.hour < 6 and day is None and body['state'] == 'completed':
            if any(row['id'] in entry.get('ids', ()) for path in (self.daily_reminder_path, self.daily_hint_path)
                   for entry in self._daily_claims(path, yesterday)):
                day = yesterday
        if day is None:
            day = today
        if day != today and not (actor == 'character' and day == yesterday and current.hour < 6):
            raise ValueError('This daily occurrence is no longer editable. Refresh the calendar.')
        if not daily_due(row, day):
            raise ValueError('This daily to-do has not started.')
        return day

    def _check_yesterday(self, rows, document, original, prior, state, actor, stamp, day, checks):
        entry = check_on(prior, day, checks)
        before = 'completed' if entry.get('state') == 'completed' else 'active'
        changed = before != state or entry.get('followup')
        done_at = (entry['at'] if before == 'completed' else stamp) if state == 'completed' else None
        if changed:
            # A late check belongs only to its day. Preserve today's state, author and timestamp.
            saved = {**prior, 'revision': prior.get('revision', 0) + 1}
            rows[rows.index(original)] = saved
            self._save(rows, document)
            self._log_check(saved, state, actor, stamp, day=day)
        else:
            saved = prior
        result = {**saved, 'state': state, 'completion_day': day, 'completed_at': done_at,
                  'today_state': prior['state']}
        if changed and prior['repeat'] == 'weekly':
            self._notify_record_change({**prior, 'state': before, 'date': day}, {**result, 'date': day}, actor)
        return result

    def _build_validated_row(self, body, prior, original, actor, current):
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
            raise ValueError('invalid record')
        if repeat not in ('none', 'daily', 'weekly') or (repeat != 'none' and kind != 'note'):
            raise ValueError('invalid record')
        if not isinstance(title, str) or not title.strip() or len(title) > 240:
            raise ValueError('invalid record')
        if not isinstance(content, str) or len(content) > 12000:
            raise ValueError('invalid record')
        if not isinstance(time, str) or (time and (kind != 'event' or not TIME_RE.fullmatch(time))):
            raise ValueError('invalid record')
        if not _ok_date(date):
            raise ValueError('invalid record date')
        if state not in ('active', 'completed', 'paused', 'cancelled') or (state == 'cancelled' and kind != 'event'):
            raise ValueError('invalid record')
        if (not isinstance(remind, bool) or type(remind_before) is not int
                or remind_before not in (0, 15, 30) or (remind and (kind != 'event' or not time))):
            raise ValueError('invalid record')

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
        history = []
        if original:
            history = original.get('history', []) + [{
                'at': original['updated_at'],
                'by': original['updated_by'],
                'title': original['title'],
                'content': original['content'],
                'state': original['state'],
                'date': original.get('date'),
                'time': original.get('time', ''),
            }]
        completed_at = None
        if state == 'completed':
            completed_at = previous.get('completed_at') if previous.get('state') == 'completed' else stamp

        row = {
            'id': body.get('id') or body.get('create_id') or secrets.token_hex(12),
            'revision': previous.get('revision', 0) + 1,
            'kind': kind,
            'title': title.strip(),
            'content': content,
            'owner': previous.get('owner', actor),
            **schedule_fields,
            'state': state,
            'mood': previous.get('mood', ''),
            'repeat': repeat,
            'reminder_revision': stamp if schedule_changed else prior.get('reminder_revision', prior.get('updated_at')),
            'auto_recorded': prior.get('auto_recorded', False) if prior else False,
            'created_at': previous.get('created_at', stamp),
            'created_by': previous.get('created_by', actor),
            'updated_at': stamp,
            'updated_by': actor,
            'history': history[-50:],
            'completed_at': completed_at,
        }
        if kind == 'sticky' and 'replies' in previous:
            row['replies'] = previous['replies']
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
        with self.store.mutex:
            document = self._document()
            rows = [identity_fields(row) for row in document['records']]
            row = next((r for r in rows if r.get('id') == key), None)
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
            _append_jsonl(
                self.path.with_name('life-records-deleted.jsonl'),
                {'deleted_at': now(), 'deleted_by': actor, 'record': row},
            )
            rows.remove(row)
            self._save(rows, document)

    def claim_due_reminder(self, at=None):
        """Claim one due event once, including reminders missed while VEIL was closed."""
        current = at or datetime.fromisoformat(now())
        with self.store.mutex:
            attempts = {(e['id'], e['schedule_revision']): e['status'] for e in _iter_jsonl(self.reminders_path)
                        if e.get('status') in ('claimed', 'processed') and e.get('id') and e.get('schedule_revision')}
            for row in self.read():
                if row.get('kind') != 'event' or row.get('state') != 'active' or not row.get('remind') or not row.get('time'):
                    continue
                revision = row.get('updated_at')
                schedule_revision = row.get('reminder_revision', revision)
                status = attempts.get((row['id'], schedule_revision))
                if status == 'processed':
                    continue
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
                    _append_jsonl(self.reminders_path, event, close_torn_line=True)
                return event
        return None

    def missed_reminders(self):
        return {
            (entry.get('id'), entry.get('schedule_revision') or entry.get('revision')): entry.get('time')
            for entry in _iter_jsonl(self.reminders_path)
            if entry.get('status') == 'processed' and entry.get('outcome') == 'missed'
        }

    def current_due_reminder(self, event):
        if not isinstance(event, dict):
            return None
        row = next((r for r in self.read() if r.get('id') == event.get('id')), None)
        if (not row or row.get('kind') != 'event' or row.get('state') != 'active' or not row.get('remind')
                or row.get('reminder_revision', row.get('updated_at')) != event.get('schedule_revision')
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
        with self.store.mutex:
            _append_jsonl(self.reminders_path, {**event, 'status': 'processed'}, close_torn_line=True)
            if event.get('outcome') == 'missed':
                self.revision += 1

    def claim_daily_reminder(self, at=None):
        return self._claim_daily(self.daily_reminder_path, at or datetime.fromisoformat(now()), 30)

    def finish_daily_reminder(self, day, *, failed, hint=False):
        with self.store.mutex:
            _append_jsonl(self.daily_hint_path if hint else self.daily_reminder_path, {'day': day, 'failed': failed, 'at': now()},
                          close_torn_line=True)

    def claim_daily_hint(self):
        event = self._claim_daily(self.daily_hint_path, datetime.fromisoformat(now()), 50)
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
        with self.store.mutex:
            rows = self.read()
            checks = self.daily_checks(rows)
        return [
            r for r in rows
            if daily_due(r, day)
            and (ids is None or r['id'] in ids) and r.get('state') != 'paused'
            and check_on(r, day, checks)['state'] != 'completed'
        ]

    def daily_reply_current(self, day, pending):
        # Called under the chat commit lock. The role may have checked its own work this turn.
        rows = {r['id']: r for r in self.read()}
        checks = self.daily_checks(rows.values())['days'].get(day, {})
        for before in pending:
            key = before['id']
            row = rows.get(key)
            if not row or not daily_due(row, day) or row.get('state') == 'paused':
                return False
            if any(row.get(k) != before.get(k) for k in ('title', 'content', 'date')):
                return False
            entry = checks.get(key, {})
            if entry.get('state') == 'completed' and entry.get('by') != 'character':
                return False
        return True

    def _claim_daily(self, path, current, start_minute):
        if not (current.hour < 6 or (current.hour == 23 and current.minute >= start_minute)):
            return None
        day = (current.date() - timedelta(days=current.hour < 6)).isoformat()
        with self.store.mutex:
            # Never run a second paid wake. A failed wake can still leave one hint in ordinary chat.
            claims = list(self._daily_claims(path, day))
            if claims and (path == self.daily_reminder_path or not claims[-1].get('failed')):
                return None
            if path == self.daily_hint_path:
                attempts = list(self._daily_claims(self.daily_reminder_path, day))
                # Old rows without a status were final. New claims need a result, so a
                # restart between claim and send still permits a free hint, never a second wake.
                if attempts and not (attempts[-1].get('failed') or attempts[-1].get('claimed')):
                    return None
            pending = self.pending_daily(day)
            if not pending:
                return None
            row = {'day': day, 'ids': [r['id'] for r in pending], 'at': current.isoformat()}
            if path == self.daily_reminder_path:
                row['claimed'] = True
            _append_jsonl(path, row, close_torn_line=True)
            return {**row, 'pending': pending} if path == self.daily_hint_path else row

    @staticmethod
    def _daily_claims(path, day):
        for row in _iter_jsonl(path):
            if row.get('day') == day:
                yield row

    def undo_auto(self, undo_id):
        if not isinstance(undo_id, str) or not re.fullmatch(r'[0-9a-f]{24}', undo_id):
            raise ValueError('invalid undo request')
        path = self.path.with_name('calendar-agreements.jsonl')
        with self.store.mutex:
            if not path.exists():
                raise ValueError('undo expired')
            entries = list(_iter_jsonl(path))
            if any(e.get('undone') == undo_id for e in entries):
                raise ValueError('already undone')
            entry = next((e for e in reversed(entries) if e.get('undo_id') == undo_id), None)
            if not entry or datetime.fromisoformat(now()) - datetime.fromisoformat(entry['at']) > timedelta(hours=24):
                raise ValueError('undo expired')
            after, before, rows = entry['after'], entry['before'], self.read()
            current = next((r for r in rows if r.get('id') == after.get('id')), None)
            if current != identity_fields(after):
                raise ValueError('record changed since automatic update')
            if before:
                before = {**before, 'revision': current.get('revision', 0) + 1}
                rows[rows.index(current)] = before
            else:
                rows.remove(current)
            self._save(rows)
            _append_jsonl(path, {'undone': undo_id, 'at': now()})
            return before

    # Keep each change so past days can be reconstructed.
    def _log_check(self, row, state, actor, stamp, day=None, *, followup=None, snoozed_until=None):
        # A line cut short by an earlier failed write (disk full, say) is closed off first, so this line stays
        # whole and readable; the broken piece is skipped when read.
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
        _append_jsonl(self.checks_path, entry, close_torn_line=True)
        self.revision += 1

    def ensure_checks_started(self, today=None):
        """The day the log starts: before it a past day can only be partly reconstructed. Daily to-dos already
        ticked that day are written in as the log's first lines, so the start day keeps them too."""
        with self.store.mutex:
            if self.checks_path.exists():
                return
            day = today or now()[:10]
            ticked = [
                r for r in (effective(r) for r in self.read())
                if r.get('kind') == 'note' and r.get('repeat') in ('daily', 'weekly')
                and r.get('state') == 'completed' and str(r.get('completed_at') or '')[:10] == day
            ]
            lines = [
                {'started': day},
                *({
                    'day': day, 'id': row['id'], 'title': row.get('title'),
                    'state': 'completed', 'at': row['completed_at'], 'by': row.get('updated_by'),
                } for row in ticked),
            ]
            atomic_write_bytes(
                self.checks_path,
                ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in lines).encode('utf-8'),
            )

    def daily_checks(self, rows=None, *, record_id=None, repair=False):
        """{'started': day or None, 'days': {day: {id: {'state','at','by','title'}}}} — last entry per day wins.
        Before the log started, completions found in the records' own history are added as evidence."""
        with self.store.mutex:
            entries = list(_iter_jsonl(self.checks_path))
            rows = self.read() if rows is None else rows
        started, days = None, {}
        for item in entries:
            if 'started' in item:
                started = started or item['started']
                continue
            if ((record_id is None or item.get('id') == record_id)
                    and item.get('state') in ('unchecked', 'completed')
                    and _ok_date(item.get('day')) and isinstance(item.get('id'), str)):
                days.setdefault(item['day'], {})[item['id']] = identity_fields(
                    {k: item.get(k) for k in ('state', 'at', 'by', 'title')}
                    | {k: item[k] for k in ('followup', 'snoozed_until') if k in item}
                )
        for row in rows:
            if row.get('kind') != 'note' or row.get('repeat') not in ('daily', 'weekly'):
                continue
            # The atomic record may have committed before a failed log append. Reconcile on
            # first read, and persist the missing fact before the next edit displaces it.
            key = row['id']
            stamp = row.get('updated_at') or ''
            day = stamp[:10]
            entry = days.get(day, {}).get(key, {})
            if started and day >= started and _ok_date(day) and (entry.get('at') or '') <= stamp:
                done = row.get('state') == 'completed' and _local_day(row.get('completed_at')) == day
                state = 'completed' if done else 'unchecked'
                if entry.get('state', 'unchecked') != state:
                    at = row['completed_at'] if done else stamp
                    if repair:
                        self._log_check(row, state, row.get('updated_by'), at)
                    days.setdefault(day, {})[key] = dict(state=state, at=at, by=row.get('updated_by'), title=row['title'])
            # history keeps each version with the time it was saved: a saved "completed" was a tick that day
            versions = [
                *row.get('history', []),
                {'at': row.get('updated_at'), 'by': row.get('updated_by'), 'state': row.get('state')},
            ]
            stamps = [(v.get('at'), v.get('by')) for v in versions if v.get('state') == 'completed']
            if row.get('completed_at'):
                stamps.append((row['completed_at'], row.get('updated_by')))
            for at, by in stamps:
                day = str(at or '')[:10]
                if not _ok_date(day) or (started and day >= started):
                    continue
                days.setdefault(day, {}).setdefault(
                    row['id'],
                    {'state': 'completed', 'at': at, 'by': by, 'title': row.get('title'), 'reconstructed': True},
                )
        return {'started': started, 'days': days}

    def _mood_days(self):
        if not self.moods_path.exists():
            return {}
        value = json.loads(self.moods_path.read_text(encoding='utf-8'))
        if not isinstance(value, dict) or not isinstance(value.get('days'), dict):
            raise ValueError('life moods are damaged')
        return value['days']

    def moods(self):
        with self.store.mutex:
            return {
                day: {semantic_role(person): slot for person, slot in people.items()}
                for day, people in self._mood_days().items()
            }

    def set_mood(self, day, person, emoji):
        person = semantic_role(person)
        if person not in MOOD_PEOPLE or not _ok_date(day):
            raise ValueError('invalid mood')
        if day > now()[:10]:
            raise ValueError('a mood cannot be set for a future day')
        if emoji and not valid_emoji(emoji):
            raise ValueError('mood must be one emoji')
        with self.store.mutex:
            days = self._mood_days()
            slot = {key: value for key, value in days.get(day, {}).items() if semantic_role(key) != person}
            if emoji:
                slot[person] = {'emoji': emoji, 'at': now()}
            if slot:
                days[day] = slot
            else:
                days.pop(day, None)
            atomic_write_bytes(
                self.moods_path,
                (json.dumps({'days': days}, ensure_ascii=False, indent=2) + '\n').encode('utf-8'),
            )
            self.revision += 1
            return {semantic_role(key): value for key, value in slot.items()}

    @staticmethod
    def _sticky_replies(row):
        # Old replies never had an ID. Removal retains the original slot, so these IDs stay stable.
        return [{**reply, 'id': reply.get('id') or f'legacy-{index}'}
                for index, reply in enumerate(row.get('replies', []))]

    @classmethod
    def visible_sticky_replies(cls, row):
        return [reply for reply in cls._sticky_replies(row) if not reply.get('removed_at')]

    def delete_sticky_reply(self, key, reply_id):
        if not isinstance(reply_id, str) or not reply_id:
            raise ValueError('Provide the reply ID from list sticky.')
        # Only the role tool writes sticky replies; the owner writes the sticky itself.
        with self.store.mutex:
            rows = self.read()
            for row in rows:
                if row.get('id') != key or row.get('kind') != 'sticky':
                    continue
                replies = self._sticky_replies(row)
                for reply in replies:
                    if reply['id'] == reply_id and not reply.get('removed_at'):
                        reply['removed_at'] = now()
                        row['replies'] = replies
                        row['revision'] = row.get('revision', 0) + 1
                        self._save(rows)
                        return
                break
        raise ValueError('Sticky note reply not found.')

    def reply_to_sticky(self, key, content):
        if not isinstance(content, str) or not content.strip() or len(content) > 12000:
            raise ValueError('Provide the reply text in content.')
        with self.store.mutex:
            rows = self.read()
            for row in rows:
                if row.get('id') == key and row.get('kind') == 'sticky':
                    reply = {'id': secrets.token_hex(12), 'content': content.strip(), 'at': now()}
                    row['replies'] = [*row.get('replies', []), reply]
                    row['revision'] = row.get('revision', 0) + 1
                    self._save(rows)
                    return reply
        raise ValueError('Sticky note not found.')

    def _followup(self, args, expected):
        with self.store.mutex:
            key, status = args.get('id'), args.get('followup_status')
            rows = self.read()
            row = next((r for r in rows if r.get('id') == key), None)
            _check_revision(row, expected)
            if not row or row.get('kind') != 'note' or row.get('repeat') != 'weekly' or row.get('state') == 'paused':
                raise ValueError('followup requires an active weekly note')
            current = datetime.fromisoformat(now())
            today = current.date().isoformat()
            entry = occurrence(row, today, self.daily_checks([row], record_id=key), current)
            day = args.get('occurrence_day') or args.get('date') or (entry and entry['day'])
            if not entry or day != entry['day']:
                raise ValueError('followup requires a weekly occurrence due today or yesterday')
            if status in ('completed', 'active'):
                result = self.write({'id': key, 'state': status, 'occurrence_day': day}, 'character')
                return result, row['title']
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
            row['revision'] = row.get('revision', 0) + 1
            self._save(rows)
            self._log_check(row, 'active', 'character', current.isoformat(), day=day,
                            followup=status, snoozed_until=until)
            return {'id': key, 'revision': row['revision'], 'day': day, 'status': status, 'snoozed_until': until}, row['title']

    def _list_records(self, args):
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
            return self.periods(), 'period records'

        with self.store.mutex:
            saved = self.read()
            checks = self.daily_checks(saved) if not ranged and kind in (None, 'note') else {}
        if kind == 'sticky':
            notes = [
                {key: row[key] for key in ('id', 'date', 'content')} | {'replies': self.visible_sticky_replies(row)}
                for row in saved if row.get('kind') == 'sticky' and ('id' not in args or row['id'] == args['id'])
            ]
            return notes, 'sticky notes'

        current = datetime.fromisoformat(now())
        today = current.date().isoformat()
        rows = [effective(row, today, checks) for row in saved
                if row.get('kind') not in ('diary', 'sticky') and (not kind or row.get('kind') == kind)]
        state = args.get('state', 'active' if kind == 'deadline' else None)
        if state is not None:
            rows = [r for r in rows if r.get('state') == state]
        if 'id' in args:
            rows = [r for r in rows if r['id'] == args['id']]
        if kind == 'deadline':
            return [
                {**{key: row[key] for key in ('id', 'revision', 'title', 'content', 'date', 'state') if key in row},
                 'days_left': (calendar_date.fromisoformat(row['date']) - current.date()).days}
                for row in sorted(rows, key=lambda r: r['date'])
            ], 'deadlines'

        if ranged or kind == 'event':
            events = [r for r in rows if r['kind'] == 'event'
                      and (start is None or r['date'] >= start)
                      and (end is None or r['date'] <= end)]
            events.sort(key=lambda r: (r['date'], r.get('time') or '99:99'))
            if not ranged:
                # Keep today's entries ahead of the archive even if the tool result is clipped.
                events = ([r for r in events if r['date'] >= today]
                          + [r for r in reversed(events) if r['date'] < today])
            if 'id' not in args:
                events = [_event_summary(r, details=ranged) for r in events]
            return events, 'life records'

        for row in rows:
            if row.get('repeat') not in ('daily', 'weekly'):
                continue
            row['occurrence'] = occurrence(row, today, checks, current)
            if row['repeat'] == 'daily' and current.hour < 6:
                yesterday = (current.date() - timedelta(days=1)).isoformat()
                if previous := checks['days'].get(yesterday, {}).get(row['id']):
                    row['previous_occurrence'] = {'day': yesterday, **previous}
        if not kind and 'id' not in args:
            # Don't let the event archive evict standing tasks or reverse their order.
            current = [_event_summary(r) for r in rows if r['kind'] == 'event' and r['date'] == today]
            other = [r for r in rows if r['kind'] != 'event']
            events = [_event_summary(r) for r in reversed(rows) if r['kind'] == 'event' and r['date'] != today]
            rows = current + other + events
        return rows, 'life records'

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
            if action in ('update', 'delete', 'followup') and revisions is not None:
                if not isinstance(key, str) or (expected is None and key not in revisions):
                    raise ValueError('Read the record by id first or supply its expected_revision.')
                if expected is None:
                    expected = revisions[key]
            if action == 'list':
                offset, limit = args.get('offset', 0), args.get('limit', 20)
                if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
                    raise ValueError('Use offset >= 0 and limit 1..200.')
                result, summary = self._list_records(args)
                total = len(result)
                result = result[offset:offset + limit]
                if revisions is not None:
                    revisions.update((r['id'], r.get('revision', 0)) for r in result if 'id' in r)
                if total > limit or 'offset' in args or 'limit' in args:
                    result = {'total': total, 'next_offset': offset + limit if offset + limit < total else None,
                              'items': result}
            elif action == 'followup':
                result, summary = self._followup(args, expected)
            elif action == 'reply':
                result = self.reply_to_sticky(key, args.get('content'))
                summary = 'sticky note reply'
            elif action == 'delete_reply':
                self.delete_sticky_reply(key, args.get('reply_id'))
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


def desktop_records(chat):
    """Project shared records and long tasks for the desktop life view."""
    records = chat.life_records
    with records.store.mutex:
        document = records._document()
        stored = [identity_fields(row) for row in document['records'] if isinstance(row, dict)]
        missed, checks, moods = records.missed_reminders(), records.daily_checks(stored), records.moods()
        periods = document.get('periods', [])
        today = now()[:10]
        rows = [effective(row, today, checks) for row in stored if row.get('kind') != 'diary']
        for row in rows:
            if row.get('repeat') in ('daily', 'weekly'):
                row['occurrence_day'] = occurrence_day(row, today)
                row['interval_days'] = 7 if row['repeat'] == 'weekly' else 1
            elif row['kind'] == 'event':
                key = row['id'], row.get('reminder_revision', row.get('updated_at'))
                if key in missed:
                    row['reminder_missed'] = missed[key]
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
            with chat.life_records.store.mutex:
                row = next((r for r in chat.life_records.read() if isinstance(r, dict)
                            and r.get('id') == key and r.get('kind') != 'diary'), None)
                if row and row.get('repeat') in ('daily', 'weekly'):
                    row = effective(row, checks=chat.life_records.daily_checks([row], record_id=key))
        except (OSError, ValueError):
            return 500, {'error': '生活记录无法安全读取。'}
        return 200, {'found': row is not None, 'record': effective(row) if row else None}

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
