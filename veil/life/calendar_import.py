"""One-time import. Source files stay untouched for recovery, never read by normal operations."""
import json
import logging
from datetime import datetime
from hashlib import sha256

from veil.core.agent_types import identity_fields, semantic_role
from veil.life.calendar_db import (
    create_schema,
    record,
    save_check,
    save_record,
    save_reminder,
    save_undo,
)

# Retired calendar-settings.json is backed up only.
SOURCES = ('life-records.json', 'life-moods.json', 'life-daily-checks.jsonl',
           'calendar-reminders.jsonl', 'calendar-daily-reminders.jsonl', 'calendar-daily-hints.jsonl',
           'calendar-agreements.jsonl', 'life-records-deleted.jsonl', 'calendar-settings.json')


def _normalize(row):
    row = identity_fields(row)
    row.setdefault('revision', 0)
    if type(row['revision']) is not int or row['revision'] < 0:
        raise ValueError('Invalid calendar revision')
    if not row.get('reminder_revision'):
        row['reminder_revision'] = row.get('updated_at')
    if not row['reminder_revision'] or not row.get('kind'):
        raise ValueError('Missing calendar kind or timestamp')
    row.setdefault('repeat', 'none')
    row.setdefault('remind', False)
    row.setdefault('remind_before', 0)
    row.pop('auto_recorded', None)
    if row['kind'] == 'sticky':
        replies = row.setdefault('replies', [])
        for index, reply in enumerate(replies):
            # Preserve the IDs already shown in chat, including withdrawn slots.
            if not reply.get('id'):
                reply['id'] = f'legacy-{index}'
        if len({r['id'] for r in replies}) != len(replies):
            raise ValueError('Duplicate sticky reply ID')
    return row


def migrate_calendar(root, db, version):
    if version:
        db.execute('DROP INDEX IF EXISTS active_reminders')
        db.execute('ALTER TABLE records RENAME TO old_records')
        create_schema(db, records_only=True)
        db.execute('INSERT INTO records(id,body) SELECT id,body FROM old_records ORDER BY rowid')
        db.execute('DROP TABLE old_records')
    else:
        _import_legacy(root, db)
    source = 'life-records.json'
    try:
        for key, body in db.execute('SELECT id,body FROM records').fetchall():
            row = json.loads(body)
            if row['kind'] == 'diary':
                db.execute('CREATE TABLE IF NOT EXISTS archived_diary(id TEXT PRIMARY KEY, body TEXT NOT NULL)')
                db.execute('INSERT INTO archived_diary VALUES (?,?)', (key, body))
                db.execute('DELETE FROM records WHERE id=?', (key,))
                db.execute('DELETE FROM undo WHERE id=?', (key,))
            else:
                row.setdefault('time', '')
                save_record(db, _normalize(row))
        source = 'calendar-agreements.jsonl'
        for token, key, revision, body in db.execute('SELECT token,id,revision,previous FROM undo').fetchall():
            previous = json.loads(body)
            if not previous:
                continue
            if version in (1, 2):
                # Pre-release SQLite snapshots omitted fields already in the following edit.
                current = record(db, key, history=True)
                if not current or current['revision'] != revision:
                    continue  # Stale receipts cannot be applied.
                history = current.get('history', [])
                if history:
                    for field in ('title', 'content', 'date', 'time', 'state'):
                        if field in history[-1]:
                            previous.setdefault(field, history[-1][field])
                previous.setdefault('history', history[:-1])
                if 'evicted' in previous:
                    previous['history'].insert(0, previous.pop('evicted'))
            previous.setdefault('time', '')
            db.execute('UPDATE undo SET previous=? WHERE token=?', (json.dumps(_normalize(previous)), token))
        source = 'life-moods.json'
        for day, body in db.execute('SELECT day,body FROM moods').fetchall():
            slots = json.loads(body)
            normalized = {semantic_role(k): v for k, v in slots.items()}
            if len(slots) != len(normalized):
                raise ValueError('Conflicting calendar mood owners')
            db.execute('UPDATE moods SET body=? WHERE day=?', (json.dumps(normalized), day))
        source = 'life-daily-checks.jsonl'
        for day, key, body in db.execute('SELECT day,id,body FROM checks').fetchall():
            entry = identity_fields(json.loads(body))
            db.execute('UPDATE checks SET body=? WHERE day=? AND id=?', (json.dumps(entry), day, key))
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        if version:
            source = f'SQLite v{version}'
        logging.error('Invalid calendar data in %s (%s)', source, type(exc).__name__)
        raise ValueError('Invalid calendar data. Original data retained.') from exc


def _import_legacy(root, db):
    sources = {name: (root / name).read_bytes() for name in SOURCES if (root / name).exists()}
    if not sources:
        return
    digest = sha256()
    for name, data in sources.items():
        digest.update(name.encode())
        digest.update(sha256(data).digest())
    backup = root / ('calendar-backup-' + digest.hexdigest()[:16])
    backup.mkdir(exist_ok=True)
    for name, data in sources.items():
        if not (backup / name).exists():
            (backup / name).write_bytes(data)
        if (backup / name).read_bytes() != data:
            raise OSError('Calendar backup verification failed')

    source = 'life-records.json'

    def entries(name):
        nonlocal source
        for number, line in enumerate(sources.get(name, b'').splitlines(), 1):
            source = f'{name} line {number}'
            if line.strip():
                yield json.loads(line)

    try:
        doc = json.loads(sources['life-records.json']) if 'life-records.json' in sources else {'records': []}
        rows = doc['records']
        for row in rows:
            db.execute('INSERT OR IGNORE INTO records(id,body) VALUES (?,?)', (row['id'], json.dumps(row, ensure_ascii=False)))
        if db.execute('SELECT count(*) FROM records').fetchone()[0] != len(rows):
            raise ValueError('Duplicate calendar record')
        for period in doc.get('periods', []):
            db.execute('INSERT INTO periods VALUES (?,?)', (period['start'], period['end']))
        if 'life-moods.json' in sources:
            source = 'life-moods.json'
            for day, slot in json.loads(sources[source])['days'].items():
                db.execute('INSERT INTO moods VALUES (?,?)', (day, json.dumps(slot)))
        for item in entries('life-records-deleted.jsonl'):
            db.execute('INSERT INTO deleted VALUES (?)', (json.dumps(item),))
        for event in entries('calendar-reminders.jsonl'):
            if event.get('status') in ('claimed', 'processed'):
                if not event.get('schedule_revision'):
                    event['schedule_revision'] = event['revision']
                save_reminder(db, event)
        for kind, name in [('wake', 'calendar-daily-reminders.jsonl'), ('hint', 'calendar-daily-hints.jsonl')]:
            for item in entries(name):
                db.execute('INSERT OR REPLACE INTO daily VALUES (?,?,?)',
                           (item['day'], kind, json.dumps({k: item[k] for k in ('claimed', 'failed') if k in item})))
        for item in entries('calendar-agreements.jsonl'):
            if 'undone' in item:
                db.execute('DELETE FROM undo WHERE token=?', (item['undone'],))
            elif item.get('undo_id') and item.get('after'):
                after = item['after']
                current = record(db, after['id'])
                if current and identity_fields(current) == identity_fields(after):
                    after.setdefault('revision', 0)
                    save_undo(db, item['undo_id'], item.get('before'), after, item['at'])
        db.execute('DELETE FROM undo WHERE expires < ?', (datetime.now().timestamp(),))
        started = None
        for item in entries('life-daily-checks.jsonl'):
            if 'started' in item:
                started = started or item['started']
            elif item.get('state') in ('completed', 'unchecked'):
                save_check(db, item)
        if started:
            db.execute('INSERT INTO tracking VALUES (?)', (started,))
        source = 'life-records.json'
        for row in rows:
            if row.get('repeat') not in ('daily', 'weekly'):
                continue
            # Reconstruct only missing facts from before the log or its last interrupted append.
            stamp = row.get('updated_at', '')
            day = stamp[:10]
            if started and day >= started:
                saved = db.execute('SELECT body FROM checks WHERE day=? AND id=?', (day, row['id'])).fetchone()
                prior = json.loads(saved[0]) if saved else {}
                done = row.get('state') == 'completed' and str(row.get('completed_at') or '')[:10] == day
                state = 'completed' if done else 'unchecked'
                if (prior.get('at') or '') < stamp and prior.get('state', 'unchecked') != state:
                    save_check(db, dict(day=day, id=row['id'], state=state, title=row['title'],
                                        at=row['completed_at'] if done else stamp, by=row.get('updated_by')))
            for v in [*row.get('history', []), dict(at=row.get('completed_at') or stamp,
                                                   by=row.get('updated_by'), state=row.get('state'))]:
                at = v.get('at') or ''
                day = at[:10]
                if not day or v.get('state') != 'completed' or (started and day >= started):
                    continue
                entry = dict(at=at, by=v.get('by'), state='completed', title=row['title'], reconstructed=True)
                db.execute('INSERT OR IGNORE INTO checks VALUES (?,?,?)', (day, row['id'], json.dumps(entry)))
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        message = f'Calendar import failed at {source}. Original files and backup retained.'
        logging.error(message)
        raise ValueError(message) from exc
    if sources != {name: (root / name).read_bytes() for name in SOURCES if (root / name).exists()}:
        raise OSError('Calendar changed during import. Stop the old writer and retry.')
