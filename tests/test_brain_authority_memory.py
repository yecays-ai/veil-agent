"""P2-A: a real Memory instance writes to Brain when authority is on, without Ombre."""
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from unittest.mock import Mock

from veil.brain.brain_p4_api import library
from veil.brain.storage import brain_events, brain_writer
from veil.brain.storage import veil_brain
from veil.brain.memory_agent import Memory
from veil.core.veil_agent import Budget, Character, Store


class FakeEmbedder:
    usage_tokens = None

    def embed(self, _text):
        return [0.4] * 1024


class MemoryAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name + '/data')
        self.db = self.store.root / 'fake' / 'brain.db'
        self.db.parent.mkdir(parents=True)
        connection = sqlite3.connect(str(self.db))
        connection.executescript(veil_brain.SCHEMA)
        brain_writer.ensure_schema(connection)
        brain_events.ensure_schema(connection)
        brain_writer.refresh_digest(connection)
        connection.close()
        provider = {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': 1,
                    'output_cny_per_million': 2, 'cached_input_cny_per_million': 1}
        settings = {'model': 'fake-embedding', 'input_cny_per_million': '0', 'mode': 'native',
                    'base_url': 'https://example.invalid/v1',
                    'brain': {'write_authority': True, 'shadow': False}}
        cfg = Character('fake', 'Example', 'persona', 20, 1024, provider, 'fake', settings)
        self.memory = Memory(cfg, self.store, Budget(self.store), Mock())
        self.memory._embedder = FakeEmbedder()
        self.addCleanup(self.memory.__exit__, None, None, None)

    def test_is_hidden_ignores_legacy_dont_surface(self):
        connection = sqlite3.connect(str(self.db))
        try:
            row = brain_writer.create_memory(connection, {'body': 'surface off'}, embedder=None)
            connection.execute('UPDATE memories SET dont_surface=1 WHERE id=?', (row['memory_id'],))
            connection.commit()
        finally:
            connection.close()
        self.assertFalse(self.memory.is_hidden(row['memory_id']))
        self.assertTrue(self.memory.refresh_visibility(row['memory_id']))

    def test_brain_search_failure_returns_empty_and_records_diagnostic(self):
        self.memory.last_recall_debug = {}
        self.memory.retrieval_settings = {'backend': 'brain', 'weight_vector': 0.65,
                                         'weight_keyword': 0.35}
        with patch('veil.brain.memory_agent.brain_retrieval_search', side_effect=RuntimeError('down')):
            self.assertEqual(self.memory.search_candidates('anything', 5), [])
        self.assertEqual(self.memory.last_recall_debug['retrieval']['failed'], 'RuntimeError')

    def test_hold_writes_brain_and_is_parseable(self):
        text = self.memory.call('hold', {'content': 'saved through authority', 'title': 'T'})
        self.assertRegex(text, r'^新建→[0-9a-f]{12}$')
        memory_id = text.split('→')[1]
        connection = sqlite3.connect(str(self.db))
        try:
            row = connection.execute('SELECT body,vector_state FROM memories WHERE id=?',
                                     (memory_id,)).fetchone()
        finally:
            connection.close()
        self.assertEqual(row[0], 'saved through authority')
        self.assertEqual(row[1], 'ready')

    def test_archive_page_reads_brain_not_stale_vault(self):
        """P2-B: after the switch the vault archive is an old Ombre copy; the page must read Brain."""
        from veil.brain.memory_native import NativeMemoryTools
        connection = sqlite3.connect(str(self.db))
        try:
            created = brain_writer.create_memory(
                connection, {'body': 'archived through brain', 'title': 'Archived Brain',
                             'bucket': 'archive', 'type': 'archived'}, embedder=None)
        finally:
            connection.close()
        stale = self.store.root / 'fake' / 'memory' / 'archive'
        stale.mkdir(parents=True)
        (stale / 'old.md').write_text('---\nid: stale\n---\nstale row\n', encoding='utf-8')
        hub = SimpleNamespace(chat=SimpleNamespace(cfg=self.memory.cfg, store=self.store, memory=self.memory))
        rows = library(hub, {'status': ['archived']})['items']
        ids = [row['memory_id'] for row in rows]
        self.assertIn(created['memory_id'], ids)
        self.assertNotIn('stale', ids)
        self.assertEqual(next(row for row in rows if row['memory_id'] == created['memory_id'])['body'],
                         'archived through brain')

    def test_lan_can_archive_and_restore_a_memory_through_brain(self):
        from veil.brain.memory_native import NativeMemoryTools
        text = self.memory.call('hold', {'content': 'archivable memory', 'title': 'Arch'})
        memory_id = text.split('→')[1]
        tools = NativeMemoryTools(self.memory)
        ok, message = tools.panel_archive(memory_id)
        self.assertTrue(ok, message)
        hub = SimpleNamespace(chat=SimpleNamespace(cfg=self.memory.cfg, store=self.store, memory=self.memory))
        self.assertIn(memory_id, [row['memory_id'] for row in library(hub, {'status': ['archived']})['items']])
        ok, message = tools.panel_unarchive(memory_id)
        self.assertTrue(ok, message)
        self.assertNotIn(memory_id, [row['memory_id'] for row in library(hub, {'status': ['archived']})['items']])

    def test_panel_edit_refuses_a_stale_hash_and_saves_with_the_current_one(self):
        from veil.brain.memory_native import NativeMemoryTools
        text = self.memory.call('hold', {'content': 'hash me', 'title': 'H'})
        memory_id = text.split('→')[1]
        tools = NativeMemoryTools(self.memory)
        entry = next(item for item in library(SimpleNamespace(chat=SimpleNamespace(cfg=self.memory.cfg, store=self.store, memory=self.memory)), {})['items']
                     if item['memory_id'] == memory_id)
        ok, message = tools.panel_edit(memory_id, {'content': 'new body'},
                                       expected_sha256='0' * 64)
        self.assertFalse(ok)
        self.assertIn('更新', message)
        self.assertEqual('hash me', self.memory.content_for(memory_id))
        ok, message = tools.panel_edit(memory_id, {'content': 'new body'},
                                       expected_sha256=entry['sha256'])
        self.assertTrue(ok, message)
        self.assertEqual('new body', self.memory.content_for(memory_id))

    def test_atomic_edit_archives_the_raw_markdown_for_title_restore(self):
        from veil.brain.memory_native import NativeMemoryTools
        text = self.memory.call('hold', {'content': 'old body', 'title': 'Old Title'})
        memory_id = text.split('→')[1]
        tools = NativeMemoryTools(self.memory)
        entry = next(item for item in library(SimpleNamespace(chat=SimpleNamespace(cfg=self.memory.cfg, store=self.store, memory=self.memory)), {})['items']
                     if item['memory_id'] == memory_id)
        ok, message = tools.panel_edit(memory_id, {'content': 'new body', 'title': 'New Title'},
                                       expected_sha256=entry['sha256'])
        self.assertTrue(ok, message)
        connection = sqlite3.connect(str(self.db))
        try:
            archived = connection.execute(
                'SELECT old_content FROM versions WHERE memory_id=? ORDER BY seq DESC LIMIT 1',
                (memory_id,)).fetchone()[0]
        finally:
            connection.close()
        self.assertIn('Old Title', archived)
        self.assertIn('old body', archived)
        pages = tools.panel_versions(memory_id)
        self.assertEqual('Old Title', pages[0]['title'])

    def test_library_exposes_the_same_sha_as_the_edit_lock(self):
        from veil.brain.brain_p4_api import memory_sha256
        text = self.memory.call('hold', {'content': 'hash me', 'title': 'H'})
        memory_id = text.split('→')[1]
        hub = SimpleNamespace(chat=SimpleNamespace(cfg=self.memory.cfg, store=self.store,
                                                    memory=self.memory))
        entry = next(item for item in library(hub, {})['items']
                     if item['memory_id'] == memory_id)
        self.assertEqual(memory_sha256(hub, memory_id), entry['sha256'])

    def test_one_brain_edit_archives_exactly_one_version_with_its_reason(self):
        from veil.brain.memory_native import NativeMemoryTools
        text = self.memory.call('hold', {'content': 'first body', 'title': 'T'})
        memory_id = text.split('→')[1]
        reason = 'Lan edited this memory in the memory page.'
        tools = NativeMemoryTools(self.memory)
        result, state, _ = tools.invoke('trace', {'bucket_id': memory_id, 'content': 'second body',
                                                  'edit_reason': reason})
        self.assertEqual('成功', state, result)
        connection = sqlite3.connect(str(self.db))
        try:
            rows = connection.execute('SELECT operation_reason,old_content FROM versions '
                                      'WHERE memory_id=? ORDER BY seq', (memory_id,)).fetchall()
        finally:
            connection.close()
        self.assertEqual(1, len(rows))
        self.assertEqual(reason, rows[0][0])
        self.assertIn('first body', rows[0][1])


if __name__ == '__main__':
    unittest.main()
