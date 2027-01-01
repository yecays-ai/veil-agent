"""Calendar storage assertions for isolated fixtures."""
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from veil.life.calendar_db import record
from veil.life.life_records import LifeRecords


@contextmanager
def temporary_calendar(role):
    with tempfile.TemporaryDirectory() as directory:
        store = SimpleNamespace(root=Path(directory), mutex=threading.RLock())
        yield LifeRecords(store, role)


def stored_records(calendar):
    with calendar.transaction(read=True) as db:
        return [record(db, key, history=True) for key, in db.execute("SELECT id FROM records ORDER BY rowid")]
