"""Per-character SQLite transactions shared by the calendar and its delivery receipts."""
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

SCHEMA_VERSION = 3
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
    return json.loads(found[0]) if found else None


def save_check(db, entry):
    body = dict(entry)
    day, key = body.pop('day'), body.pop('id')
    db.execute('INSERT OR REPLACE INTO checks VALUES (?,?,?)', (day, key, json.dumps(body, ensure_ascii=False)))


def save_reminder(db, event):
    missed = event.get('time') if event.get('outcome') == 'missed' and event['status'] == 'processed' else None
    db.execute('INSERT OR REPLACE INTO reminders VALUES (?,?,?,?)',
               (event['id'], event['schedule_revision'], event['status'], missed))


def save_undo(db, token, before, after, at):
    stamp = datetime.fromisoformat(at).timestamp()
    db.execute('DELETE FROM undo WHERE expires < ?', (stamp,))
    db.execute('INSERT INTO undo VALUES (?,?,?,?,?)',
               (token, stamp + 86400, after['id'], after['revision'], json.dumps(before, ensure_ascii=False)))


class CalendarDB:
    def __init__(self, store, character_id):
        self.store = store
        self.path = Path(store.root) / character_id / 'calendar.sqlite3'
        self.revision = 0
        self._active = None

    @contextmanager
    def transaction(self, *, read=False):
        with self.store.mutex:
            if self._active is not None:
                yield self._active
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with closing(sqlite3.connect(self.path)) as db, db:
                    ready = read and db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
                    db.execute('BEGIN' if ready else 'BEGIN IMMEDIATE')
                    version = db.execute('PRAGMA user_version').fetchone()[0]
                    if version > SCHEMA_VERSION or version < 0:
                        raise ValueError('Unsupported calendar database version')
                    if not version:
                        for sql in SCHEMA.strip().split(';'):
                            if sql.strip():
                                db.execute(sql)
                    if version < SCHEMA_VERSION:
                        from veil.life.calendar_import import migrate_calendar
                        migrate_calendar(self.path.parent, db, version)
                        db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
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
        with self.transaction(read=True) as db:
            return [json.loads(body) for body, in db.execute(sql)]

    def history_page(self, key, limit, offset):
        if not isinstance(key, str):
            raise ValueError('Provide a record id.')
        with self.transaction(read=True) as db:
            found = db.execute("""
                SELECT json_array_length(body,'$.history') FROM records
                WHERE id=? AND body->>'kind'!='sticky'
            """, (key,)).fetchone()
            if not found:
                raise ValueError('Provide a record id.')
            page = db.execute("""
                SELECT h.value FROM records r, json_each(r.body,'$.history') h
                WHERE r.id=? ORDER BY h.key DESC LIMIT ? OFFSET ?
            """, (key, limit, offset))
            return [json.loads(value) for value, in page], found[0] or 0

    def record_page(self, *, key, kind, state, start, end, today, limit, offset):
        filters = ["body->>'kind' = :kind" if kind else "body->>'kind' != 'sticky'"]
        params = dict(key=key, kind=kind, state=state, start=start, end=end, today=today, limit=limit, offset=offset)
        if key is not None:
            filters.append('id = :key')
        if start:
            filters.append("body->>'date' >= :start")
        if end:
            filters.append("body->>'date' <= :end")
        if state is not None and kind != 'sticky':
            # A repeating note's saved state may describe yesterday. Filter before paging.
            filters.append("""CASE WHEN body->>'repeat' IN ('daily','weekly') AND body->>'state'!='paused'
                THEN CASE WHEN EXISTS (SELECT 1 FROM checks c WHERE c.day=:today AND c.id=records.id
                                       AND c.body->>'state'='completed') THEN 'completed' ELSE 'active' END
                ELSE body->>'state' END = :state""")
        order = 'rowid'
        if kind == 'deadline':
            order = "body->>'date', rowid"
        elif kind == 'event':
            stamp = "body->>'date' || coalesce(nullif(body->>'time',''),'99:99')"
            if start or end:
                order = f"{stamp}, rowid"
            else:
                order = f"""CASE WHEN body->>'date'>=:today THEN {stamp} END ASC NULLS LAST,
                            {stamp} DESC, CASE WHEN body->>'date'>=:today THEN rowid ELSE -rowid END"""
        elif not kind:
            # Today's appointments, then standing tasks, then newest archived appointments.
            order = """CASE WHEN body->>'kind'!='event' THEN 1 WHEN body->>'date'=:today THEN 0 ELSE 2 END,
                       CASE WHEN body->>'kind'='event' AND body->>'date'!=:today THEN -rowid ELSE rowid END"""
        source = ' FROM records WHERE ' + ' AND '.join(filters)
        with self.transaction(read=True) as db:
            total = db.execute('SELECT count(*)' + source, params).fetchone()[0]
            sql = "SELECT json_remove(body,'$.history')" + source + f' ORDER BY {order} LIMIT :limit OFFSET :offset'
            return [json.loads(body) for body, in db.execute(sql, params)], total

    def daily_candidates(self, day, ids, *, allow_self_check):
        with self.transaction(read=True) as db:
            rows = db.execute("""
                SELECT json_remove(r.body,'$.history') FROM records r
                LEFT JOIN checks c ON c.day=:day AND c.id=r.id
                WHERE r.body->>'repeat'='daily' AND r.body->>'state'!='paused'
                  AND (:ids IS NULL OR r.id IN (SELECT value FROM json_each(:ids)))
                  AND (c.body->>'state' IS NOT 'completed' OR (:allow AND c.body->>'by'='character'))
                ORDER BY r.rowid
            """, dict(day=day, ids=json.dumps(list(ids)) if ids is not None else None, allow=allow_self_check))
            return [json.loads(body) for body, in rows]

    def desktop_rows(self):
        with self.transaction(read=True) as db:
            total = db.execute('SELECT count(*) FROM records').fetchone()[0]
            visible = db.execute("""
                SELECT json_remove(body,'$.history'), json_array_length(body,'$.history')
                FROM records WHERE id NOT IN (
                    SELECT id FROM records WHERE body->>'kind'='note' AND body->>'state'='completed'
                      AND body->>'repeat'='none'
                    ORDER BY body->>'completed_at' DESC, rowid LIMIT -1 OFFSET 30
                ) ORDER BY rowid
            """)
            rows = []
            for body, count in visible:
                row = json.loads(body)
                if count:
                    row['history_count'] = count
                rows.append(row)
            return rows, total - len(rows)

    def periods(self, limit=-1, offset=0):
        with self.transaction(read=True) as db:
            rows = db.execute('SELECT start,end FROM periods ORDER BY start LIMIT ? OFFSET ?', (limit, offset))
            return [dict(start=start, end=end) for start, end in rows]

    def missed_reminders(self):
        with self.transaction(read=True) as db:
            return {(key, schedule): missed for key, schedule, missed in db.execute(
                'SELECT id,schedule,missed FROM reminders WHERE missed IS NOT NULL')}

    def finish_daily_reminder(self, day, *, failed, hint=False):
        with self.transaction() as db:
            db.execute('INSERT OR REPLACE INTO daily VALUES (?,?,?)',
                       (day, 'hint' if hint else 'wake', json.dumps({'failed': failed})))

    def daily_checks(self, *, record_id=None, since=None):
        with self.transaction(read=True) as db:
            started = db.execute('SELECT start FROM tracking').fetchone()
            sql = 'SELECT day,id,body FROM checks WHERE day>=?'
            params = [since or '']
            if record_id is not None:
                sql += ' AND id=?'
                params.append(record_id)
            days = {}
            for day, key, body in db.execute(sql, params):
                days.setdefault(day, {})[key] = json.loads(body)
            return {'started': started and started[0], 'days': days}

    def moods(self, day=None):
        with self.transaction(read=True) as db:
            sql = 'SELECT day,body FROM moods'
            rows = db.execute(sql) if day is None else db.execute(sql + ' WHERE day=?', (day,))
            return {date: json.loads(body) for date, body in rows}

    def _write_mood(self, day, person, emoji, stamp):
        with self.transaction() as db:
            found = db.execute('SELECT body FROM moods WHERE day=?', (day,)).fetchone()
            slot = json.loads(found[0]) if found else {}
            if emoji:
                slot[person] = {'emoji': emoji, 'at': stamp}
            else:
                slot.pop(person, None)
            if slot:
                db.execute('INSERT OR REPLACE INTO moods VALUES (?,?)', (day, json.dumps(slot)))
            else:
                db.execute('DELETE FROM moods WHERE day=?', (day,))
            return slot

    def _undo(self, undo_id, stamp):
        with self.transaction() as db:
            entry = db.execute('SELECT id,revision,previous FROM undo WHERE token=? AND expires>=?',
                               (undo_id, stamp)).fetchone()
            if not entry:
                raise ValueError('undo expired')
            key, revision, previous = entry
            current = record(db, key)
            if not current or current['revision'] != revision:
                raise ValueError('record changed since automatic update')
            before = json.loads(previous)
            if before:
                before['revision'] = revision + 1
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
        LEFT JOIN reminders AS m ON m.id=r.id AND m.schedule=json_extract(r.body,'$.reminder_revision')
        WHERE json_extract(r.body,'$.remind') = 1 AND json_extract(r.body,'$.state') = 'active'
          AND json_extract(r.body,'$.date') <= ? AND m.status IS NOT 'processed'
        ORDER BY json_extract(r.body,'$.date'), r.rowid
    """, (through,))
    for body, status in candidates:
        yield json.loads(body), status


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
