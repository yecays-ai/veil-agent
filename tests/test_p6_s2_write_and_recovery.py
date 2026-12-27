"""P6-S2 write, evidence and recovery regressions."""

import json
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.p6_s2_recover_history import audit_failures, audit_recovery, recover_slice
sys.path.insert(0, str(Path(__file__).resolve().parent))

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
        'status': 'active',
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
        event = {'event_id': 'evt-bundle-001', 'memory_id': 'mem-bundle-001', 'story': 'Architecture discussion story',
                 'title': 'Architecture discussion', 'status': 'active', 'sources': []}
        stage = {'stage_id': 'stg-bundle-001', 'event_id': event['event_id'], 'at': '2026-11-25T10:00:00+08:00',
                 'state': 'committed', 'text': 'First architecture discussion'}
        with self._open() as db:
            versions_before = _count(db, 'versions')
        self.authority.commit_event_bundle(event=event, stage=stage, title=event['title'],
                                          projection='Peter discussed VEIL Brain architecture with Lan',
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
                                                        'story': 'Should not persist', 'sources': []},
                                                   projection='Should not persist', operation_reason='crash test')
        with self._open() as db:
            self.assertEqual((_count(db, 'versions'), _count(db, 'events')), before)


class TestCaptureEvidence(unittest.TestCase):
    """Verify _capture_evidence reserves slots for chat user messages
    even when tool rows far outnumber them."""

    def setUp(self):
        self.store_root = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'data'
        self.role = 'test-role'
        role_dir = self.store_root / self.role
        role_dir.mkdir(parents=True)
        rows = [{'id': f'{role}-msg-{i}', 'role': role, 'time': f'2026-11-25T{hour}:{i:02d}:00+08:00',
                 'content': f'{label} {i}'} for role, hour, count, label in (
                     ('tool', '10', 20, 'Tool result'), ('user', '11', 3, 'User message')) for i in range(count)]
        (role_dir / 'chat.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')

    def test_chat_user_messages_not_crowded_out(self):
        """Even with 20 tool rows, all 3 user chat rows must be in evidence."""
        from veil.core.veil_agent import Store
        from veil.brain.event_story import EventStory
        em = EventStory.__new__(EventStory)
        em.store = Store(self.store_root)
        em.cfg = type('Cfg', (), {'id': self.role})()
        em.settings = {'evidence_minutes': 180, 'evidence_items': 8, 'evidence_chars': 500}
        stage = {'stage_id': 'st-evidence', 'event_id': 'evt-evidence',
                 'at': '2026-11-25T11:02:00+08:00', 'source': {}}
        evidence = em._capture_evidence(stage)
        user_ids = [e['message_id'] for e in evidence
                    if e.get('kind') == 'chat' and e.get('role') == 'user']
        self.assertEqual(set(user_ids), {'user-msg-0', 'user-msg-1', 'user-msg-2'})
        self.assertLessEqual(len(evidence), 8)


class TestMergeManyPassesStory(unittest.TestCase):
    """Verify that _merge_many passes the existing story text, not empty string."""

    def test_merge_story_chunk_receives_story(self):
        from veil.brain.event_story import EventStory
        em = EventStory.__new__(EventStory)
        # Track what _merge_story_chunk receives
        calls = []

        def tracking_merge(story, chunk, *, review=False):
            calls.append(('merge', story, chunk, review))
            return story + '\n' + chunk[0]['text']

        em._merge_story_chunk = tracking_merge
        em.max_story_size = 100000
        existing_story = 'Peter visited the park on Monday.'
        new_stage = {'at': '2026-11-25T12:00:00+08:00', 'text': 'He also had lunch with Lan.'}
        em._story_batches = lambda stages, budget: [stages]
        result = em._merge_many([new_stage], existing_story)
        self.assertTrue(calls, '_merge_story_chunk should have been called')
        self.assertEqual(calls[0][1], existing_story,
                         '_merge_story_chunk must receive the existing story, not empty string')


class RecoveryHistoryFixture(SqliteFixture):
    role = 'role'
    original_body = 'Peter had a full day'

    def setUp(self):
        super().setUp()
        with closing(_init_db(self.db_path)) as db:
            _seed_memory(db, 'mem-recover-001', self.original_body)
            _seed_event(db, 'evt-recover-001', 'mem-recover-001', 'Full day story')
        (self.role_dir / 'experience-memory.jsonl').write_text('', encoding='utf-8')

    def _chat(self, rows):
        (self.role_dir / 'chat.jsonl').write_text(
            '\n'.join(json.dumps(row, ensure_ascii=False) for row in rows) + '\n',
            encoding='utf-8')

class TestRecoverHistory(RecoveryHistoryFixture):
    original_body = 'Peter had a full day on Nov 25'

    def setUp(self):
        super().setUp()
        # Create experience-memory-failures.jsonl with unfixed_draft entries
        failures = [
            {
                'ts': '2026-11-25T23:53:09',
                'kind': 'unfixed_draft',
                'reason': 'unfixed_draft',
                'update': 'mem-recover-001',
                'covers': ['2026-11-25T08:22:33+08:00', '2026-11-25T23:39:06+08:00'],
                'pos': 9529,
                'dropped': 1,
            },
            {
                'ts': '2026-11-25T23:16:12',
                'kind': 'update-conflict',
                'reason': 'update-conflict',
                'update': 'mem-recover-001',
                'covers': ['2026-11-25T08:22:33+08:00'],
            },
        ]
        (self.role_dir / 'experience-memory-failures.jsonl').write_text(
            '\n'.join(json.dumps(f, ensure_ascii=False) for f in failures) + '\n',
            encoding='utf-8')
        (self.role_dir / 'experience-memory.jsonl').write_text('', encoding='utf-8')

        # Create a chat.jsonl with messages in the recovery window
        msgs = []
        for i in range(5):
            msgs.append(json.dumps({
                'id': f'msg-recover-{i}',
                'role': 'user',
                'ts': f'2026-11-25T10:{i:02d}:00+08:00',
                'text': f'Chat message {i} from Peter',
            }))
        (self.role_dir / 'chat.jsonl').write_text('\n'.join(msgs) + '\n', encoding='utf-8')

    def recover(self, *, dry_run=False):
        return recover_slice(
            self.role_dir, self.db_path, memory_id='mem-recover-001',
            from_time='2026-11-25T08:22:33+08:00', to_time='2026-11-25T23:39:06+08:00',
            dry_run=dry_run)

    def test_audit_finds_failures(self):
        result = audit_failures(self.role_dir)
        self.assertEqual(result['total_failure_rows'], 2)
        self.assertEqual(result['unfixed_draft_count'], 1)
        self.assertEqual(result['conflict_count'], 1)
        self.assertFalse(result['unfixed_drafts'][0]['already_recovered'])

    def test_recover_dry_run(self):
        before_bytes = self.db_path.read_bytes()
        result = self.recover(dry_run=True)
        self.assertEqual(result['status'], 'would_recover')
        self.assertTrue(result['preserves_existing_story'])
        self.assertGreater(result['message_count'], 0)
        with self._open() as db:
            self.assertEqual(_count(db, 'event_stages'), 0)
        self.assertEqual(self.db_path.read_bytes(), before_bytes)

    def test_recover_apply_idempotent(self):
        """Apply recovery, then apply again — second run should return already_recovered."""
        result1 = self.recover()
        self.assertEqual(result1['status'], 'recovered')
        self.assertTrue(audit_failures(self.role_dir)['unfixed_drafts'][0]['already_recovered'])
        self.assertIn('stage_id', result1)

        # Second apply should detect idempotency
        result2 = self.recover()
        self.assertEqual(result2['status'], 'already_recovered')
        self.assertEqual(result2['source_key'], result1['source_key'])

        with self._open() as db:
            self.assertEqual(_count(db, 'versions'), 1)
            story, title, status = db.execute("SELECT story,title,status FROM events WHERE event_id='evt-recover-001'").fetchone()
            self.assertEqual((title, status), ('Test event', 'active'))
            event, = brain_events.read_rows(db, 'events', 'evt-recover-001')
            self.assertEqual((event['stage_count'], event['story_coverage']), (1, [result1['stage_id']]))
            self.assertIn('Full day story', db.execute('SELECT old_content FROM versions').fetchone()[0])
            body, state = db.execute("SELECT body,vector_state FROM memories WHERE id='mem-recover-001'").fetchone()
            self.assertIn('Chat message 0 from Peter', story)
            self.assertIn('Chat message 0 from Peter', body)
            self.assertEqual(state, 'pending')
            self.assertEqual(db.execute("SELECT COUNT(*) FROM quotes WHERE memory_id='mem-recover-001' AND speaker='user'")
                               .fetchone()[0], 5)

    def test_recovery_filters_withdrawn_sources_and_refuses_to_rebaseline_untrusted_data(self):
        self._chat([{'message_id': str(i), 'role': 'user', 'content': f'part-{i}', 'time': '2026-11-25T10:00:00+08:00', **flags}
                    for i, flags in enumerate(({}, {'deleted': True}, {'delivery_rejected': True}, {'recalled': True}))])
        self.assertEqual(self.recover(dry_run=True)['story_append'], 'user: part-0')
        with self._open() as db, db:
            db.execute("UPDATE memories SET body='untrusted'")
        with self.assertRaises(sqlite3.DatabaseError):
            self.recover()
        with self._open() as db:
            self.assertEqual(_count(db, 'experience_recoveries'), 0)

    def test_historical_recovery_preserves_the_owners_newer_story_and_dates(self):
        with self._open() as db, db:
            db.execute("UPDATE events SET story_source='panel',last_at='2026-12-01T00:00:00+08:00'")
            brain_writer.refresh_digest(db)
        self.recover()
        with self._open() as db:
            event, = brain_events.read_rows(db, 'events', 'evt-recover-001')
            self.assertEqual((event['story_source'], event['last_at']), ('panel', '2026-12-01T00:00:00+08:00'))
            self.assertTrue(event['story'].startswith('Full day story'))

    def test_recover_locked_event_refused(self):
        with self._open() as db, db:
            db.execute("INSERT OR REPLACE INTO sidecar_state(memory_id,locked,links_json,sources_json) "
                       "VALUES('mem-recover-001',1,'[]','[]')")
        self.assertEqual(self.recover()['status'], 'target_locked')

    def test_audit_recovery_reads_the_runtime_pending_state(self):
        """Ticket 478: the existing audit tool consumes the same durable recovery ledger as the runtime."""
        rows = [
            {'kind': 'manual-review', 'source_key': 'chat:a', 'message_ids': ['m1'],
             'covers': ['2026-11-28T10:00+08:00', '2026-11-28T11:00+08:00'],
             'items': [{'ref': 'd0', 'kind': 'entry', 'title': 'pending', 'draft': 'draft'}],
             'time': '2026-11-28T12:00:00+08:00'},
            {'kind': 'recovery-state', 'source_key': 'chat:a', 'ref': 'd0',
             'status': 'needs-review', 'attempts': 2, 'time': '2026-11-28T12:01:00+08:00'},
            {'kind': 'manual-review', 'source_key': '', 'message_ids': [],
             'items': [{'ref': 'legacy:1', 'kind': 'entry', 'title': 'legacy', 'draft': 'draft'}],
             'time': '2026-11-21T12:00:00+08:00'},
        ]
        (self.role_dir / 'experience-memory.jsonl').write_text(
            ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')
        result = audit_recovery(self.role_dir)
        self.assertEqual(result['total'], 2)
        self.assertEqual(result['needs-review'], 1)
        self.assertEqual(result['needs-source'], 1)
        self.assertEqual(result['pending'], 0)


if __name__ == '__main__':
    unittest.main()
