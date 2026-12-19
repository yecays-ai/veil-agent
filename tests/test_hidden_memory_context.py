"""P3-3: legacy hidden markers no longer hide a memory; archived/deleted lifecycle still does."""
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from test_memory import seed_brain_memory
from veil.core.veil_agent import Budget, Character, Chat, Store


class LegacyHiddenContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'data')
        provider = {'model': 'fake', 'max_input_tokens': 20000,
                    'input_cny_per_million': Decimal(2), 'output_cny_per_million': Decimal(8),
                    'cached_input_cny_per_million': Decimal(1)}
        self.cfg = Character('fake', 'Example', 'fictional persona', 20, 1024, provider, 'fake',
                             {'model': 'fake-embedding', 'input_cny_per_million': '0.07', 'mode': 'native',
                              'recall': {'cooldown_turns': 0}})
        self.memory = self.open()
        self.store.append('fake/chat.jsonl', {'role': 'user', 'content': 'fictional chat'})
        self.history = (self.store.root / 'fake' / 'chat.jsonl').read_bytes()
        seed_brain_memory(self.memory, 'legacy', 'FICTIONAL_LEGACY_HIDDEN_MARKER query', title='Legacy')
        seed_brain_memory(self.memory, 'normal', 'FICTIONAL_VISIBLE_MARKER query', title='Normal')
        self.memory.refresh_opening()

    def open(self):
        memory = Memory(self.cfg, self.store, Budget(self.store), Mock())
        memory.embedder = lambda: None
        self.addCleanup(memory.__exit__, None, None, None)
        return memory

    def context(self, memory=None):
        return '\n'.join(row['content'] for row in (memory or self.memory).context('fictional query'))

    def tearDown(self):
        self.assertEqual((self.store.root / 'fake' / 'chat.jsonl').read_bytes(), self.history)

    def _update_brain_row(self, memory_id, **fields):
        conn = sqlite3.connect(str(self.memory.brain_authority.db_path), timeout=30)
        try:
            cols = ', '.join(f'{k} = ?' for k in fields)
            conn.execute(f'UPDATE memories SET {cols} WHERE id = ?', (*fields.values(), memory_id))
            conn.commit()
        finally:
            conn.close()

    def test_a_removed_hide_tool_argument_cannot_hide_a_memory(self):
        native = NativeMemoryTools(self.memory)
        native._trace({'bucket_id': 'legacy', 'dont_surface': True}, None)
        self.assertFalse(self.memory.is_hidden('legacy'))
        self.assertIn('FICTIONAL_LEGACY_HIDDEN_MARKER', self.context())

    def test_archived_tombstone_and_deleted_still_fail_closed(self):
        for label, fields in (
            ('type: archived', {'type': 'archived', 'is_deleted': 0, 'is_tombstone': 0}),
            ('deleted_at: 2026-10-21', {'type': 'dynamic', 'is_deleted': 1, 'is_tombstone': 0}),
            ('tombstone: true', {'type': 'dynamic', 'is_deleted': 0, 'is_tombstone': 1}),
        ):
            with self.subTest(metadata=label):
                self._update_brain_row('legacy', **fields)
                self.assertNotIn('FICTIONAL_LEGACY_HIDDEN_MARKER', self.context())

    def test_deletion_pending_state_is_still_excluded(self):
        conn = sqlite3.connect(str(self.memory.brain_authority.db_path), timeout=30)
        try:
            conn.execute(
                "INSERT INTO delete_requests(request_id, memory_id, reason, status, created_at, raw_json) "
                "VALUES ('req-1', 'legacy', 'test', 'pending', '2026-10-21T00:00:00', '{}')"
            )
            conn.commit()
        finally:
            conn.close()
        from veil.brain.storage.brain_read import BrainRead
        self.assertNotIn('FICTIONAL_LEGACY_HIDDEN_MARKER', self.context())
        self.assertFalse(self.memory.refresh_visibility('legacy'))
        self.assertTrue(self.memory.is_hidden('legacy'))
        self.assertNotIn('legacy', {row['id'] for row in self.memory.brain_authority.opening_rows()})
        with BrainRead(self.memory.brain_authority.db_path) as reader:
            self.assertTrue(reader.memory('legacy')['delete_pending'])
            self.assertTrue(next(r for r in reader.panel_entries() if r['memory_id'] == 'legacy')['delete_pending'])

    def test_actual_model_request_keeps_legacy_hidden_marker(self):
        self._update_brain_row('legacy', dont_surface=1)
        self.assertTrue(self.memory.refresh_visibility('legacy'))
        self.assertFalse(self.memory.is_hidden('legacy'))
        chat_store = Store(Path(self.temp.name) / 'chat-copy')
        model = Mock(return_value=('fictional reply', 100, 20, 0))
        chat = Chat(self.cfg, chat_store, Budget(chat_store), model, self.memory)
        chat.send('fictional first query')
        sent = '\n'.join(row['content'] for row in model.call_args.args[0])
        self.assertIn('FICTIONAL_LEGACY_HIDDEN_MARKER', sent)
        self.assertIn('FICTIONAL_VISIBLE_MARKER', sent)

    def test_visible_dynamic_memory_has_no_visibility_notices(self):
        seed_brain_memory(self.memory, 'linked', 'FICTIONAL_LINKED', mtype='dynamic')
        self.assertTrue(self.memory.refresh_visibility('linked'))
        self.assertEqual(self.memory.notices(), [])

    def test_unreadable_metadata_is_still_withheld(self):
        from veil.brain.storage.brain_read import BrainRead
        with patch.object(BrainRead, 'memories', side_effect=RuntimeError('unreadable')):
            self.assertNotIn('FICTIONAL_VISIBLE_MARKER', self.context())
        self.assertTrue(self.memory.notices())


if __name__ == '__main__':
    unittest.main()
