"""P2-A: a real native hold behind the authority adapter writes Brain."""
import sqlite3
from contextlib import closing
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_p3_1_brain_only import BrainFixture
from veil.brain.event_memory import EventMemory
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools


class NativeHoldAuthorityTests(BrainFixture):
    def setUp(self):
        super().setUp()
        self.tools = NativeMemoryTools(self.memory)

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
        self.assertEqual(detail['memory_id'], memory_id)
        evidence = [r for stage in detail['stages'] for r in stage['evidence']]
        self.assertIn(('user', 'message-for-event', 'Lan said the ferry bell sounded blue.'),
                      [(r.get('outer_sender'), r.get('message_id'), r['text']) for r in evidence])

    def test_startup_recovers_uncommitted_hold_with_event_model_disabled(self):
        from test_native_memory import fixture_event_append
        self.cfg.memory['events'] = {'enabled': False}
        fixture_event_append(self.memory, 'event-stages', {
            'stage_id': 's-legacy-pending',
            'event_id': 'ev-legacy-pending',
            'event_row': {'event_id': 'ev-legacy-pending', 'title': 'Ferry', 'status': 'open'},
            'at': '2026-11-25T10:05:00+08:00',
            'saved_at': '2026-11-25T10:05:00+08:00',
            'title': 'Ferry',
            'text': 'The ferry bell sounded blue.',
            'state': 'pending',
            'why': 'interrupted write',
        })
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute('SELECT state FROM event_stages').fetchall(), [('pending',)])

        with Memory(self.cfg, self.store, self.memory.budget, self.memory.model) as reopened:
            reopened._embedder = self.memory._embedder
            tools = NativeMemoryTools(reopened)
            with closing(sqlite3.connect(self.db)) as db:
                self.assertEqual(db.execute('SELECT state FROM event_stages').fetchall(), [('committed',)])
            event = next(iter(tools.events.events().values()))
            self.assertIn('The ferry bell sounded blue.', reopened.content_for(event['memory_id']))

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

if __name__ == '__main__':
    unittest.main()
