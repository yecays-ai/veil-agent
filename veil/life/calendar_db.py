"""Per-character SQLite transactions shared by the calendar and its delivery receipts."""
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from veil.core.agent_types import identity_fields, semantic_role

HISTORY_FIELDS = ('title', 'content', 'date', 'time', 'state')

SCHEMA = """
CREATE TABLE records(id TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE INDEX active_reminders ON records(json_extract(body,'$.date'))
    WHERE json_extract(body,'$.remind') = 1 AND json_extract(body,'$.state') = 'active';
CREATE TABLE checks(day TEXT, id TEXT, body TEXT NOT NULL, PRIMARY KEY(day,id));
CREATE INDEX by_record ON checks(id,day);
CREATE TABLE periods(start TEXT PRIMARY KEY, end TEXT);
CREATE TABLE moods(day TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE reminders(id TEXT, schedule TEXT, status TEXT, missed TEXT, PRIMARY KEY(id,schedule));
CREATE TABLE daily(day TEXT, kind TEXT, body TEXT NOT NULL, PRIMARY KEY(day,kind));
CREATE TABLE undo(token TEXT PRIMARY KEY, expires REAL, id TEXT, revision INTEGER, previous TEXT);
CREATE TABLE deleted(body TEXT NOT NULL);
CREATE TABLE tracking(start TEXT NOT NULL);
"""


def save_record(db, row):
    db.execute('INSERT INTO records VALUES (?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body',
               (row['id'], json.dumps(row, ensure_ascii=False)))


def record(db, key):
    if not isinstance(key, str):
        raise ValueError('invalid record id')
    found = db.execute('SELECT body FROM records WHERE id=?', (key,)).fetchone()
    return identity_fields(json.loads(found[0])) if found else None


def save_check(db, entry):
    body = dict(entry)
    day, key = body.pop('day'), body.pop('id')
    db.execute('INSERT OR REPLACE INTO checks VALUES (?,?,?)', (day, key, json.dumps(body, ensure_ascii=False)))


def save_reminder(db, event):
    missed = event.get('time') if event.get('outcome') == 'missed' and event['status'] == 'processed' else None
    db.execute('INSERT OR REPLACE INTO reminders VALUES (?,?,?,?)',
               (event['id'], event.get('schedule_revision') or event['revision'], event['status'], missed))


def save_undo(db, token, before, after, at):
    stamp = datetime.fromisoformat(at).timestamp()
    db.execute('DELETE FROM undo WHERE expires < ?', (stamp,))
    # The current row already contains the preceding history except for one evicted item.
    previous = None
    if before:
        previous = dict(before)
        history = previous.pop('history', [])
        if after.get('history', [])[:-1] != history[-49:]:
            previous['history'] = history
        if after.get('history'):
            for field in HISTORY_FIELDS:
                if after['history'][-1].get(field) == previous.get(field) and field in previous:
                    previous.pop(field)
        if len(history) == 50 and 'history' not in previous:
            previous['evicted'] = history[0]
    db.execute('INSERT INTO undo VALUES (?,?,?,?,?)',
               (token, stamp + 86400, after['id'], after.get('revision', 0), json.dumps(previous, ensure_ascii=False)))


class CalendarDB:
    def __init__(self, store, character_id):
        self.store = store
        self.path = Path(store.root) / character_id / 'calendar.sqlite3'
        self.revision = 0
        self._active = None

    @contextmanager
    def transaction(self):
        with self.store.mutex:
            if self._active is not None:
                yield self._active
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute('BEGIN IMMEDIATE')
                    version = db.execute('PRAGMA user_version').fetchone()[0]
                    if not version:
                        from veil.life.calendar_import import import_legacy
                        for sql in SCHEMA.strip().split(';'):
                            if sql.strip():
                                db.execute(sql)
                        import_legacy(self.path.parent, db)
                        db.execute('PRAGMA user_version=1')
                    elif version != 1:
                        raise ValueError('Unsupported calendar database version')
                    self._active = db
                    try:
                        yield db
                    finally:
                        self._active = None
                    changed = db.total_changes
                if changed:
                    self.revision += 1
            except sqlite3.Error as exc:
                raise OSError('Calendar database unavailable') from exc

    def read(self, *, history=True):
        sql = 'SELECT body FROM records ORDER BY rowid' if history else (
            "SELECT json_remove(body, '$.history') FROM records ORDER BY rowid")
        with self.transaction() as db:
            return [identity_fields(json.loads(body)) for body, in db.execute(sql)]

    def periods(self):
        with self.transaction() as db:
            return [dict(start=start, end=end) for start, end in db.execute('SELECT start,end FROM periods ORDER BY start')]

    def missed_reminders(self):
        with self.transaction() as db:
            return {(key, schedule): missed for key, schedule, missed in db.execute(
                'SELECT id,schedule,missed FROM reminders WHERE missed IS NOT NULL')}

    def finish_daily_reminder(self, day, *, failed, hint=False):
        with self.transaction() as db:
            db.execute('INSERT OR REPLACE INTO daily VALUES (?,?,?)',
                       (day, 'hint' if hint else 'wake', json.dumps({'failed': failed})))

    def daily_checks(self, *, record_id=None, since=None):
        with self.transaction() as db:
            started = db.execute('SELECT start FROM tracking').fetchone()
            sql = 'SELECT day,id,body FROM checks WHERE day>=?'
            params = [since or '']
            if record_id is not None:
                sql += ' AND id=?'
                params.append(record_id)
            days = {}
            for day, key, body in db.execute(sql, params):
                days.setdefault(day, {})[key] = identity_fields(json.loads(body))
            return {'started': started and started[0], 'days': days}

    def moods(self):
        with self.transaction() as db:
            return {day: {semantic_role(k): v for k, v in json.loads(body).items()}
                    for day, body in db.execute('SELECT day,body FROM moods')}

    def _write_mood(self, day, person, emoji, stamp):
        with self.transaction() as db:
            found = db.execute('SELECT body FROM moods WHERE day=?', (day,)).fetchone()
            people = json.loads(found[0]) if found else {}
            slot = {k: v for k, v in people.items() if semantic_role(k) != person}
            if emoji:
                slot[person] = {'emoji': emoji, 'at': stamp}
            if slot:
                db.execute('INSERT OR REPLACE INTO moods VALUES (?,?)', (day, json.dumps(slot)))
            else:
                db.execute('DELETE FROM moods WHERE day=?', (day,))
            return {semantic_role(k): v for k, v in slot.items()}

    def _undo(self, undo_id, stamp):
        with self.transaction() as db:
            entry = db.execute('SELECT id,revision,previous FROM undo WHERE token=? AND expires>=?',
                               (undo_id, stamp)).fetchone()
            if not entry:
                raise ValueError('undo expired')
            key, revision, previous = entry
            current = record(db, key)
            if not current or current.get('revision', 0) != revision:
                raise ValueError('record changed since automatic update')
            before = json.loads(previous)
            if before:
                history = before.pop('history', current.get('history', [])[:-1])
                if current.get('history'):
                    old = current['history'][-1]
                    for field in HISTORY_FIELDS:
                        if field in old:
                            before.setdefault(field, old[field])
                if 'evicted' in before:
                    history.insert(0, before.pop('evicted'))
                before.update(revision=revision + 1, history=history)
                save_record(db, before)
            else:
                db.execute('DELETE FROM records WHERE id=?', (key,))
            db.execute('DELETE FROM undo WHERE token=?', (undo_id,))
            return before

    def _start_tracking(self, day):
        with self.transaction() as db:
            if not db.execute('SELECT 1 FROM tracking').fetchone():
                db.execute('INSERT INTO tracking VALUES (?)', (day,))


def reminder_candidates(db, through):
    candidates = db.execute("""
        SELECT r.body, m.status FROM records AS r
        LEFT JOIN reminders AS m ON m.id=r.id AND m.schedule=coalesce(
            json_extract(r.body,'$.reminder_revision'),json_extract(r.body,'$.updated_at'))
        WHERE json_extract(r.body,'$.remind') = 1 AND json_extract(r.body,'$.state') = 'active'
          AND json_extract(r.body,'$.date') <= ? AND m.status IS NOT 'processed'
        ORDER BY json_extract(r.body,'$.date'), r.rowid
    """, (through,))
    for body, status in candidates:
        yield identity_fields(json.loads(body)), status


def replace_period(db, previous, period):
    if previous is not None:
        db.execute('DELETE FROM periods WHERE start=?', (previous,))
    if period:
        db.execute('INSERT INTO periods VALUES (:start,:end)', period)


def archive_record(db, row, actor, stamp):
    deleted = dict(deleted_at=stamp, deleted_by=actor, record=row)
    db.execute('INSERT INTO deleted VALUES (?)', (json.dumps(deleted, ensure_ascii=False),))
    db.execute('DELETE FROM undo WHERE id=?', (row['id'],))
    db.execute('DELETE FROM records WHERE id=?', (row['id'],))


def can_claim_day(db, day, kind):
    claims = {name: json.loads(body) for name, body in db.execute(
        'SELECT kind,body FROM daily WHERE day=?', (day,))}
    if kind in claims and (kind == 'wake' or not claims[kind].get('failed')):
        return False
    # A failed or interrupted paid wake can leave one hint in ordinary chat.
    if kind == 'hint' and 'wake' in claims:
        wake = claims['wake']
        if not (wake.get('failed') or wake.get('claimed')):
            return False
    return True


def mark_claimed(db, day, kind):
    db.execute('INSERT OR REPLACE INTO daily VALUES (?,?,?)', (day, kind, '{"claimed":true}'))
