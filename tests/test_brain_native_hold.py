"""P2-A: a real native hold behind the authority adapter writes Brain."""
import sqlite3
import json
from contextlib import closing
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from veil.brain.storage import brain_writer
from veil.brain.storage import veil_brain
from veil.brain.memory_agent import Memory
from veil.brain.event_memory import EventMemory
from veil.brain.memory_native import NativeMemoryTools
from veil.core.veil_agent import Budget, Character, Store


class FakeEmbedder:
    usage_tokens = None

    def embed(self, _text):
        return [0.5] * 1024


def tool(name):
    return SimpleNamespace(name=name, description='', inputSchema={'type': 'object'})


class NativeHoldAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name + '/data')
        self.db = self.store.root / 'fake' / 'brain.db'
        self.db.parent.mkdir(parents=True)
        connection = sqlite3.connect(str(self.db))
        connection.executescript(veil_brain.SCHEMA)
        brain_writer.ensure_schema(connection)
        self.target = brain_writer.create_memory(connection, {'body': 'target', 'title': 'T'},
                                                 embedder=lambda _: [0.5] * 1024)['memory_id']
        connection.close()
        provider = {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': 1,
                    'output_cny_per_million': 2, 'cached_input_cny_per_million': 1}
        settings = {'model': 'fake-embedding', 'input_cny_per_million': '0', 'mode': 'native',
                    'base_url': 'https://example.invalid/v1',
                    'brain': {'write_authority': True, 'shadow': False},
                    'retrieval': {'backend': 'brain'}}
        cfg = Character('fake', 'Example', 'persona', 20, 1024, provider, 'fake', settings)
        self.memory = Memory(cfg, self.store, Budget(self.store), Mock())
        self.memory._embedder = FakeEmbedder()
        self.addCleanup(self.memory.__exit__, None, None, None)
        self.tools = NativeMemoryTools(self.memory)

    def test_native_hold_saves_through_authority(self):
        result = self.tools._hold({'content': 'a new linked memory', 'title': 'New'})
        # When related candidates exist in Brain, hold presents them for review ('待选择');
        # sending the hold again confirms it as a distinct new memory and saves.
        if result[1] == '待选择':
            result = self.tools._hold({'content': 'a new linked memory', 'title': 'New'})
        self.assertIn(result[1], ('成功', '新建'))
        connection = sqlite3.connect(str(self.db))
        try:
            bodies = [row[0] for row in connection.execute(
                "SELECT body FROM memories WHERE body='a new linked memory'")]
            links = connection.execute('SELECT links_json FROM sidecar_state WHERE memory_id IN '
                                       '(SELECT id FROM memories WHERE body=?)',
                                       ('a new linked memory',)).fetchone()
        finally:
            connection.close()
        self.assertEqual(bodies, ['a new linked memory'])
        # A new memory has no "continues" link. Its save source is recorded in the same state row,
        # which is why the row can exist without links.
        self.assertTrue(links is None or links[0] == '[]')
        self.memory.last_recall_debug = {}
        recalled = self.memory.search_candidates('a new linked memory', 8)
        self.assertIn('a new linked memory', [row['body'] for row in recalled])

    def test_event_record_writes_brain_story_and_projection(self):
        self.store.append('fake/chat.jsonl', {
            'id': 'message-for-event', 'role': 'user',
            'content': 'Lan said the ferry bell sounded blue.',
            'time': '2026-11-25T10:00:00+08:00'})
        events = EventMemory(self.memory, settings={'enabled': True})
        events.record('we walked to the old harbour and talked about the ferry', 'Old harbour',
                      at='2026-11-25T10:05:00+08:00',
                      source={'message_ids': ['message-for-event']})
        rows = events.events()
        self.assertTrue(rows)
        event_id = next(iter(rows))
        detail = events.detail(event_id)
        self.assertTrue(detail and detail.get('story'))
        memory_id = rows[event_id]['memory_id']
        self.assertIn(memory_id, self.memory.command('/memory'))
        connection = sqlite3.connect(str(self.db))
        try:
            quote = connection.execute(
                'SELECT speaker,text FROM quotes WHERE memory_id=?', (memory_id,)).fetchone()
        finally:
            connection.close()
        self.assertEqual(quote, ('user', 'Lan said the ferry bell sounded blue.'))

    def _library_item(self, memory_id):
        from veil.brain.brain_p4_api import library
        hub = SimpleNamespace(chat=SimpleNamespace(cfg=self.memory.cfg, store=self.store,
                                                    memory=self.memory))
        return next(item for item in library(hub, {})['items']
                    if item['memory_id'] == memory_id)

    def test_event_card_shows_the_reason_saved_on_its_stage_without_migration(self):
        events = EventMemory(self.memory, settings={'enabled': True})
        reason = '她那天提起港口的钟声，我想记住这件事。'
        saved = events.record('we walked to the old harbour', 'Old harbour', why=reason)
        connection = sqlite3.connect(str(self.db))
        try:
            card_why = connection.execute('SELECT why_remembered FROM memories WHERE id=?',
                                          (saved['memory_id'],)).fetchone()[0]
        finally:
            connection.close()
        # The card row itself keeps no reason (no backfill); the existing stage holds the original words.
        self.assertEqual(card_why, '')
        self.assertEqual(self._library_item(saved['memory_id'])['why'], reason)
        # Lan's own why on the card always wins over the stage fallback.
        ok, message = self.tools.panel_edit(saved['memory_id'], {'why_remembered': 'Lan 手写的理由'})
        self.assertTrue(ok, message)
        self.assertEqual(self._library_item(saved['memory_id'])['why'], 'Lan 手写的理由')

    def test_event_cards_without_a_real_reason_stay_blank_and_are_not_joined(self):
        events = EventMemory(self.memory, settings={'enabled': True})
        blanks = [events.record('no reason', 'Blank', why='')['memory_id'],
                  events.record('tidy flow', 'Tidy', why='经历整理')['memory_id'],
                  events.record('tidy rewrite', 'Tidy rewrite', why='经历整理：按后来的变化重写')['memory_id']]
        self.assertEqual([self._library_item(mid)['why'] for mid in blanks], ['', '', ''])
        first = events.record('part one', 'Two reasons', why='经历整理让我想起第一个理由')
        events.record('part two', 'Two reasons', why='第二个理由', event_id=first['event_id'])
        # One event's stages must not be concatenated into one made-up original sentence.
        self.assertEqual(self._library_item(first['memory_id'])['why'], '经历整理让我想起第一个理由')

    def test_card_reason_uses_latest_active_event_and_skips_non_object_stage(self):
        events = EventMemory(self.memory, settings={'enabled': True})
        active = events.record('active', 'Active', why='正确的理由')
        older = events.record('older', 'Older', why='较旧的理由')
        merged = events.record('merged', 'Merged', why='错误的理由')
        with closing(sqlite3.connect(str(self.db))) as conn, conn:
            conn.execute("UPDATE events SET last_at='2026-12-11T01:00:00Z' WHERE event_id=?",
                         (active['event_id'],))
            conn.execute("UPDATE events SET memory_id=?, last_at='2000' WHERE event_id=?",
                         (active['memory_id'], older['event_id']))
            conn.execute("UPDATE events SET memory_id=?, last_at='2999', status='merged' WHERE event_id=?",
                         (active['memory_id'], merged['event_id']))
            conn.execute("INSERT INTO event_stages (stage_id,event_id,at,state,ord,payload_json) "
                         "VALUES ('fixture-shape',?,'2000','committed',-1,'[]')", (active['event_id'],))
        self.assertEqual(self._library_item(active['memory_id'])['why'], '正确的理由')

    def test_panel_lock_edit_and_delete_work_against_brain(self):
        payload, state, _ = self.tools.invoke('memory_read', {'memory_id': self.target})
        self.assertEqual(state, '成功')
        self.assertEqual(json.loads(payload)['memory_id'], self.target)
        ok, _ = self.tools.panel_lock(self.target, True)
        self.assertTrue(ok)
        ok, _ = self.tools.panel_edit(self.target, {'content': 'edited on page'})
        self.assertTrue(ok)
        ok, _ = self.tools.panel_delete(self.target)
        self.assertTrue(ok)
        connection = sqlite3.connect(str(self.db))
        try:
            self.assertIsNone(connection.execute('SELECT 1 FROM memories WHERE id=?',
                                                 (self.target,)).fetchone())
        finally:
            connection.close()

    def test_erase_removes_brain_content_and_keeps_a_tombstone(self):
        self.assertTrue(self.memory.erase(self.target))
        connection = sqlite3.connect(str(self.db))
        try:
            self.assertIsNone(connection.execute('SELECT 1 FROM memories WHERE id=?',
                                                 (self.target,)).fetchone())
            self.assertIsNotNone(connection.execute('SELECT 1 FROM tombstones WHERE memory_id=?',
                                                    (self.target,)).fetchone())
        finally:
            connection.close()

    def test_native_trace_updates_brain_and_keeps_a_version(self):
        result = self.tools._trace({'bucket_id': self.target, 'content': 'changed body'}, None)
        self.assertIn('成功', result[1])
        connection = sqlite3.connect(str(self.db))
        try:
            body = connection.execute('SELECT body FROM memories WHERE id=?', (self.target,)).fetchone()[0]
            versions = connection.execute('SELECT old_content FROM versions WHERE memory_id=?',
                                          (self.target,)).fetchall()
        finally:
            connection.close()
        self.assertEqual(body, 'changed body')
        self.assertIn('target', versions[0][0])


if __name__ == '__main__':
    unittest.main()
