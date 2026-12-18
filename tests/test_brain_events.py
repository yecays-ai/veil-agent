"""Legacy event startup migration preserves full story/stage storage. Fictional data only."""
import json
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path

from veil.brain.storage import brain_events, brain_writer, veil_brain
from veil.brain.storage.brain_migrate import migrate_role


class EventStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = SimpleNamespace(root=Path(self.temp.name))
        self.root = self.store.root / 'fake'
        self.root.mkdir()
        self.db = self.root / 'brain.db'
        connection = sqlite3.connect(self.db)
        connection.executescript(veil_brain.SCHEMA)
        brain_writer.refresh_digest(connection)
        connection.close()
        self.events = self.root / 'events.jsonl'
        self.stages = self.root / 'event-stages.jsonl'
        rows = [{'event_id': 'V01', 'memory_id': 'M1', 'title': 'A day',
                 'story': 'The whole story.', 'status': 'closed', 'first_at': 't1',
                 'last_at': 't2', 'story_source': 'curator', 'confidence': 0.8,
                 'approved': True, 'created_at': 'c', 'updated_at': 'u',
                 'related_events': ['V02'], 'previous_events': ['V00'],
                 'source_parts': [{'part': 1}], 'sources': [{'memory_id': 'M1'}],
                 'import_baseline': False, 'import_signature': 'sig',
                 'a_field_from_the_future': {'kept': True}}]
        stages = [{'stage_id': 'S1', 'event_id': 'V01', 'at': 't1', 'state': 'open',
                   'text': 'first stage', 'facts': ['fact one'], 'event_row': {'kept': True}},
                  {'stage_id': 'S2', 'event_id': 'V01', 'at': 't2', 'state': 'closed',
                   'text': 'second stage', 'facts': []}]
        self.events.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
        self.stages.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in stages) + '\n', encoding='utf-8')

    def test_migration_is_lossless_idempotent_and_ordered(self):
        self.assertEqual(migrate_role(self.store, 'fake')['migrated_files'], 2)
        self.assertEqual(migrate_role(self.store, 'fake')['migrated_files'], 0)
        self.assertFalse(self.events.exists())
        self.assertFalse(self.stages.exists())
        connection = sqlite3.connect(self.db)
        try:
            item = brain_events.read_event(connection, 'V01')
            self.assertEqual(brain_events.read_rows(connection, 'event-stages')[0]['event_row'], {'kept': True})
        finally:
            connection.close()
        self.assertEqual(item['story'], 'The whole story.')
        self.assertEqual(item['sources'], [{'memory_id': 'M1'}])
        self.assertEqual([stage['stage_id'] for stage in item['stages']], ['S1', 'S2'])
        self.assertEqual([stage['text'] for stage in item['stages']], ['first stage', 'second stage'])
        self.assertEqual(item['payload']['a_field_from_the_future'], {'kept': True})

if __name__ == '__main__':
    unittest.main()
