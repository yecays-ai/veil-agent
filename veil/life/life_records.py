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
        'Life: event (time for reminders), note (daily/weekly), plan, deadline (date due, no reminder). '
        'List by kind: deadline shows days left; events: date or date_from/date_to, state, id for details. '
        'Active can be past. Empty time means no time set. Mood: empty clears. '
        'List sticky; reply with id/content, or delete_reply with id/reply_id to withdraw your own reply. '
        'Followup: weekly note by id, due today or yesterday (reminded/snoozed/completed/cancelled/active); '
        'snoozed_until must include timezone. Period is read-only, null end unrecorded. '
        'Delete only events, notes, plans, and deadlines you wrote.'
    ),
    inputSchema={
        'type': 'object',
        'additionalProperties': False,
        'properties': {
            'action': {'type': 'string', 'enum': ['list', 'create', 'update', 'delete', 'mood', 'reply', 'delete_reply', 'followup']},
            'id': {'type': 'string'},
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


def weekly_occurrence(start, today):
    """Today's occurrence, or yesterday's one-day carryover."""
    if weekly_due(start, today):
        return today
    if today:
        yesterday = (calendar_date.fromisoformat(today) - timedelta(days=1)).isoformat()
        if weekly_due(start, yesterday):
            return yesterday
    return None


def current_weekly_check(entry, at):
    """Project the current follow-up without rewriting historical check rows."""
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
    if expected is not None and (not row or row.get('revision', 0) != expected):
        raise ValueError('这条记录已更新，请重新打开后再操作。')


def effective(row, today=None):
    """Repeating to-dos show as unchecked once their completion day has passed."""
    if isinstance(row, dict) and row.get('kind') == 'sticky':
        return {**row, 'replies': LifeRecords.visible_sticky_replies(row)}
    today = today or now()[:10]
    if (isinstance(row, dict) and row.get('repeat') in ('daily', 'weekly')
            and row.get('state') == 'completed' and _local_day(row.get('completed_at')) != today):
        return {**row, 'state': 'active', 'completed_at': None, 'last_completed_at': row.get('completed_at')}
    return row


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
    fields = ('id', 'kind', 'date', 'time', 'title', 'state', 'created_by', 'remind', 'remind_before')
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
        self.calendar_settings_path = self.path.with_name('calendar-settings.json')
        self.moods_path = self.path.with_name('life-moods.json')
        self.on_lan_record_changed = None  # set by Chat: (before, after) -> None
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
            if previous is not None and not any(row['start'] == previous for row in existing):
                raise ValueError('找不到这条记录，请刷新后重试')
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

    def auto_record_enabled(self):
        if not self.calendar_settings_path.exists():
            return True
        value = json.loads(self.calendar_settings_path.read_text(encoding='utf-8'))
        if not isinstance(value, dict) or type(value.get('auto_record')) is not bool:
            raise ValueError('calendar settings are damaged')
        return value['auto_record']

    def set_auto_record_enabled(self, enabled):
        if type(enabled) is not bool:
            raise ValueError('invalid calendar setting')
        with self.store.mutex:
            atomic_write_bytes(self.calendar_settings_path, (json.dumps({'auto_record': enabled}) + '\n').encode('utf-8'))
            self.revision += 1

    def _save(self, rows, document=None):
        if document is None:
            document = self._document()
        document['records'] = preserve_identity_rows(rows, document['records'])
        self._save_document(document)

    def _save_document(self, document):
        atomic_write_bytes(self.path, (json.dumps(document, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
        self.revision += 1

    def write(self, body, actor, *, auto=False, expected_revision=None, undo_id=None):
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
            recurring = body.get('repeat', (prior or {}).get('repeat')) in ('daily', 'weekly')
            record_id = key or creation
            check_rows = [prior] if prior and prior.get('repeat') == 'weekly' else []
            checks = (
                self.daily_checks(check_rows, record_id=record_id)
                if record_id and (recurring or (prior or {}).get('repeat') in ('daily', 'weekly'))
                else {'days': {}}
            )
            if prior:
                prior = effective(prior)
            current = datetime.fromisoformat(now())
            today = current.date().isoformat()
            if 'occurrence_day' in body:
                if (not prior or prior.get('repeat') != 'weekly'
                        or prior.get('state') not in ('active', 'completed')
                        or set(body) != {'id', 'state', 'occurrence_day'}
                        or body.get('state') not in ('completed', 'active')
                        or not body['occurrence_day']
                        or body['occurrence_day'] != weekly_occurrence(prior.get('date'), today)):
                    raise ValueError('This weekly occurrence is no longer editable. Refresh the calendar.')
                body = {k: v for k, v in body.items() if k != 'occurrence_day'}
            carryover = self._try_write_carryover(
                rows, document, original, prior, body, actor, auto, current, today, checks
            )
            if carryover is not None:
                return carryover
            row = self._build_validated_row(body, prior, original, actor, auto, today)
            self._persist_record_write(rows, document, original, prior, row, body, actor, undo_id, checks)
        self._notify_record_change(prior, row, actor, auto)
        return row

    def _try_write_carryover(self, rows, document, original, prior, body, actor, auto, current, today, checks):
        """Settle cross-day daily completion or yesterday's weekly carryover inside the store lock."""
        yesterday = (current.date() - timedelta(days=1)).isoformat()
        target_day = body.get('date')
        cross_day = (
            actor == 'character' and prior and prior.get('repeat') == 'daily'
            and body.get('state') == 'completed' and set(body) <= {'id', 'state', 'date'}
            and current.hour < 6 and (
                target_day == yesterday
                or target_day in (None, today) and any(
                    prior['id'] in row.get('ids', ())
                    for path in (self.daily_reminder_path, self.daily_hint_path)
                    for row in self._daily_claims(path, yesterday)
                )
            )
        )
        weekly_carryover = (
            prior and prior.get('repeat') == 'weekly'
            and prior.get('state') in ('active', 'completed')
            and not auto
            and body.get('state') in ('completed', 'active')
            and set(body) <= {'id', 'state'}
            and not weekly_due(prior.get('date'), today)
            and weekly_due(prior.get('date'), yesterday)
        )
        if not (cross_day or weekly_carryover):
            return None

        stamp = current.isoformat()
        state = body['state']
        checked = checks['days'].get(yesterday, {}).get(prior['id'], {})
        if (weekly_carryover and not checked and original.get('state') == 'completed'
                and _local_day(original.get('completed_at')) == yesterday):
            checked = {'state': 'completed', 'at': original['completed_at'], 'by': original.get('updated_by')}
        before_state = 'completed' if checked.get('state') == 'completed' else 'active'
        changed = before_state != state or bool(checked.get('followup'))
        done_at = checked.get('at') if before_state == state == 'completed' else stamp
        if weekly_carryover and not changed:
            return {
                **prior,
                'state': state,
                'completion_day': yesterday,
                'completed_at': done_at if state == 'completed' else None,
                'today_state': 'active',
            }
        if weekly_carryover:
            self._catch_up_last_day(original, today, checks)
        if changed:
            self._log_check(prior, state, actor, stamp, day=yesterday)
        saved = {
            **original,
            'state': 'active',
            'completed_at': None,
            'revision': original.get('revision', 0) + 1,
            'updated_at': stamp,
            'updated_by': actor,
            'last_completed_at': done_at if state == 'completed' else None,
            'last_completion_day': yesterday if state == 'completed' else None,
        }
        rows[rows.index(original)] = saved
        self._save(rows, document)
        result = {
            **saved,
            'state': state,
            'completion_day': yesterday,
            'completed_at': done_at if state == 'completed' else None,
            'today_state': 'active',
        }
        if weekly_carryover:
            self._notify_record_change(
                {**prior, 'state': before_state, 'date': yesterday},
                {**result, 'date': yesterday},
                actor,
                auto,
            )
        return result

    def _build_validated_row(self, body, prior, original, actor, auto, today):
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
        if not isinstance(date, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date):
            raise ValueError('invalid record')
        if state not in ('active', 'completed', 'paused', 'cancelled') or (state == 'cancelled' and kind != 'event'):
            raise ValueError('invalid record')
        if (not isinstance(remind, bool) or type(remind_before) is not int
                or remind_before not in (0, 15, 30) or (remind and (kind != 'event' or not time))):
            raise ValueError('invalid record')

        try:
            calendar_date.fromisoformat(date)
        except ValueError:
            raise ValueError('invalid record date') from None
        if repeat == 'weekly' and state == 'completed' and not weekly_due(date, today):
            raise ValueError('This weekly to-do is not scheduled for today.')

        stamp = now()
        schedule_fields = {'date': date, 'time': time, 'remind': remind, 'remind_before': remind_before}
        schedule_changed = not prior or any(prior.get(k) != v for k, v in schedule_fields.items())
        if schedule_changed and remind and state == 'active':
            created = datetime.fromisoformat(stamp)
            starts = datetime.fromisoformat(date + 'T' + time).replace(tzinfo=created.tzinfo)
            if starts - timedelta(minutes=remind_before) < created:
                if starts > created:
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
            'auto_recorded': prior.get('auto_recorded', False) if prior else bool(auto),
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

    def _persist_record_write(self, rows, document, original, prior, row, body, actor, undo_id, checks):
        """Persist a validated record write, undo receipt, and recurring check log inside the store lock."""
        stamp = row['updated_at']
        repeat = row['repeat']
        state = row['state']
        # A lost log line from the record's last day is written before the record moves on: if that fails too,
        # nothing is saved, so the next attempt still sees how that day ended and tries again.
        if original and original.get('repeat') in ('daily', 'weekly'):
            self._catch_up_last_day(original, stamp[:10], checks)
        if prior:
            rows[rows.index(original)] = row
        else:
            rows.append(row)
        if undo_id is not None:
            # A missing receipt must never leave behind a calendar change.
            self.store.append(
                f'{self.path.parent.name}/calendar-agreements.jsonl',
                {'at': stamp, 'undo_id': undo_id, 'before': original, 'after': row},
            )
        self._save(rows, document)
        # The log is compared with what it already says for today, not only with the record's previous state:
        # a tick saved while the log could not be written is caught up on the next save, and a note that just
        # became daily gets its first line. Repeating the same save adds nothing.
        checked = checks['days'].get(stamp[:10], {}).get(row['id'], {})
        reopen_weekly = (
            repeat == 'weekly' and body.get('state') == 'active'
            and prior and prior.get('state') == 'completed'
        )
        if repeat in ('daily', 'weekly') and (
            checked.get('state', 'unchecked') != _check_state(state)
            or ('state' in body and checked.get('followup'))
            or reopen_weekly
        ):
            self._log_check(row, state, actor, stamp)

    def _notify_record_change(self, prior, row, actor, auto):
        if (actor == 'character' and not auto and prior and prior.get('created_by') == 'user'
                and callable(self.on_lan_record_changed)
                and any(prior.get(k) != row.get(k) for k in ('title', 'content', 'date', 'time', 'state', 'kind', 'repeat'))):
            try:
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
            seen = {
                (entry['id'], entry['schedule_revision'])
                for entry in _iter_jsonl(self.reminders_path)
                if entry.get('status') == 'processed' and entry.get('id') and entry.get('schedule_revision')
            }
            for row in self.read():
                if row.get('kind') != 'event' or row.get('state') != 'active' or not row.get('remind') or not row.get('time'):
                    continue
                revision = row.get('updated_at')
                schedule_revision = row.get('reminder_revision', revision)
                if (row['id'], schedule_revision) in seen:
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
                _append_jsonl(self.reminders_path, event)
                return event
        return None

    def missed_reminders(self):
        return {
            (entry.get('id'), entry.get('revision')): entry.get('time')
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
        _append_jsonl(self.reminders_path, {**event, 'status': 'processed'})

    def claim_daily_reminder(self, at=None):
        return self._claim_daily(self.daily_reminder_path, at or datetime.fromisoformat(now()), 30)

    def fail_daily_reminder(self, day):
        with self.store.mutex:
            _append_jsonl(self.daily_reminder_path, {'day': day, 'failed': True, 'at': now()})

    def claim_daily_hint(self):
        event = self._claim_daily(self.daily_hint_path, datetime.fromisoformat(now()), 50)
        if event:
            from veil import prompts
            return f"{event['day']} 的每日待办还有 " + ', '.join(event['pending']) + '。' + prompts.text('life.daily_hint.delivery')

    def pending_daily(self, day, ids=None):
        rows = self.read()
        checks = self.daily_checks(rows)['days'].get(day, {})
        return [
            r for r in rows
            if r.get('kind') == 'note' and r.get('repeat') == 'daily'
            and (ids is None or r['id'] in ids) and r.get('state') != 'paused'
            and r.get('created_at', '')[:10] <= day and checks.get(r['id'], {}).get('state') != 'completed'
        ]

    def _claim_daily(self, path, current, start_minute):
        if not (current.hour < 6 or (current.hour == 23 and current.minute >= start_minute)):
            return None
        day = (current.date() - timedelta(days=current.hour < 6)).isoformat()
        with self.store.mutex:
            # Never run a second paid wake. A failed wake can still leave one hint in ordinary chat.
            if any(self._daily_claims(path, day)):
                return None
            if path == self.daily_hint_path:
                attempts = list(self._daily_claims(self.daily_reminder_path, day))
                if attempts and not attempts[-1].get('failed'):
                    return None
            pending = self.pending_daily(day)
            if not pending:
                return None
            event = {
                'day': day,
                'pending': [r['title'] for r in pending],
                'ids': [r['id'] for r in pending],
                'at': current.isoformat(),
            }
            row = event if path == self.daily_reminder_path else {k: event[k] for k in ('day', 'ids', 'at')}
            _append_jsonl(path, row)
            return event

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

    def _catch_up_last_day(self, original, today, checks):
        """The record as last saved is how that day ended. If that day is already over and its log line was
        lost (the save went through but the log could not be written), write it in for that day, with the
        time it really happened, so a tick from yesterday is not missing from yesterday nor moved to today."""
        day = str(original.get('updated_at') or '')[:10]
        started = checks['started']
        if not day or day >= today or not started or day < started:
            return
        done = original.get('state') == 'completed' and str(original.get('completed_at') or '')[:10] == day
        expected = _check_state('completed' if done else 'active')
        if checks['days'].get(day, {}).get(original['id'], {}).get('state', 'unchecked') != expected:
            self._log_check(
                original, 'completed' if done else 'active', original.get('updated_by'),
                original['completed_at'] if done else original['updated_at'],
            )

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

    def daily_checks(self, rows=None, *, record_id=None):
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

    def _followup(self, args):
        with self.store.mutex:
            key, status = args.get('id'), args.get('followup_status')
            row = next((r for r in self.read() if r.get('id') == key), None)
            if not row or row.get('kind') != 'note' or row.get('repeat') != 'weekly' or row.get('state') == 'paused':
                raise ValueError('followup requires an active weekly note')
            current = datetime.fromisoformat(now())
            today = current.date().isoformat()
            occurrence = weekly_occurrence(row['date'], today)
            day = args.get('date') or occurrence
            if not occurrence or day != occurrence:
                raise ValueError('followup requires a weekly occurrence due today or yesterday')
            if status in ('completed', 'active'):
                result = self.write({'id': key, 'state': status, 'occurrence_day': day}, 'character')
                return result, row['title']
            if status not in ('reminded', 'snoozed', 'cancelled'):
                raise ValueError('invalid weekly followup status')
            checked = self.daily_checks([row])['days'].get(day, {}).get(key, {})
            if checked.get('state') == 'completed' or effective(row, day).get('state') == 'completed':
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
            self._log_check(row, 'active', 'character', current.isoformat(), day=day,
                            followup=status, snoozed_until=until)
            return {'id': key, 'day': day, 'status': status, 'snoozed_until': until}, row['title']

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

        saved = self.read()
        if kind == 'sticky':
            notes = [
                {key: row[key] for key in ('id', 'date', 'content')} | {'replies': self.visible_sticky_replies(row)}
                for row in saved if row.get('kind') == 'sticky'
            ]
            return notes, 'sticky notes'

        current = datetime.fromisoformat(now())
        today = current.date().isoformat()
        rows = [effective(row, today) for row in saved
                if row.get('kind') not in ('diary', 'sticky') and (not kind or row.get('kind') == kind)]
        state = args.get('state', 'active' if kind == 'deadline' else None)
        if state is not None:
            rows = [r for r in rows if r.get('state') == state]
        if 'id' in args:
            rows = [r for r in rows if r['id'] == args['id']]
        if kind == 'deadline':
            return [
                {**{key: row[key] for key in ('id', 'title', 'content', 'date', 'state')},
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
                events = [_event_summary(r, details=ranged) for r in events[:200]]
            return events, 'life records'

        weekly = [row for row in rows if row.get('repeat') == 'weekly']
        if weekly:
            checks = self.daily_checks(saved)['days']
            for row in weekly:
                day = weekly_occurrence(row['date'], today)
                if day and (entry := checks.get(day, {}).get(row['id'])):
                    row['occurrence'] = {'day': day, **current_weekly_check(entry, current)}
        visible, _ = fold_completed(rows)
        if not kind and 'id' not in args:
            # Don't let the event archive evict standing tasks or reverse their order.
            current = [_event_summary(r) for r in visible if r['kind'] == 'event' and r['date'] == today]
            other = [r for r in visible if r['kind'] != 'event']
            events = [_event_summary(r) for r in reversed(visible) if r['kind'] == 'event' and r['date'] != today]
            return (current + other + events)[:100], 'life records'
        return visible[-100:], 'life records'

    def invoke(self, args):
        try:
            if not isinstance(args, dict):
                raise ValueError('invalid arguments')
            action = args.get('action')
            key = args.get('id')
            if args.get('kind') == 'care':
                from veil.life.life_care import manage
                result = manage(self.path.parent, args, datetime.fromisoformat(now()))
                return json.dumps(result, ensure_ascii=False), '成功', '睡眠约定'
            if action == 'list':
                result, summary = self._list_records(args)
            elif action == 'followup':
                result, summary = self._followup(args)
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
                self.delete(key, 'character')
                return 'Deleted.', '成功', 'life record'
            elif action in ('create', 'update'):
                if action == 'create' and key:
                    raise ValueError('create cannot set id')
                if action == 'update' and not key:
                    raise ValueError('update requires id')
                excluded = ('action', 'emoji', 'date_from', 'date_to', 'followup_status', 'snoozed_until')
                body = {k: v for k, v in args.items() if k not in excluded}
                result = self.write(body, 'character')
                summary = result['title']
            else:
                raise ValueError('invalid action')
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
        rows = [effective(row) for row in stored if row.get('kind') != 'diary']
        missed, checks, moods = records.missed_reminders(), records.daily_checks(stored), records.moods()
        auto_record, periods = records.auto_record_enabled(), document.get('periods', [])
    rows = [{**row, 'reminder_missed': missed[(row.get('id'), row.get('updated_at'))]}
            if (row.get('id'), row.get('updated_at')) in missed else row for row in rows]
    task = chat.long_tasks.read()
    if task:
        rows.append(_desktop_active_task(task, read_only=True))
    for old in chat.long_tasks.history():
        if task and old['task_id'] == task['task_id']:
            continue
        status = old.get('status', 'completed')
        row = _desktop_active_task(old, read_only=True)
        row['archived'] = True
        if status == 'completed':
            row['completed_at'] = row['updated_at']
        rows.append(row)
    rows, folded = fold_completed(rows)
    return {'records': rows, 'folded': folded, 'auto_record_enabled': auto_record,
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
    if 'auto_record' in body or 'undo_auto' in body:
        setting = 'auto_record' in body
        try:
            if len(body) != 1:
                raise ValueError('invalid calendar setting' if setting else 'invalid undo request')
            if setting:
                chat.life_records.set_auto_record_enabled(body['auto_record'])
                return 200, {'auto_record_enabled': body['auto_record']}
            return 200, {'ok': True, 'record': chat.life_records.undo_auto(body['undo_auto'])}
        except (OSError, ValueError) as exc:
            return (400 if setting else 409), {'error': str(exc)}

    if 'find' in body:
        key = body['find']
        if len(body) != 1 or not isinstance(key, str) or not key:
            return 400, {'error': 'invalid lookup'}
        try:
            if key.startswith('long-task:'):
                task = chat.long_tasks.desktop_detail(key.removeprefix('long-task:'))
                return 200, {'found': bool(task), 'record': _desktop_active_task(task, read_only=True) if task else None}
            row = next((r for r in chat.life_records.read() if isinstance(r, dict)
                        and r.get('id') == key and r.get('kind') != 'diary'), None)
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
