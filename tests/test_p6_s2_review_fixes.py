"""P6-S2 write, evidence, schema digest, and recovery regressions."""
import json
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_brain_writer import seed_memory
from test_native_memory import fixture_event_append
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage import brain_writer
from veil.brain.storage import veil_brain
from veil.brain.event_memory import EventMemory, facts
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.core.veil_agent import Budget, Character, Store
from test_p6_s2_write_and_recovery import _init_db, _seed_memory


class FakeEmbedder:
    usage_tokens = None

    def embed(self, _text):
        return [0.5] * 1024


def _brain_memory(root: Path, role='fake'):
    """A real Memory attached to a fresh Brain database (the production write path)."""
    store = Store(root / 'data')
    db = store.root / role / 'brain.db'
    from veil.brain.storage.brain_authority import initialize

    initialize(db)
    provider = {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': 1,
                'output_cny_per_million': 2, 'cached_input_cny_per_million': 1}
    settings = {'model': 'fake-embedding', 'input_cny_per_million': '0', 'mode': 'native',
                'base_url': 'https://example.invalid/v1',
                'brain': {'write_authority': True, 'shadow': False},
                'retrieval': {'backend': 'brain'}}
    cfg = Character(role, 'Example', 'persona', 20, 1024, provider, 'fake', settings)
    memory = Memory(cfg, store, Budget(store))
    memory._embedder = FakeEmbedder()
    return memory


class BrainMemoryFixture(unittest.TestCase):
    def open_brain(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        memory = _brain_memory(self.root)
        self.addCleanup(memory.__exit__, None, None, None)
        return memory


class TestEventWriteGuards(BrainMemoryFixture):
    def setUp(self):
        self.memory = self.open_brain()
        self.events = EventMemory(self.memory, settings={'enabled': True})

    def _one_event(self):
        saved = self.events.record('we walked to the old harbour', 'Old harbour',
                                   at='2026-11-25T10:05:00+08:00')
        self.assertTrue(saved['event_id'])
        return saved

    def test_revise_reports_a_conflict_when_the_body_changed(self):
        saved = self._one_event()
        mid = saved['memory_id']
        native = NativeMemoryTools(self.memory)
        self.assertEqual(native.invoke('read_memory', {'memory_id': mid})[1], '成功')
        self.memory.surfaced_versions[mid] = 'a stale body nobody stored'
        result = native.invoke('trace_mem', {'bucket_id': mid, 'content': 'a totally different story', 'title': 'Old harbour'})
        self.assertNotEqual(result[1], '成功', result)
        with closing(sqlite3.connect(str(self.memory.brain_authority.db_path))) as connection:
            body = connection.execute('SELECT body FROM memories WHERE id=?',
                                      (saved['memory_id'],)).fetchone()[0]
        self.assertNotIn('totally different story', body)

    def test_bundle_conflict_is_reported_as_a_version_conflict(self):
        saved = self._one_event()
        memory_id = saved['memory_id']
        authority = self.memory.brain_authority
        commit = authority.commit_event_bundle

        def edit_before_commit(**kwargs):
            with closing(sqlite3.connect(str(authority.db_path))) as connection, connection:
                connection.execute("UPDATE memories SET body='Lan saved something else' WHERE id=?", (memory_id,))
            return commit(**kwargs)

        from veil.brain.storage.brain_authority import ProjectionConflict
        with patch.object(authority, 'commit_event_bundle', side_effect=edit_before_commit):
            with self.assertRaises(ProjectionConflict):
                self.events.record('a later stage on the same day', 'Old harbour',
                                   at='2026-11-25T11:05:00+08:00',
                                   event_id=saved['event_id'])
        self.assertEqual(self.memory.content_for(memory_id), 'Lan saved something else')

    def test_locked_event_leaves_the_readable_body_unchanged(self):
        from veil.brain.storage.brain_authority import ProjectionLocked
        saved = self._one_event()
        committed = self.memory.content_for(saved['memory_id'])
        self.memory.sidecar.set_locked(saved['memory_id'], True)
        with self.assertRaises(ProjectionLocked):
            self.events.record('Lan locked this story and then Peter added a chapter',
                               'Old harbour', at='2026-11-25T12:05:00+08:00',
                               event_id=saved['event_id'])
        self.assertEqual(self.memory.content_for(saved['memory_id']), committed)


class TestRetryPendingRecovery(BrainMemoryFixture):
    def setUp(self):
        self.memory = self.open_brain()
        self.events = EventMemory(self.memory, settings={'enabled': True})
        self.saved = self.events.record('we walked to the old harbour', 'Old harbour',
                                        at='2026-11-25T10:05:00+08:00')
        (self.memory.store.root / 'fake' / 'chat.jsonl').write_text(json.dumps(
            {'message_id': 'msg-1', 'role': 'user', 'time': '2026-11-25T10:04:00+08:00',
             'content': 'the ferry bell sounded blue'}) + '\n', encoding='utf-8')

    def test_pending_stage_is_recovered_with_evidence_and_quotes(self):
        event = self.events.events()[self.saved['event_id']]
        stage = {
            'stage_id': 'st-pending-1', 'event_id': self.saved['event_id'],
            'at': '2026-11-25T10:06:00+08:00', 'saved_at': '2026-11-25T10:06:00+08:00',
            'at_known': True, 'text': 'then we talked about the ferry',
            'entities': [], 'facts': facts('then we talked about the ferry'), 'why': '',
            'source': {'kind': 'chat', 'message_ids': ['msg-1']},
        }
        fixture_event_append(self.events.memory, 'event-stages',
                             {**stage, 'state': 'pending', 'event_row': event})
        fixed = self.events.recover_interrupted()
        self.assertEqual(fixed, 1)
        with closing(sqlite3.connect(str(self.memory.brain_authority.db_path))) as connection:
            connection.row_factory = sqlite3.Row
            committed = connection.execute(
                "SELECT state FROM event_stages WHERE stage_id=?", ('st-pending-1',)).fetchone()
            self.assertEqual(committed['state'], 'committed')
            evidence = connection.execute(
                "SELECT COUNT(*) FROM event_ledger WHERE kind='stage-evidence' AND stage_id=?",
                ('st-pending-1',)).fetchone()[0]
            self.assertGreater(evidence, 0, 'the recovered stage must carry its evidence')
            stage = next(s for s in self.events.detail(self.saved['event_id'])['stages']
                         if s['stage_id'] == 'st-pending-1')
            self.assertTrue(any('ferry' in r['text'] and r.get('outer_sender') == 'user' for r in stage['evidence']))


class TestSchemaDigest(unittest.TestCase):
    def test_new_empty_table_does_not_look_like_corruption(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        db_path = root / 'test-role' / 'brain.db'
        db_path.parent.mkdir(parents=True)
        connection = _init_db(db_path)
        _seed_memory(connection, 'mem-digest-001', 'a kept memory')
        connection.execute('DROP TABLE delete_requests')
        connection.commit()
        connection.close()
        self.assertFalse(veil_brain.check_db(db_path)['digest_ok'],
                         'precondition: the stored digest still covers the dropped table')

        connection = sqlite3.connect(str(db_path), timeout=30)
        brain_writer.ensure_schema(connection)
        connection.execute('BEGIN IMMEDIATE')
        connection.execute("INSERT INTO events(event_id, story) VALUES('evt-rollback','x')")
        connection.rollback()
        connection.close()
        result = veil_brain.check_db(db_path)
        self.assertTrue(result['digest_ok'], 'creating an empty table must not fake corruption')

        with closing(sqlite3.connect(db_path)) as connection:
            connection.execute("UPDATE memories SET body='unexpected content' WHERE id='mem-digest-001'")
            connection.execute('DROP TABLE delete_requests')
            connection.commit()
            with self.assertRaisesRegex(sqlite3.DatabaseError, 'trusted fingerprint'):
                brain_writer.ensure_schema(connection)
            self.assertEqual(connection.execute("SELECT value FROM meta WHERE key='digest'").fetchone()[0],
                             result['digest'])
            self.assertIsNone(connection.execute(
                "SELECT name FROM sqlite_master WHERE name='delete_requests'").fetchone())


class TestVectorRetryGuards(BrainMemoryFixture):
    def setUp(self):
        self.memory = self.open_brain()
        self.db_path = self.memory.brain_authority.db_path
        self.connection = sqlite3.connect(str(self.db_path), timeout=30)
        self.connection.row_factory = sqlite3.Row
        seed_memory(self.connection, {'id': 'mem-vec-1', 'body': 'old body'},
                    embedder=lambda _text: [0.5] * 1024)
        self.connection.execute("UPDATE memories SET vector_state='pending' WHERE id='mem-vec-1'")
        brain_writer.refresh_digest(self.connection)

    def test_retry_never_indexes_a_rewritten_body(self):
        def embedder(_body):
            with self.memory.brain_authority._writer(timeout=0) as other, brain_writer._write_tx(other):
                other.execute("UPDATE memories SET body='newer body', vector_state='pending' WHERE id='mem-vec-1'")
            return [0.1] * 1024

        self.memory.brain_authority._retry_pending(embedder)
        row = self.connection.execute(
            "SELECT body, vector_state FROM memories WHERE id='mem-vec-1'").fetchone()
        self.assertEqual(row['body'], 'newer body')
        self.assertEqual(row['vector_state'], 'pending',
                         'a vector embedded from the old body must not mark the newer body ready')

    def test_index_retry_failure_does_not_fail_a_committed_bundle(self):
        authority = self.memory.brain_authority
        def embed(_):
            with write_lock(self.memory.store, self.memory.cfg.id, timeout=0):
                return [0.5] * 1024

        connection = brain_writer.connect_write(self.db_path)
        with patch.object(brain_writer, 'connect_write', side_effect=[connection, sqlite3.OperationalError('cannot open database')]):
            result = authority.commit_event_bundle(
                event={'event_id': 'evt-retry-1', 'memory_id': 'mem-vec-1',
                       'status': 'open', 'sources': []},
                body='a story',
                title='Retry',
                embedder=embed, operation_reason='retry failure test')
        self.assertFalse(result['index_pending'], 'the embedder must run outside the role lock')
        self.assertEqual(result['memory_id'], 'mem-vec-1')
        row = self.connection.execute(
            "SELECT event_id FROM events WHERE event_id='evt-retry-1'").fetchone()
        self.assertIsNotNone(row, 'the bundle must stay committed when only the index retry failed')


class TestNativeHoldKeepsOldTitle(unittest.TestCase):
    def test_title_change_archives_the_complete_old_markdown(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        memory = _brain_memory(root)
        self.addCleanup(memory.__exit__, None, None, None)
        authority = memory.brain_authority
        with closing(sqlite3.connect(str(authority.db_path))) as writer:
            target = seed_memory(
                writer, {'body': 'the first body', 'title': 'Old title'},
                embedder=lambda _text: [0.5] * 1024)['memory_id']
        tools = NativeMemoryTools(memory)
        self.assertEqual(tools.invoke('read_memory', {'memory_id': target})[1], '成功')
        result = tools.invoke('trace_mem', {'content': 'a rewritten body', 'title': 'New title', 'bucket_id': target})
        if result[1] == '待选择':
            result = tools.invoke('trace_mem', {'content': 'a rewritten body', 'title': 'New title',
                                  'bucket_id': target})
        self.assertIn(result[1], ('成功', '新建', '已更新'))
        versions = tools.panel_versions(target)
        self.assertTrue(versions, 'a version must be recorded for the rewrite')
        titles = [row['title'] for row in versions]
        self.assertIn('Old title', titles,
                      'the old title must be recoverable from the archived version')


class P6S2SecondReviewFixesTests(BrainMemoryFixture):
    def test_6_revise_without_title_keeps_panel_edited_title(self):
        memory = self.open_brain()
        em = EventMemory(memory, {'enabled': True})
        rec = em.record('2026-11-25 went hiking', 'Old Event Title')
        mid = rec['memory_id']
        memory.brain_authority.call('trace_mem', {'bucket_id': mid, 'title': 'Panel Edited Title'})
        native = NativeMemoryTools(memory)
        self.assertEqual(native.invoke('read_memory', {'memory_id': mid})[1], '成功')
        ok = native.invoke('trace_mem', {'bucket_id': mid, 'content': '2026-11-25 went hiking with tea'})
        self.assertEqual(ok[1], '成功', ok)
        self.assertEqual(memory.title_for(mid), 'Panel Edited Title')
        ok2 = native.invoke('trace_mem', {'bucket_id': mid, 'content': '2026-11-25 went hiking with tea and cake',
                                         'title': 'Explicit Title'})
        self.assertEqual(ok2[1], '成功', ok2)
        self.assertEqual(memory.title_for(mid), 'Explicit Title')

    def test_7_recover_interrupted_creates_body_and_quotes_together(self):
        memory = self.open_brain()
        memory.store.append('fake/chat.jsonl', {
            'id': 'm-q1', 'message_id': 'm-q1', 'role': 'user',
            'content': 'Exact user quote to preserve',
            'time': '2026-11-25T10:00:00+08:00',
        })
        em = EventMemory(memory, {'enabled': True})
        fixture_event_append(memory, 'event-stages', {
            'stage_id': 'st-pending-new', 'event_id': 'ev-pending-new',
            'at': '2026-11-25T10:05:00+08:00', 'saved_at': '2026-11-25T10:05:00+08:00',
            'title': 'New Event', 'text': 'First stage', 'state': 'pending',
            'source': {'kind': 'chat', 'message_ids': ['m-q1']},
            'event_row': {'event_id': 'ev-pending-new', 'title': 'New Event', 'status': 'open'},
        })
        fixed = em.recover_interrupted()
        self.assertEqual(fixed, 1)
        ev = next(iter(em.events().values()))
        self.assertTrue(ev.get('memory_id'))
        quotes = [row for stage in em.detail(ev['event_id'])['stages'] for row in stage['evidence']]
        self.assertTrue(any('Exact user quote' in row['text'] and row.get('message_id') == 'm-q1' for row in quotes))

    def test_10_timeline_redacts_api_keys_in_evidence(self):
        memory = self.open_brain()
        secret = 'sk-' + 'x' * 32
        memory.store.append('fake/chat.jsonl', {
            'id': 'm-sec', 'message_id': 'm-sec', 'role': 'user',
            'content': f'Here is my key {secret}',
            'time': '2026-11-25T10:00:00+08:00',
        })
        em = EventMemory(memory, {'enabled': True})
        rec = em.record('Discussed setup', 'Setup', at='2026-11-25T10:05:00+08:00',
                        source={'kind': 'chat', 'message_ids': ['m-sec']})
        rendered, _next, _total = em.timeline(rec['event_id'])
        self.assertNotIn(secret, rendered)
        raw_chat = (memory.store.root / 'fake/chat.jsonl').read_text(encoding='utf-8')
        self.assertIn(secret, raw_chat)


if __name__ == '__main__':
    unittest.main()
