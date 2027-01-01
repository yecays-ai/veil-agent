"""Per-character SQLite transactions shared by the calendar and its delivery receipts."""
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

SCHEMA_VERSION = 5
HISTORY_LIMIT = 50
SCHEMA = """
CREATE TABLE checks(day TEXT, id TEXT, body TEXT NOT NULL, PRIMARY KEY(day,id));
CREATE INDEX by_record ON checks(id,day);
CREATE TABLE periods(start TEXT PRIMARY KEY, end TEXT);
CREATE TABLE moods(day TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE reminders(id TEXT, schedule TEXT, status TEXT, missed TEXT, PRIMARY KEY(id,schedule));
CREATE TABLE daily(day TEXT, kind TEXT, body TEXT NOT NULL, PRIMARY KEY(day,kind));
CREATE TABLE undo(token TEXT PRIMARY KEY, expires REAL, id TEXT, revision INTEGER, previous TEXT, previous_check TEXT);
CREATE TABLE deleted(body TEXT NOT NULL);
CREATE TABLE tracking(start TEXT NOT NULL);
"""


RECORD_SCHEMA = """
CREATE TABLE records(
    id TEXT PRIMARY KEY NOT NULL, body TEXT NOT NULL,
    kind TEXT AS (body->>'kind') STORED,
    day TEXT AS (body->>'date') STORED,
    slot TEXT AS (coalesce(nullif(body->>'time',''),'99:99')) STORED,
    state TEXT AS (body->>'state') STORED,
    repeat TEXT AS (body->>'repeat') STORED
);
CREATE INDEX calendar_date ON records(kind,day,slot);
CREATE INDEX active_reminders ON records(day) WHERE body->>'remind'=1 AND state='active';
CREATE TABLE edits(seq INTEGER PRIMARY KEY, id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE, body TEXT NOT NULL);
CREATE INDEX edit_order ON edits(id,seq);
"""


def create_schema(db):
    for sql in (SCHEMA + RECORD_SCHEMA).split(';'):
        if sql.strip():
            db.execute(sql)


def effective_state(repeat, state, checked):
    if repeat in ('daily', 'weekly') and state != 'paused':
        return 'completed' if checked == 'completed' else 'active'
    return state


def save_record(db, row):
    body = row.copy()
    history = body.pop('history', None)
    db.execute('INSERT INTO records(id,body) VALUES (?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body',
               (row['id'], json.dumps(body, ensure_ascii=False)))
    if history is not None:
        db.execute('DELETE FROM edits WHERE id=?', (row['id'],))
        db.executemany('INSERT INTO edits(id,body) VALUES (?,?)',
                       ((row['id'], json.dumps(entry, ensure_ascii=False)) for entry in history))


def append_edit(db, original):
    entry = {k: original.get(k) for k in ('title', 'content', 'date', 'time', 'state')}
    entry.update(at=original['updated_at'], by=original['updated_by'])
    key = original['id']
    db.execute('INSERT INTO edits(id,body) VALUES (?,?)', (key, json.dumps(entry, ensure_ascii=False)))
    # Keep one extra predecessor so undo at the 50-entry boundary is lossless.
    db.execute('''DELETE FROM edits WHERE id=? AND seq <= (
        SELECT seq FROM edits WHERE id=? ORDER BY seq DESC LIMIT 1 OFFSET ?
    )''', (key, key, HISTORY_LIMIT + 1))


def edit_history(db, key):
    rows = db.execute('SELECT body FROM edits WHERE id=? ORDER BY seq DESC LIMIT ?', (key, HISTORY_LIMIT))
    return list(reversed([json.loads(body) for body, in rows]))


def record(db, key, *, history=False):
    if not isinstance(key, str):
        raise ValueError('invalid record id')
    found = db.execute('SELECT body FROM records WHERE id=?', (key,)).fetchone()
    if not found:
        return None
    row = json.loads(found[0])
    if history:
        row['history'] = edit_history(db, key)
    return row


def save_check(db, entry):
    body = dict(entry)
    day, key = body.pop('day'), body.pop('id')
    db.execute('INSERT OR REPLACE INTO checks VALUES (?,?,?)', (day, key, json.dumps(body, ensure_ascii=False)))


def save_reminder(db, event):
    missed = event.get('time') if event.get('outcome') == 'missed' and event['status'] == 'processed' else None
    db.execute('INSERT OR REPLACE INTO reminders VALUES (?,?,?,?)',
               (event['id'], event['schedule_revision'], event['status'], missed))


def save_undo(db, token, before, after, at, *, check=None):
    stamp = datetime.fromisoformat(at).timestamp()
    db.execute('DELETE FROM undo WHERE expires < ?', (stamp,))
    db.execute('INSERT INTO undo VALUES (?,?,?,?,?,?)',
               (token, stamp + 86400, after['id'], after['revision'],
                json.dumps(before, ensure_ascii=False), json.dumps(check, ensure_ascii=False)))


LEGACY_FILES = (
    'life-records.json', 'life-moods.json', 'life-daily-checks.jsonl',
    'calendar-reminders.jsonl', 'calendar-daily-reminders.jsonl', 'calendar-daily-hints.jsonl',
    'calendar-agreements.jsonl', 'life-records-deleted.jsonl', 'calendar-settings.json',
)


class LegacyCalendarError(ValueError):
    """Safe to display without exposing a role path or record content."""


def _calendar_exists(path):
    if path.exists() and path.stat().st_size:
        return True
    if any((path.parent / name).exists() for name in LEGACY_FILES):
        raise LegacyCalendarError('检测到旧日历，原件已保留。请先用 865e063b 在隔离副本上转换为 SQLite v5。')
    return False


def _has_schema(db, existing):
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version == SCHEMA_VERSION:
        return True
    if version:
        raise ValueError('Unsupported calendar database version')
    if existing:
        # Some SQLite builds accept a truncated file as an empty database.
        raise OSError('Unrecognized calendar database; original retained')
    return False


def _calendar_columns(db):
    # table_xinfo includes stored generated columns used by calendar queries.
    return set(db.execute(
        "SELECT t.name, c.name FROM sqlite_schema AS t "
        "JOIN pragma_table_xinfo(t.name) AS c WHERE t.type = 'table'"))


def check_calendar_restore(path):
    if not _calendar_exists(path) and not path.exists():
        return
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        _has_schema(db, existing=True)
        if db.execute('PRAGMA quick_check').fetchone() != ('ok',):
            raise ValueError('Calendar database integrity check failed')
        with closing(sqlite3.connect(':memory:')) as expected:
            create_schema(expected)
            if not _calendar_columns(expected) <= _calendar_columns(db):
                raise ValueError('Calendar database is missing required tables or columns')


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
                existing = _calendar_exists(self.path)
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute('PRAGMA foreign_keys=ON')
                    db.create_function('effective_state', 3, effective_state, deterministic=True)
                    db.execute('BEGIN' if read and existing else 'BEGIN IMMEDIATE')
                    if not _has_schema(db, existing):
                        create_schema(db)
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

    def context_rows(self, today, through):
        with self.transaction(read=True) as db:
            return [json.loads(body) for body, in db.execute("""
                SELECT body FROM records WHERE kind IN ('note','plan')
                    OR (kind='event' AND state!='cancelled' AND (day BETWEEN ? AND ? OR repeat!='none'))
                ORDER BY rowid
            """, (today, through))]

    def history_page(self, key, limit, offset):
        if not isinstance(key, str):
            raise ValueError('Provide a record id.')
        with self.transaction(read=True) as db:
            found = db.execute("""
                SELECT (SELECT count(*) FROM edits WHERE id=records.id)
                FROM records WHERE id=? AND kind!='sticky'
            """, (key,)).fetchone()
            if not found:
                raise ValueError('Provide a record id.')
            total = min(found[0], HISTORY_LIMIT)
            page = db.execute('SELECT body FROM edits WHERE id=? ORDER BY seq DESC LIMIT ? OFFSET ?',
                              (key, max(0, min(limit, total - offset)), offset))
            return [json.loads(body) for body, in page], total

    def record_page(self, *, key, kind, state, start, end, today, limit, offset):
        filters = ["kind = :kind" if kind else "kind != 'sticky'"]
        params = dict(key=key, kind=kind, state=state, start=start, end=end, today=today, limit=limit, offset=offset)
        if key is not None:
            filters.append('id = :key')
        if start:
            filters.append("day >= :start")
        if end:
            filters.append("day <= :end")
        if state is not None and kind != 'sticky':
            filters.append("""effective_state(CASE WHEN kind='note' THEN repeat END,state,
                (SELECT c.body->>'state' FROM checks c WHERE c.day=:today AND c.id=records.id)) = :state""")
        order = 'rowid'
        if kind == 'deadline':
            order = "day, rowid"
        elif kind == 'event':
            order = """CASE WHEN day>=:today THEN day END ASC NULLS LAST,
                       CASE WHEN day>=:today THEN slot END, day DESC, slot DESC,
                       CASE WHEN day>=:today THEN rowid ELSE -rowid END"""
        elif not kind:
            # Today's appointments, then standing tasks, then newest archived appointments.
            order = """CASE WHEN kind!='event' THEN 1 WHEN day=:today THEN 0 ELSE 2 END,
                       CASE WHEN kind='event' AND day!=:today THEN -rowid ELSE rowid END"""
        source = ' FROM records WHERE ' + ' AND '.join(filters)
        with self.transaction(read=True) as db:
            total = db.execute('SELECT count(*)' + source, params).fetchone()[0]
            sql = "SELECT body" + source + f' ORDER BY {order} LIMIT :limit OFFSET :offset'
            return [json.loads(body) for body, in db.execute(sql, params)], total

    def daily_candidates(self, day, ids, *, allow_self_check):
        with self.transaction(read=True) as db:
            rows = db.execute("""
                SELECT r.body FROM records r
                LEFT JOIN checks c ON c.day=:day AND c.id=r.id
                WHERE r.kind='note' AND r.repeat='daily' AND r.state!='paused'
                  AND r.day<=:day AND substr(r.body->>'created_at',1,10)<=:day
                  AND (:ids IS NULL OR r.id IN (SELECT value FROM json_each(:ids)))
                  AND (c.body->>'state' IS NOT 'completed' OR (:allow AND c.body->>'by'='character'))
                ORDER BY r.rowid
            """, dict(day=day, ids=json.dumps(list(ids)) if ids is not None else None, allow=allow_self_check))
            return [json.loads(body) for body, in rows]

    def desktop_rows(self):
        with self.transaction(read=True) as db:
            total = db.execute('SELECT count(*) FROM records').fetchone()[0]
            visible = db.execute("""
                SELECT body, (SELECT min(count(*),?) FROM edits WHERE id=records.id)
                FROM records WHERE id NOT IN (
                    SELECT id FROM records WHERE kind='note' AND state='completed'
                      AND repeat='none'
                    ORDER BY body->>'completed_at' DESC, rowid LIMIT -1 OFFSET 30
                ) ORDER BY rowid
            """, (HISTORY_LIMIT,))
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

    def missed_reminders(self, key=None):
        with self.transaction(read=True) as db:
            sql = 'SELECT id,schedule,missed FROM reminders WHERE missed IS NOT NULL'
            rows = db.execute(sql) if key is None else db.execute(sql + ' AND id=?', (key,))
            result = {}
            for rid, schedule, missed in rows:
                result.setdefault(rid, {})[schedule] = missed
            return result

    def finish_daily_reminder(self, day, *, failed, hint=False):
        with self.transaction() as db:
            db.execute('INSERT OR REPLACE INTO daily VALUES (?,?,?)',
                       (day, 'hint' if hint else 'wake', json.dumps({'failed': failed})))

    def daily_checks(self, *, record_id=None, since=None, through=None, extra=()):
        with self.transaction(read=True) as db:
            started = db.execute('SELECT start FROM tracking').fetchone()
            sql = 'SELECT day,id,body FROM checks WHERE (day BETWEEN ? AND ? OR day IN (SELECT value FROM json_each(?)))'
            params = [since or '', through or '9999-12-31', json.dumps(extra)]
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
            entry = db.execute('SELECT id,revision,previous,previous_check FROM undo WHERE token=? AND expires>=?',
                               (undo_id, stamp)).fetchone()
            if not entry:
                raise ValueError('undo expired')
            key, revision, previous, previous_check = entry
            current = record(db, key)
            if not current or current['revision'] != revision:
                raise ValueError('record changed since automatic update')
            before = json.loads(previous)
            if before:
                db.execute('DELETE FROM edits WHERE seq=(SELECT max(seq) FROM edits WHERE id=?)', (key,))
                before['revision'] = revision + 1
                save_record(db, before)
                before['history'] = edit_history(db, key)
            else:
                db.execute('DELETE FROM records WHERE id=?', (key,))
            if previous_check and (check := json.loads(previous_check)):
                day, body = check
                if body:
                    save_check(db, dict(day=day, id=key, **body))
                else:
                    db.execute('DELETE FROM checks WHERE id=? AND day=?', (key, day))
            db.execute('DELETE FROM undo WHERE token=?', (undo_id,))
            return before

    def _start_tracking(self, day):
        with self.transaction() as db:
            if not db.execute('SELECT 1 FROM tracking').fetchone():
                db.execute('INSERT INTO tracking VALUES (?)', (day,))


def reminder_candidates(db):
    candidates = db.execute("""
        SELECT r.body, m.status FROM records AS r
        LEFT JOIN reminders AS m ON m.id=r.id AND m.schedule=json_extract(r.body,'$.reminder_revision')
        WHERE ((r.body->>'remind'=1 AND r.state='active') OR
               (r.kind='event' AND r.repeat!='none' AND r.body->'exceptions' IS NOT NULL AND r.state!='cancelled'))
          AND m.status IS NOT 'processed'
        ORDER BY r.day, r.rowid
    """)
    for body, status in candidates:
        yield json.loads(body), status


def replace_period(db, previous, period):
    if previous is not None:
        db.execute('DELETE FROM periods WHERE start=?', (previous,))
    if period:
        db.execute('INSERT INTO periods VALUES (:start,:end)', period)


def archive_record(db, row, actor, stamp):
    deleted = dict(deleted_at=stamp, deleted_by=actor, record=dict(row, history=edit_history(db, row['id'])))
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
