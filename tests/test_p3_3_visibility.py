"""P3-3: legacy hidden rows become normal; archived lifecycle and page groups remain coherent."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from veil.brain.storage import brain_events
from veil.brain.storage import brain_writer
from veil.brain.storage import veil_brain
from veil.brain.storage.brain_read import BrainRead
from veil.core.veil_agent import Store


class VisibilityInvariantTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'data')
        self.role_dir = self.store.root / 'fake'
        self.role_dir.mkdir(parents=True)
        self.db = self.role_dir / 'brain.db'
        connection = sqlite3.connect(str(self.db))
        try:
            connection.executescript(veil_brain.SCHEMA)
            brain_writer.ensure_schema(connection)
            brain_events.ensure_schema(connection)
            brain_writer.refresh_digest(connection)
        finally:
            connection.close()

    def _create(self, body, **values):
        connection = sqlite3.connect(str(self.db))
        try:
            row = brain_writer.create_memory(connection, {'body': body,
                                                          'title': body[:20]}, embedder=None)
            if values:
                columns = ', '.join('%s=?' % key for key in values)
                connection.execute('UPDATE memories SET %s WHERE id=?' % columns,
                                   (*values.values(), row['memory_id']))
                brain_writer.refresh_digest(connection)
            return row['memory_id']
        finally:
            connection.close()

    def test_normal_archive_and_panel_have_no_hidden_field(self):
        archived = self._create('normal archived', bucket='archive', type='archived')
        normal = self._create('normal memory')
        with BrainRead(self.db) as reader:
            entries = reader.panel_entries(limit=100)
        self.assertTrue(entries)
        self.assertTrue(all('hidden' not in entry for entry in entries))
        self.assertIn(normal, {entry['memory_id'] for entry in entries})
        self.assertIn(archived, {entry['memory_id'] for entry in entries})

    def test_pending_delete_stays_unreadable_after_hidden_removal(self):
        from unittest.mock import Mock
        from veil.brain.memory_agent import Memory
        from veil.core.veil_agent import Budget, Character
        memory_id = self._create('pending runtime')
        connection = sqlite3.connect(str(self.db))
        try:
            connection.execute(
                "INSERT INTO delete_requests(request_id,memory_id,reason,status) "
                "VALUES('r2',?,'reason','pending')", (memory_id,))
            brain_writer.refresh_digest(connection)
        finally:
            connection.close()
        provider = {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': 1,
                    'output_cny_per_million': 2, 'cached_input_cny_per_million': 1}
        cfg = Character('fake', 'Example', 'persona', 20, 1024, provider, 'fake',
                        {'model': 'fake-embedding', 'input_cny_per_million': '0',
                         'mode': 'native', 'events': {'enabled': False}})
        memory = Memory(cfg, self.store, Budget(self.store), Mock())
        try:
            self.assertFalse(memory.refresh_visibility(memory_id))
            self.assertTrue(memory.is_hidden(memory_id))
            self.assertNotIn('pending runtime', memory.brain_authority.breath())
            with BrainRead(self.db) as reader:
                self.assertTrue(reader.memory(memory_id)['delete_pending'])
                self.assertTrue(any(entry['memory_id'] == memory_id
                                    and entry['delete_pending']
                                    for entry in reader.panel_entries()))
        finally:
            memory.__exit__(None, None, None)

    def test_autonomous_delete_request_reaches_lan_and_approval_removes(self):
        from unittest.mock import Mock
        from veil.brain.memory_agent import Memory
        from veil.brain.memory_native import NativeMemoryTools
        from veil.core.veil_agent import Budget, Character
        rejected_id = self._create('keep after rejection')
        approved_id = self._create('remove after approval')
        connection = sqlite3.connect(str(self.db))
        try:
            connection.execute(
                "INSERT INTO delete_requests(request_id,memory_id,reason,status,raw_json) "
                "VALUES('r-reject',?,'not now','pending',?)",
                (rejected_id, json.dumps({'request_id': 'r-reject', 'memory_id': rejected_id,
                                          'reason': 'not now', 'status': 'pending'})))
            connection.execute(
                "INSERT INTO delete_requests(request_id,memory_id,reason,status,raw_json) "
                "VALUES('r-approve',?,'duplicate','pending',?)",
                (approved_id, json.dumps({'request_id': 'r-approve', 'memory_id': approved_id,
                                          'reason': 'duplicate', 'status': 'pending'})))
            brain_writer.refresh_digest(connection)
        finally:
            connection.close()
        provider = {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': 1,
                    'output_cny_per_million': 2, 'cached_input_cny_per_million': 1}
        cfg = Character('fake', 'Example', 'persona', 20, 1024, provider, 'fake',
                        {'model': 'fake-embedding', 'input_cny_per_million': '0',
                         'mode': 'native', 'events': {'enabled': False}})
        memory = Memory(cfg, self.store, Budget(self.store), Mock())
        try:
            prompts = []
            notes = NativeMemoryTools(memory).process_pending_deletions(
                lambda prompt: prompts.append(prompt) or ('n' if rejected_id in prompt else 'y'))
            self.assertTrue(any(rejected_id in prompt for prompt in prompts), notes)
            self.assertTrue(any(approved_id in prompt for prompt in prompts), notes)
            rows = {row['request_id']: row for row in memory._brain_read(lambda r: [__import__("json").loads(row[0]) for row in r.connection.execute("SELECT raw_json FROM delete_requests ORDER BY created_at")])}
            self.assertEqual(rows['r-reject']['status'], 'rejected')
            self.assertEqual(rows['r-approve']['status'], 'approved')
            # Rejected request must leave the memory visible and recall-eligible again.
            self.assertTrue(memory.refresh_visibility(rejected_id))
            self.assertFalse(memory.is_hidden(rejected_id))
            # Approved request must actually remove it.
            self.assertFalse(memory.refresh_visibility(approved_id))
            self.assertTrue(memory.is_hidden(approved_id))
        finally:
            memory.__exit__(None, None, None)

    def test_trace_pending_delete_can_be_approved_even_while_request_is_pending(self):
        # Regression guard for the is_hidden(delete_pending) conflict: the pending flag itself
        # must not make process_pending_deletions reject the request before Lan sees it.
        from unittest.mock import Mock
        from veil.brain.memory_agent import Memory
        from veil.brain.memory_native import NativeMemoryTools
        from veil.core.veil_agent import Budget, Character
        memory_id = self._create('pending approval')
        connection = sqlite3.connect(str(self.db))
        try:
            connection.execute(
                "INSERT INTO delete_requests(request_id,memory_id,reason,status,raw_json) "
                "VALUES('r-pending',?,'reason','pending',?)",
                (memory_id, json.dumps({'request_id': 'r-pending', 'memory_id': memory_id,
                                        'title': 'pending approval', 'reason': 'reason',
                                        'status': 'pending'})))
            brain_writer.refresh_digest(connection)
        finally:
            connection.close()
        provider = {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': 1,
                    'output_cny_per_million': 2, 'cached_input_cny_per_million': 1}
        cfg = Character('fake', 'Example', 'persona', 20, 1024, provider, 'fake',
                        {'model': 'fake-embedding', 'input_cny_per_million': '0',
                         'mode': 'native', 'events': {'enabled': False}})
        memory = Memory(cfg, self.store, Budget(self.store), Mock())
        try:
            self.assertFalse(memory.refresh_visibility(memory_id))
            prompts = []
            notes = NativeMemoryTools(memory).process_pending_deletions(
                lambda prompt: prompts.append(prompt) or 'n')
            self.assertTrue(prompts, notes)
            self.assertIn('pending approval', prompts[0])
            self.assertTrue(memory.refresh_visibility(memory_id))
        finally:
            memory.__exit__(None, None, None)


class PageContractTests(unittest.TestCase):
    def test_page_uses_brain_library_without_legacy_groups(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / 'desktop' / 'chat.html').read_text(encoding='utf-8')
        js = '\n'.join(
            (root / 'desktop' / name).read_text(encoding='utf-8')
            for name in ('workspace-memory-editors.js', 'workspace-brain.js')
        )
        self.assertNotIn('data-memory-group=', html)
        self.assertIn('mountMemoryLibraryAddon', js)
        self.assertIn('/api/memory/library?', js)
        self.assertIn("['archived', '状态: 已归档']", js)

    def test_native_trace_schema_no_longer_offers_a_hide_argument(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / 'veil' / 'brain' / 'memory_native.py').read_text(encoding='utf-8')
        schema = source.split('trace_schema', 1)[1][:3000] if 'trace_schema' in source else source
        self.assertNotIn("'dont_surface': {'type': 'boolean'", schema)


if __name__ == '__main__':
    unittest.main()
