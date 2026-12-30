"""Current event ledgers are SQLite-only; an older file must not overwrite them."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing

from veil.brain.storage import brain_events, brain_writer
from veil.brain.storage.brain_authority import initialize
from veil.brain.storage.brain_migrate import migrate_role
from veil.core.veil_agent import Store


class EventLedgerTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()) + '/data')
        self.role = self.store.root / 'fiction'
        initialize(self.role / 'brain.db')

    def test_current_rows_preserve_order_and_legacy_files_do_not_overwrite(self):
        path = self.role / 'brain.db'
        proof = {'kind': 'chat', 'text': 'proof'}
        with closing(brain_writer.connect_write(path)) as db, brain_writer._write_tx(db):
            for row in (proof, proof, {'kind': 'chat', 'text': 'different'}):
                brain_events.append_ledger(db, 'stage-evidence', row)
        migrate_role(self.store, 'fiction')
        with closing(sqlite3.connect(path)) as db:
            expected = brain_events.read_ledger(db, 'stage-evidence')
            self.assertEqual(expected, [proof, proof, {'kind': 'chat', 'text': 'different'}])
        for name in ('events.jsonl', 'event-stages.jsonl', *brain_events.EVENT_LEDGER_FILES,
                     brain_events.EVENT_STATE_FILE, 'memory/_agent/write-reconciliation.jsonl'):
            with self.subTest(name=name):
                file = self.role / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(json.dumps(proof), encoding='utf-8')
                before = path.read_bytes()
                with self.assertRaisesRegex(ValueError, '55d371f5'):
                    migrate_role(self.store, 'fiction')
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(file.read_text(encoding='utf-8'), json.dumps(proof))
                file.unlink()

    def test_unprepared_story_or_raw_card_requires_upgrade(self):
        path = self.role / 'brain.db'
        with closing(brain_writer.connect_write(path)) as db, brain_writer._write_tx(db):
            brain_writer.apply_create_memory(db, {'id': 'm1', 'body': 'Original', 'title': 'Story'})
            brain_events.upsert_event(db, {'event_id': 'e1', 'memory_id': 'm1', 'status': 'open',
                                          'story': 'original', 'story_pending': True}, commit=False, ensure=False)
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, '55d371f5'):
            migrate_role(self.store, 'fiction')
        self.assertEqual(path.read_bytes(), before)
        with closing(brain_writer.connect_write(path)) as db, brain_writer._write_tx(db):
            db.execute("UPDATE events SET payload_json=json_remove(payload_json,'$.story_pending')")
            db.execute("UPDATE memories SET raw_markdown='Old TEXT'")
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, '55d371f5'):
            migrate_role(self.store, 'fiction')
        self.assertEqual(path.read_bytes(), before)
