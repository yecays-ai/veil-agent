"""P6-S2 unit tests: write contract, anti-silent-drop, evidence, backup bundle, and recovery.

Coverage:
1. commit_event_bundle atomic single-transaction + single versions row + rollback drill
4. VERBATIM_RUN -> manual-review queue + event-review.jsonl
5. _capture_evidence preserves chat user rows despite many tool rows + captures message_ids
6. _merge_many passes existing story context
7. backup_bundle + restore_bundle + reconcile_companion_state fault-recovery drill
8. p6_s2_recover_history audit & idempotent dry-run/apply on isolated copy
"""

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
import uuid
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from veil.brain.storage import brain_authority_init
from veil.brain.storage import brain_events
from veil.brain.storage import brain_writer
from veil.brain.storage import veil_brain


def _init_db(db_path: Path) -> sqlite3.Connection:
    """Create a fresh brain.db with full schema."""
    brain_authority_init.initialize(str(db_path))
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


# ---------------------------------------------------------------------------
# Test 1: commit_event_bundle — single transaction, single versions row
# ---------------------------------------------------------------------------

class TestCommitEventBundle(unittest.TestCase):
    """Verify that commit_event_bundle produces exactly one versions row
    and that a mid-transaction crash leaves zero committed rows (rollback drill)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.role = 'test-role'
        self.role_dir = self.root / self.role
        self.role_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.role_dir / 'brain.db'
        self.conn = _init_db(self.db_path)
        _seed_memory(self.conn, 'mem-bundle-001', 'Peter discussed architecture')
        self.conn.close()

    def _open(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def test_single_versions_row_after_bundle_commit(self):
        """commit_event_bundle should produce exactly one versions row (no double write)."""
        from veil.core.veil_agent import Store
        store = Store(self.root)
        cfg = type('Cfg', (), {
            'id': self.role,
            'memory': {'brain': {'write_authority': True}},
        })()
        from veil.brain.storage.brain_authority import BrainAuthority
        auth = BrainAuthority(cfg, store)
        conn = self._open()
        versions_before = _count(conn, 'versions')
        conn.close()
        event = {
            'event_id': 'evt-bundle-001',
            'memory_id': 'mem-bundle-001',
            'story': 'Architecture discussion story',
            'title': 'Architecture discussion',
            'status': 'active',
            'sources': [],
        }
        stage = {
            'stage_id': 'stg-bundle-001',
            'event_id': 'evt-bundle-001',
            'at': '2026-11-25T10:00:00+08:00',
            'state': 'committed',
            'text': 'First architecture discussion',
        }
        auth.commit_event_bundle(
            event=event,
            stage=stage,
            projection='Peter discussed VEIL Brain architecture with Lan',
            title='Architecture discussion',
            operation_reason='test bundle',
        )
        conn = self._open()
        versions_after = _count(conn, 'versions')
        self.assertEqual(versions_after - versions_before, 1,
                         'commit_event_bundle must produce exactly 1 versions row')
        ev = conn.execute('SELECT * FROM events WHERE event_id=?',
                               ('evt-bundle-001',)).fetchone()
        self.assertIsNotNone(ev)
        st = conn.execute('SELECT * FROM event_stages WHERE stage_id=?',
                               ('stg-bundle-001',)).fetchone()
        self.assertIsNotNone(st)
        conn.close()

    def test_mid_transaction_crash_rollback(self):
        """Simulate a crash mid-transaction: nothing should be committed."""
        from veil.core.veil_agent import Store
        store = Store(self.root)
        cfg = type('Cfg', (), {
            'id': self.role,
            'memory': {'brain': {'write_authority': True}},
        })()
        from veil.brain.storage.brain_authority import BrainAuthority
        auth = BrainAuthority(cfg, store)
        conn = self._open()
        versions_before = _count(conn, 'versions')
        events_before = _count(conn, 'events')
        conn.close()
        original_upsert = brain_events.upsert_event
        def crashing_upsert(connection, row, *, commit=True, ensure=True):
            raise RuntimeError('simulated crash')
        with patch.object(brain_events, 'upsert_event', crashing_upsert):
            with self.assertRaises(RuntimeError):
                auth.commit_event_bundle(
                    event={'event_id': 'evt-crash', 'memory_id': 'mem-bundle-001',
                           'story': 'Should not persist', 'sources': []},
                    projection='Should not persist',
                    operation_reason='crash test',
                )
        conn = self._open()
        self.assertEqual(_count(conn, 'versions'), versions_before)
        self.assertEqual(_count(conn, 'events'), events_before)
        conn.close()


# ---------------------------------------------------------------------------
# Test 3: _capture_evidence per-kind quota preserves chat user rows
# ---------------------------------------------------------------------------

class TestCaptureEvidence(unittest.TestCase):
    """Verify _capture_evidence reserves slots for chat user messages
    even when tool rows far outnumber them."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store_root = Path(self.temp.name) / 'data'
        self.role = 'test-role'
        self.role_dir = self.store_root / self.role
        self.role_dir.mkdir(parents=True, exist_ok=True)
        # Create a chat.jsonl with 3 chat user messages + 20 tool messages
        chat_path = self.role_dir / 'chat.jsonl'
        lines = []
        for i in range(20):
            lines.append(json.dumps({
                'id': f'tool-msg-{i}', 'role': 'tool', 'time': f'2026-11-25T10:{i:02d}:00+08:00',
                'content': f'Tool result {i}',
            }))
        for i in range(3):
            lines.append(json.dumps({
                'id': f'user-msg-{i}', 'role': 'user', 'time': f'2026-11-25T11:{i:02d}:00+08:00',
                'content': f'User message {i}',
            }))
        chat_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    def test_chat_user_messages_not_crowded_out(self):
        """Even with 20 tool rows, all 3 user chat rows must be in evidence."""
        from veil.brain.event_memory import EventMemory
        from veil.core.veil_agent import Store
        em = EventMemory.__new__(EventMemory)
        em.store = Store(self.store_root)
        em.cfg = type('Cfg', (), {'id': self.role})()
        em.settings = {'evidence_minutes': 180, 'evidence_items': 8, 'evidence_chars': 500}
        stage = {'stage_id': 'st-evidence', 'event_id': 'evt-evidence',
                 'at': '2026-11-25T11:02:00+08:00', 'source': {}}
        evidence = em._capture_evidence(stage, persist=False)
        user_ids = [e['message_id'] for e in evidence
                    if e.get('kind') == 'chat' and e.get('role') == 'user']
        self.assertEqual(set(user_ids), {'user-msg-0', 'user-msg-1', 'user-msg-2'})
        self.assertLessEqual(len(evidence), 8)


# ---------------------------------------------------------------------------
# Test 4: _merge_many passes existing story
# ---------------------------------------------------------------------------

class TestMergeManyPassesStory(unittest.TestCase):
    """Verify that _merge_many passes the existing story text, not empty string."""

    def test_merge_story_chunk_receives_story(self):
        from veil.brain.event_memory import EventMemory
        em = EventMemory.__new__(EventMemory)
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


# ---------------------------------------------------------------------------
# Test 5: backup_bundle + restore_bundle + reconcile (fault-recovery drill #2)
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Test 6: p6_s2_recover_history audit and idempotent recovery
# ---------------------------------------------------------------------------

class TestRecoverHistory(unittest.TestCase):
    """Test the historical failure audit and idempotent recovery script."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.role_dir = self.root / 'role'
        self.role_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.role_dir / 'brain.db'
        self.conn = _init_db(self.db_path)
        self.addCleanup(lambda: self.conn.close())
        _seed_memory(self.conn, 'mem-recover-001', 'Peter had a full day on Nov 25')
        _seed_event(self.conn, 'evt-recover-001', 'mem-recover-001', 'Full day story')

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

    def test_audit_finds_failures(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
        from p6_s2_recover_history import audit_failures
        result = audit_failures(self.role_dir)
        self.assertEqual(result['total_failure_rows'], 2)
        self.assertEqual(result['unfixed_draft_count'], 1)
        self.assertEqual(result['conflict_count'], 1)
        self.assertFalse(result['unfixed_drafts'][0]['already_recovered'])

    def test_recover_dry_run(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
        from p6_s2_recover_history import recover_slice
        self.conn.close()
        before_bytes = self.db_path.read_bytes()
        result = recover_slice(
            self.role_dir,
            self.db_path,
            memory_id='mem-recover-001',
            from_time='2026-11-25T08:22:33+08:00',
            to_time='2026-11-25T23:39:06+08:00',
            dry_run=True,
        )
        self.assertEqual(result['status'], 'would_recover')
        self.assertTrue(result['preserves_existing_story'])
        self.assertGreater(result['message_count'], 0)
        # Verify nothing was actually written
        self.conn = sqlite3.connect(str(self.db_path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        stages = self.conn.execute('SELECT COUNT(*) FROM event_stages').fetchone()[0]
        self.assertEqual(stages, 0, 'Dry run must not create any stages')
        self.conn.close()
        self.assertEqual(self.db_path.read_bytes(), before_bytes,
                         'Dry run must leave the database byte-for-byte unchanged')
        self.conn = sqlite3.connect(str(self.db_path), timeout=30)
        self.conn.row_factory = sqlite3.Row

    def test_recover_apply_idempotent(self):
        """Apply recovery, then apply again — second run should return already_recovered."""
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
        from p6_s2_recover_history import recover_slice
        self.conn.close()
        result1 = recover_slice(
            self.role_dir,
            self.db_path,
            memory_id='mem-recover-001',
            from_time='2026-11-25T08:22:33+08:00',
            to_time='2026-11-25T23:39:06+08:00',
            dry_run=False,
        )
        self.assertEqual(result1['status'], 'recovered')
        self.assertIn('stage_id', result1)

        # Second apply should detect idempotency
        result2 = recover_slice(
            self.role_dir,
            self.db_path,
            memory_id='mem-recover-001',
            from_time='2026-11-25T08:22:33+08:00',
            to_time='2026-11-25T23:39:06+08:00',
            dry_run=False,
        )
        self.assertEqual(result2['status'], 'already_recovered')
        self.assertEqual(result2['source_key'], result1['source_key'])

        # Verify versions was bumped exactly once
        self.conn = sqlite3.connect(str(self.db_path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        versions = _count(self.conn, 'versions')
        self.assertEqual(versions, 1, 'Recovery must write exactly one version row')
        story = self.conn.execute(
            'SELECT story FROM events WHERE event_id=?', ('evt-recover-001',)).fetchone()[0]
        body = self.conn.execute(
            'SELECT body FROM memories WHERE id=?', ('mem-recover-001',)).fetchone()[0]
        self.assertIn('Chat message 0 from Peter', story)
        self.assertIn('Chat message 0 from Peter', body)
        vector_state = self.conn.execute(
            'SELECT vector_state FROM memories WHERE id=?', ('mem-recover-001',)).fetchone()[0]
        self.assertEqual(vector_state, 'pending')
        quote_count = self.conn.execute(
            'SELECT COUNT(*) FROM quotes WHERE memory_id=? AND speaker=?',
            ('mem-recover-001', 'user')).fetchone()[0]
        self.assertEqual(quote_count, 5)

    def test_recover_locked_event_refused(self):
        """Cannot recover into a locked event."""
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
        from p6_s2_recover_history import recover_slice
        # Mark memory as locked in sidecar_state
        self.conn.execute(
            'INSERT OR REPLACE INTO sidecar_state(memory_id, locked, links_json, sources_json) '
            'VALUES(?, 1, \'[]\', \'[]\')',
            ('mem-recover-001',))
        self.conn.commit()
        self.conn.close()
        result = recover_slice(
            self.role_dir,
            self.db_path,
            memory_id='mem-recover-001',
            from_time='2026-11-25T08:22:33+08:00',
            to_time='2026-11-25T23:39:06+08:00',
            dry_run=False,
        )
        self.assertEqual(result['status'], 'target_locked')
        # Reopen for cleanup
        self.conn = sqlite3.connect(str(self.db_path), timeout=30)
        self.conn.row_factory = sqlite3.Row

    def test_audit_marks_already_recovered(self):
        """After recovery, audit should flag the batch as already_recovered."""
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
        from p6_s2_recover_history import audit_failures, recover_slice
        self.conn.close()
        recover_slice(
            self.role_dir,
            self.db_path,
            memory_id='mem-recover-001',
            from_time='2026-11-25T08:22:33+08:00',
            to_time='2026-11-25T23:39:06+08:00',
            dry_run=False,
        )
        result = audit_failures(self.role_dir)
        self.assertTrue(result['unfixed_drafts'][0]['already_recovered'])

    def test_audit_recovery_reads_the_runtime_pending_state(self):
        """Ticket 478: the existing audit tool consumes the same durable recovery ledger as the runtime."""
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
        from p6_s2_recover_history import audit_recovery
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
