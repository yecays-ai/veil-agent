"""One-time import. Source files stay untouched for recovery, never read by normal operations."""
import json
from datetime import datetime
from hashlib import sha256

from veil.core.agent_types import identity_fields
from veil.life.calendar_db import (
    record,
    save_check,
    save_record,
    save_reminder,
    save_undo,
)

SOURCES = ('life-records.json', 'life-moods.json', 'life-daily-checks.jsonl',
           'calendar-reminders.jsonl', 'calendar-daily-reminders.jsonl', 'calendar-daily-hints.jsonl',
           'calendar-agreements.jsonl', 'life-records-deleted.jsonl', 'calendar-settings.json')


def import_legacy(root, db):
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

    def entries(name):
        for line in sources.get(name, b'').splitlines():
            if line.strip():
                yield json.loads(line)

    try:
        doc = json.loads(sources['life-records.json']) if 'life-records.json' in sources else {'records': []}
        rows = doc['records']
        for row in rows:
            save_record(db, row)
        if db.execute('SELECT count(*) FROM records').fetchone()[0] != len(rows):
            raise ValueError('Duplicate calendar record')
        for period in doc.get('periods', []):
            db.execute('INSERT INTO periods VALUES (?,?)', (period['start'], period['end']))
        if 'life-moods.json' in sources:
            for day, slot in json.loads(sources['life-moods.json'])['days'].items():
                db.execute('INSERT INTO moods VALUES (?,?)', (day, json.dumps(slot)))
        for item in entries('life-records-deleted.jsonl'):
            db.execute('INSERT INTO deleted VALUES (?)', (json.dumps(item),))
        for event in entries('calendar-reminders.jsonl'):
            if event.get('status') in ('claimed', 'processed'):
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
                if record(db, after['id']) == identity_fields(after):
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
        raise ValueError('Calendar import failed. Original files and backup retained.') from exc
    if sources != {name: (root / name).read_bytes() for name in SOURCES if (root / name).exists()}:
        raise OSError('Calendar changed during import. Stop the old writer and retry.')
