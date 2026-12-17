"""P3-1: Brain works as the only memory backend; no Ombre process is needed."""
from contextlib import closing
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from veil.brain.storage.brain_authority_init import initialize
from veil.brain.storage.brain_read import BrainRead
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.core.veil_agent import UserError
from veil.brain.recall.recall_judge import RecallJudge, load_settings
from veil.core.veil_agent import Budget, Character, Store


class FakeEmbedder:
    usage_tokens = None

    def embed(self, _text):
        return [0.4] * 1024


class BrainOnlyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name + '/data')
        self.db = self.store.root / 'fake' / 'brain.db'
        self.db.parent.mkdir(parents=True)
        initialize(self.db)
        provider = {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': 1,
                    'output_cny_per_million': 2, 'cached_input_cny_per_million': 1}
        settings = {'model': 'fake-embedding', 'input_cny_per_million': '0', 'mode': 'native',
                    'base_url': 'https://example.invalid/v1',
                    'brain': {'write_authority': True, 'shadow': False},
                    'retrieval': {'backend': 'brain'}}
        self.cfg = Character('fake', 'Example', 'persona', 20, 1024, provider, 'fake', settings)
        # No backend argument: P3-1 startup must work without an Ombre client at all.
        self.memory = Memory(self.cfg, self.store, Budget(self.store), Mock())
        self.memory._embedder = FakeEmbedder()
        self.addCleanup(self.memory.__exit__, None, None, None)

    def test_hold_search_and_tools_work_without_ombre(self):
        text = self.memory.call('hold', {'content': 'pineapple pizza evening', 'title': 'Pizza'})
        self.assertRegex(text, r'^新建→[0-9a-f]{12}$')
        memory_id = text.split('→')[1]
        found = self.memory.search_candidates('pineapple', 5)
        self.assertIn(memory_id, {row['id'] for row in found})
        tools = NativeMemoryTools(self.memory, 8192, model=Mock())
        names = {tool.name for tool in tools.tools}
        self.assertIn('trace', names)
        self.assertNotIn('dream', names)

    def test_pinned_and_importance_are_written_to_brain(self):
        text = self.memory.call('hold', {'content': 'always remember this', 'title': 'Core',
                                         'pinned': True, 'why_remembered': 'core promise'})
        memory_id = text.split('→')[1]
        with BrainRead(self.db) as reader:
            row = reader.memory(memory_id)
        self.assertEqual(row['pinned'], 1)
        self.assertEqual(row['importance'], 10)
        opening = self.memory.call('breath', {})
        self.assertIn('Core', opening)
        self.memory.call('trace', {'bucket_id': memory_id, 'pinned': False, 'importance': 4,
                                   'edit_reason': 'no longer a core promise'})
        with BrainRead(self.db) as reader:
            row = reader.memory(memory_id)
        self.assertEqual(row['pinned'], 0)
        self.assertEqual(row['importance'], 4)

    def test_metadata_trace_keeps_the_existing_vector(self):
        memory_id = self.memory.call('hold', {'content': 'metadata only body', 'title': 'Old'}).split('→')[1]
        with BrainRead(self.db) as reader:
            before = reader.all_vectors().get(memory_id)
        self.memory.call('trace', {'bucket_id': memory_id, 'title': 'New', 'importance': 7,
                                   'edit_reason': 'rename only'})
        with BrainRead(self.db) as reader:
            after = reader.all_vectors().get(memory_id)
            row = reader.memory(memory_id)
        self.assertIsNotNone(before)
        self.assertEqual(before, after)
        self.assertEqual(row['title'], 'New')
        self.assertEqual(row['importance'], 7)
        self.assertEqual(row['vector_state'], 'ready')

    def test_recall_meta_reads_pinned_and_importance_from_brain(self):
        memory_id = self.memory.call('hold', {'content': 'core promise', 'title': 'Core',
                                              'pinned': True,
                                              'why_remembered': 'core'}).split('→')[1]
        meta = self.memory._recall_snapshot(
            [(memory_id, '')], [], {'directory': False, 'dedup': False})[1][memory_id]
        self.assertEqual(meta['pinned'], 'true')
        self.assertEqual(meta['importance'], 10)
        self.memory.call('trace', {'bucket_id': memory_id, 'pinned': False, 'importance': 3,
                                   'edit_reason': 'not core anymore'})
        meta = self.memory._recall_snapshot(
            [(memory_id, '')], [], {'directory': False, 'dedup': False})[1][memory_id]
        self.assertEqual(meta['pinned'], '')
        self.assertEqual(meta['importance'], 3)
        raw = self.memory.raw_content_for(memory_id)
        self.assertIn('pinned: false', raw)
        self.assertIn('importance: 3', raw)

    def test_structured_opening_preserves_public_bytes_and_pinned_order_without_reparsing(self):
        from veil.brain.storage import brain_read

        low = self.memory.created_id(self.memory.call('hold', {
            'title': 'Plain', 'content': 'plain body', 'importance': 2}))
        pin = self.memory.created_id(self.memory.call('hold', {
            'title': 'Pinned', 'content': 'full pin [bucket_id:literal] inside the body', 'pinned': True}))
        hidden = self.memory.created_id(self.memory.call('hold', {
            'title': 'Pending', 'content': 'private story', 'pinned': True}))
        NativeMemoryTools(self.memory)._save_delete_request({
            'request_id': 'fixture-delete', 'memory_id': hidden, 'status': 'pending'})
        read = brain_read.connect_readonly
        with patch.object(brain_read, 'connect_readonly', wraps=read) as reads:
            self.memory.refresh_opening()
            self.assertEqual(reads.call_count, 1)
            self.assertEqual([row['id'] for row in self.memory.opening], [pin, low])
        text = self.memory.call('breath', {})
        self.assertEqual(text, f'[bucket_id:{pin}] Pinned\nfull pin [bucket_id:literal] inside the body'
                               f'\n\n[bucket_id:{low}] Plain\nplain body')
        with patch.object(self.memory.brain_authority, 'breath', side_effect=AssertionError('unexpected text round trip')), \
                patch.object(self.memory, 'search_candidates', return_value=[]):
            messages = self.memory.context('hello')
        self.assertIn('full pin [bucket_id:literal] inside the body', str(messages))
        self.assertNotIn(hidden, str(messages))
        self.assertEqual(self.memory.last_recall_debug['opening'], [pin, low])

    def test_context_uses_two_brain_snapshots_and_skips_optional_columns(self):
        from veil.brain.storage import brain_read
        first = self.memory.created_id(self.memory.call('hold', {'content': 'lantern trail', 'title': 'Lantern'}))
        second = self.memory.created_id(self.memory.call('hold', {'content': 'later bridge', 'title': 'Bridge'}))
        from veil.brain.memory_sidecar import Sidecar
        Sidecar(self.store, self.cfg.id, self.memory.budget.clock).link(first, second)
        hits = [row for row in self.memory.search_candidates('lantern', 5) if row['id'] == first]
        self.assertTrue(hits)
        connect = brain_read.connect_readonly
        for enabled in (False, True):
            statements = []

            def traced(*args, **kwargs):
                db = connect(*args, **kwargs)
                statements.append([])
                db.set_trace_callback(statements[-1].append)
                return db

            config = dict(self.memory.effective_recall_settings(), dedup=enabled, directory=enabled)
            with patch.object(brain_read, 'connect_readonly', side_effect=traced), \
                    patch.object(self.memory, 'effective_recall_settings', return_value=config), \
                    patch.object(self.memory, 'search_candidates', return_value=hits):
                self.memory.context('lantern', defer=True)
            item = next(item for item in self.memory._pending_recall['blocks'] if item['id'] == first)
            self.assertEqual('Bridge' in item['directory'], enabled)
            self.assertEqual(len(statements), 2, statements)
            self.assertTrue(all(sql[0] == 'BEGIN' for sql in statements))
            self.assertEqual(sum('FROM sidecar_state' in sql for sql in statements[1]), int(enabled))
            self.assertEqual(sum('FROM vectors' in sql for sql in statements[1]), int(enabled))

    def test_context_rechecks_pending_deletion_after_judge_and_recovers(self):
        marker = 'fixture lantern protected text'
        memory_id = self.memory.created_id(self.memory.call('hold', {'content': marker, 'title': 'Lantern', 'pinned': True}))
        self.memory.refresh_opening()
        judge = Mock(settings={'timeout_seconds': 2}, last_choice={'status': 'chosen'})
        self.memory.judge = judge

        def delete_during_judge(_query, pool, *_args, **_kwargs):
            self.assertIn(memory_id, dict(pool))
            NativeMemoryTools(self.memory)._save_delete_request({
                'request_id': 'r-late', 'memory_id': memory_id, 'status': 'pending'})
            return pool

        judge.choose.side_effect = delete_during_judge
        with patch.object(self.memory, 'search_candidates', return_value=[
                {'id': memory_id, 'title': 'Lantern', 'body': marker}]):
            messages = self.memory.context('lantern')
            self.assertNotIn(marker, str(messages))
            self.assertIn(memory_id, self.memory.native_hidden)
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("UPDATE delete_requests SET status='rejected' WHERE request_id='r-late'")
            judge.choose.side_effect = lambda _query, pool, *_args, **_kwargs: pool
            messages = self.memory.context('lantern')
            self.assertIn(marker, str(messages))
            self.assertNotIn(memory_id, self.memory.native_hidden)

    def test_context_uses_the_new_text_after_an_edit_during_judging(self):
        old = 'uncorrected lantern text'
        new = 'corrected private draft'
        memory_id = self.memory.created_id(self.memory.call('hold', {'content': old, 'title': 'Old title',
                                                                    'pinned': True}))
        self.memory.refresh_opening()
        hits = self.memory.search_candidates('lantern', 5)
        judge = Mock(settings={'timeout_seconds': 2}, last_choice={'status': 'chosen'})
        self.memory.judge = judge

        def edit_during_judge(_query, pool, *_args, **_kwargs):
            self.assertIn(old, dict(pool)[memory_id])
            ok, message = NativeMemoryTools(self.memory).panel_edit(
                memory_id, {'content': new, 'title': 'New title'})
            self.assertTrue(ok, message)
            return pool

        judge.choose.side_effect = edit_during_judge
        with patch.object(self.memory, 'search_candidates', return_value=hits):
            messages = str(self.memory.context('lantern'))
        self.assertIn(new, messages)
        self.assertIn('New title', messages)
        self.assertNotIn(old, messages)
        self.assertNotIn('Old title', messages)

    def test_context_withholds_failed_snapshot_without_caching_failure(self):
        from veil.brain.storage import brain_read
        marker = 'fixture lantern snapshot failure'
        memory_id = self.memory.created_id(self.memory.call('hold', {'content': marker, 'title': 'Lantern'}))
        hits = self.memory.search_candidates('lantern', 5)
        connect = brain_read.connect_readonly
        with patch.object(self.memory, 'search_candidates', return_value=hits):
            with patch.object(brain_read, 'connect_readonly',
                              side_effect=[connect(self.db), sqlite3.OperationalError('busy')]):
                messages = self.memory.context('lantern')
            self.assertNotIn(marker, str(messages))
            self.assertIn(memory_id, self.memory.native_hidden)
            self.assertIn(marker, str(self.memory.context('lantern')))
            self.assertNotIn(memory_id, self.memory.native_hidden)

    def test_keyword_only_fallback_works_when_configured_keyword_weight_is_zero(self):
        memory_id = self.memory.call('hold', {'content': 'unique keyword lantern', 'title': 'Lantern'}).split('→')[1]
        self.memory.retrieval_settings = {'backend': 'brain', 'weight_vector': 1.0,
                                          'weight_keyword': 0.0}
        self.memory._embedder = Mock()
        self.memory._embedder.embed.side_effect = RuntimeError('embedding down')
        found = self.memory.search_candidates('lantern', 5)
        self.assertIn(memory_id, {row['id'] for row in found})

    def test_archived_delete_request_does_not_leak_into_model_notes(self):
        memory_id = self.memory.call('hold', {'content': 'hidden secret', 'title': 'Hidden secret'}).split('→')[1]
        connection = sqlite3.connect(str(self.db))
        try:
            connection.execute("UPDATE memories SET bucket='archive', type='archived' WHERE id=?", (memory_id,))
            connection.commit()
        finally:
            connection.close()
        NativeMemoryTools(self.memory)._save_delete_request({
            'request_id': 'r-hidden', 'memory_id': memory_id, 'title': 'Hidden secret',
            'reason': 'private reason', 'status': 'pending'})
        tools = NativeMemoryTools(self.memory, 8192, model=Mock())
        notes = tools.process_pending_deletions(lambda _: 'y')
        self.assertEqual(notes, [])
        rows = self.memory._brain_read(lambda r: [__import__("json").loads(row[0]) for row in r.connection.execute("SELECT raw_json FROM delete_requests ORDER BY created_at")])
        self.assertEqual(rows[-1]['status'], 'rejected')

    def test_event_caches_follow_brain_updates(self):
        from veil.brain.event_memory import EventMemory
        events = EventMemory(self.memory)
        events._save_event_row('events', {
            'event_id': 'e-test', 'memory_id': 'm-own', 'title': 'Old', 'story': 'old story',
            'status': 'open', 'first_at': '2026-01-01', 'last_at': '2026-01-01',
            'source_memory_ids': ['m-source']})
        self.assertEqual(self.memory._event_stories(self.memory._brain_read(lambda reader: reader.recall_events()))['e-test']['story'], 'old story')
        self.assertIn('m-source', self.memory._event_ledger(self.memory._brain_read(lambda reader: reader.recall_events()))['owners'])
        events._save_event_row('events', {
            'event_id': 'e-test', 'memory_id': 'm-own', 'title': 'New', 'story': 'new story',
            'status': 'open', 'first_at': '2026-01-01', 'last_at': '2026-01-02',
            'source_memory_ids': ['m-source', 'm-source-2']})
        self.assertEqual(self.memory._event_stories(self.memory._brain_read(lambda reader: reader.recall_events()))['e-test']['story'], 'new story')
        self.assertIn('m-source-2', self.memory._event_ledger(self.memory._brain_read(lambda reader: reader.recall_events()))['owners'])

    def test_autonomous_delete_request_does_not_depend_on_tags(self):
        memory_id = self.memory.call('hold', {'content': 'delete me', 'title': 'Delete'}).split('→')[1]
        tools = NativeMemoryTools(self.memory, 8192, model=Mock())
        tools.autonomy_mode = True
        result = tools.invoke('trace', {'bucket_id': memory_id, 'delete': True,
                                        'delete_reason': 'duplicate'})
        self.assertEqual(result[1], '成功')
        rows = self.memory._brain_read(lambda r: [__import__("json").loads(row[0]) for row in r.connection.execute("SELECT raw_json FROM delete_requests ORDER BY created_at")])
        self.assertEqual(rows[-1]['status'], 'pending')
        tools.autonomy_mode = False
        tools.process_pending_deletions(lambda _: 'n')
        rows = self.memory._brain_read(lambda r: [__import__("json").loads(row[0]) for row in r.connection.execute("SELECT raw_json FROM delete_requests ORDER BY created_at")])
        self.assertEqual(rows[-1]['status'], 'rejected')
        self.assertIsNotNone(self.memory.raw_content_for(memory_id))

    def test_recall_judge_scans_brain_visibility_and_ignores_legacy_hidden(self):
        visible = self.memory.call('hold', {'content': 'visible blue lamp', 'title': 'Lamp'}).split('→')[1]
        legacy = self.memory.call('hold', {'content': 'hidden blue lamp', 'title': 'Hidden'}).split('→')[1]
        import struct
        blob = struct.pack('<2f', 1.0, 0.0)
        connection = sqlite3.connect(str(self.db))
        try:
            connection.execute('UPDATE memories SET is_hidden=1 WHERE id=?', (legacy,))
            for mid in (visible, legacy):
                connection.execute(
                    'INSERT OR REPLACE INTO vectors(memory_id,dim,vector,vector_sha256,updated_at) '
                    'VALUES(?,?,?,?,?)', (mid, 2, blob, 'x', 'now'))
            connection.commit()
        finally:
            connection.close()
        judge = RecallJudge(self.memory, self.cfg, Mock(), load_settings({}))
        ids = {key for key, _ in judge._vector_candidates([1.0, 0.0], set())}
        self.assertIn(visible, ids)
        self.assertIn(legacy, ids)


class BrainInitializationTests(unittest.TestCase):
    """P3-1: a fresh role initializes Brain; a lost existing database stops loudly."""

    def make(self, role='fresh'):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name + '/data')
        provider = {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': 1,
                    'output_cny_per_million': 2, 'cached_input_cny_per_million': 1}
        settings = {'model': 'fake-embedding', 'input_cny_per_million': '0', 'mode': 'native',
                    'base_url': 'https://example.invalid/v1',
                    'brain': {'write_authority': True, 'shadow': False},
                    'retrieval': {'backend': 'brain'}}
        self.cfg = Character(role, 'Example', 'persona', 20, 1024, provider, role, settings)
        return self.store.root / role

    def test_fresh_role_gets_an_empty_brain_database(self):
        role_dir = self.make()
        self.assertFalse(role_dir.exists())
        memory = Memory(self.cfg, self.store, Budget(self.store), Mock())
        self.addCleanup(memory.__exit__, None, None, None)
        self.assertTrue((role_dir / 'brain.db').is_file())
        with BrainRead(role_dir / 'brain.db') as reader:
            tables = {row[0] for row in reader.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn('memories', tables)
        self.assertIn('events', tables)
        self.assertEqual(memory.call('breath', {}), '')

    def test_fresh_role_can_start_after_tool_and_model_setup(self):
        role_dir = self.make()
        role_dir.mkdir(parents=True)
        (role_dir / 'models.json.lock').touch()
        (role_dir / 'capabilities.json').write_text('{"version": 1, "tools": []}', encoding='utf-8')
        with Memory(self.cfg, self.store, Budget(self.store), Mock()):
            self.assertTrue((role_dir / 'brain.db').is_file())

    def test_existing_role_without_brain_does_not_get_an_empty_database(self):
        role_dir = self.make('existing')
        role_dir.mkdir(parents=True)
        (role_dir / 'capabilities.json').write_text('{}', encoding='utf-8')
        (role_dir / 'chat.jsonl').write_text('{"text": "old"}\n', encoding='utf-8')
        with self.assertRaises(UserError):
            Memory(self.cfg, self.store, Budget(self.store), Mock())
        self.assertFalse((role_dir / 'brain.db').exists())

    def test_corrupt_brain_is_not_replaced(self):
        role_dir = self.make('broken')
        role_dir.mkdir(parents=True)
        path = role_dir / 'brain.db'
        path.write_bytes(b'not sqlite')
        with self.assertRaises(UserError):
            Memory(self.cfg, self.store, Budget(self.store), Mock())
        self.assertEqual(path.read_bytes(), b'not sqlite')
