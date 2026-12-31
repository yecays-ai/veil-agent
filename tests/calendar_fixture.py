"""Calendar storage assertions for isolated fixtures."""
from veil.life.calendar_db import record


def stored_records(calendar):
    with calendar.transaction(read=True) as db:
        return [record(db, key, history=True) for key, in db.execute("SELECT id FROM records ORDER BY rowid")]
