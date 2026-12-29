"""P6-S2 atomic event bundle write regressions (and shared SQLite test helpers)."""

from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from veil.brain.storage import brain_authority
from veil.brain.storage import brain_events
from veil.brain.storage import brain_writer


def _init_db(db_path: Path) -> sqlite3.Connection:
    """Create a fresh brain.db with full schema."""
    brain_authority.initialize(str(db_path))
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=DELETE')
    brain_writer.ensure_schema(conn)
    brain_events.ensure_schema(conn)
    brain_writer.refresh_digest(conn)
    return conn


def _seed_memory(conn, memory_id='mem-test-001', body='Peter had a coffee with Lan'):
    """Insert a minimal memory row for testing."""
    record = {
        'id': memory_id,
        'body': body,
        'title': 'Test memory',
        'type': 'dynamic',
        'importance': 5,
        'pinned': False,
        'domain': [],
        'tags': [],
    }
    conn.execute('BEGIN IMMEDIATE')
    brain_writer.apply_create_memory(conn, record)
    conn.commit()
    brain_writer.refresh_digest(conn)
    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    return memory_id


def _seed_event(conn, event_id='evt-test-001', memory_id='mem-test-001', story='Initial story'):
    """Insert a minimal event row for testing."""
    brain_events.upsert_event(conn, {
        'event_id': event_id,
        'memory_id': memory_id,
        'story': story,
        'title': 'Test event',
        'status': 'open',
        'sources': [],
    })
    brain_writer.refresh_digest(conn)
    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    return event_id


def _count(conn, table):
    return conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]


class SqliteFixture(unittest.TestCase):
    role = 'test-role'

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        self.role_dir = self.root / self.role
        self.role_dir.mkdir()
        self.db_path = self.role_dir / 'brain.db'

    def _open(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        return closing(db)


class TestCommitEventBundle(SqliteFixture):
    def setUp(self):
        from types import SimpleNamespace
        from veil.brain.storage.brain_authority import BrainAuthority
        from veil.core.veil_agent import Store

        super().setUp()
        with closing(_init_db(self.db_path)) as db:
            _seed_memory(db, 'mem-bundle-001', 'Peter discussed architecture')
        self.authority = BrainAuthority(SimpleNamespace(id=self.role, memory={}), Store(self.root))

    def test_single_versions_row_after_bundle_commit(self):
        event = {'event_id': 'evt-bundle-001', 'memory_id': 'mem-bundle-001',
                 'title': 'Architecture discussion', 'status': 'open', 'sources': []}
        stage = {'stage_id': 'stg-bundle-001', 'event_id': event['event_id'], 'at': '2026-11-25T10:00:00+08:00',
                 'state': 'committed', 'text': 'First architecture discussion'}
        with self._open() as db:
            versions_before = _count(db, 'versions')
        self.authority.commit_event_bundle(event=event, stage=stage, title=event['title'],
                                           body='Peter discussed VEIL Brain architecture with Lan',
                                           operation_reason='test bundle')
        with self._open() as db:
            self.assertEqual(_count(db, 'versions') - versions_before, 1)
            self.assertIsNotNone(db.execute('SELECT * FROM events WHERE event_id=?', (event['event_id'],)).fetchone())
            self.assertIsNotNone(db.execute('SELECT * FROM event_stages WHERE stage_id=?', (stage['stage_id'],)).fetchone())

    def test_mid_transaction_crash_rollback(self):
        with self._open() as db:
            before = (_count(db, 'versions'), _count(db, 'events'))
        with patch.object(brain_events, 'upsert_event', side_effect=RuntimeError('simulated crash')):
            with self.assertRaises(RuntimeError):
                self.authority.commit_event_bundle(event={'event_id': 'evt-crash', 'memory_id': 'mem-bundle-001',
                                                          'sources': []},
                                                   body='Should not persist', operation_reason='crash test')
        with self._open() as db:
            self.assertEqual((_count(db, 'versions'), _count(db, 'events')), before)


if __name__ == '__main__':
    unittest.main()
