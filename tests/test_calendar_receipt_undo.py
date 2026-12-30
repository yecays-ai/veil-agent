import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from veil.life.life_records import LifeRecords
from veil.system.ledger_recovery import Store


class CalendarReceiptUndoTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory)
        self.store = Store(self.root)
        self.records = LifeRecords(self.store, 'peter')
        self.target = (date.today() + timedelta(days=1)).isoformat()

    def receipt(self, before, after, undo):
        self.store.append('peter/calendar-agreements.jsonl',
                          {'at': after['updated_at'], 'undo_id': undo, 'before': before, 'after': after})

    def test_existing_receipt_undo_survives_restart_and_conflicting_edit(self):
        original = self.records.write({'kind': 'event', 'title': 'Original', 'date': self.target}, 'user')
        changed = self.records.write({'id': original['id'], 'title': 'Automatic'}, 'character')
        self.receipt(original, changed, 'a' * 24)
        manual = self.records.write({'id': original['id'], 'title': 'Manual'}, 'user')
        with self.assertRaisesRegex(ValueError, 'record changed'):
            self.records.undo_auto('a' * 24)
        changed = self.records.write({'id': original['id'], 'title': 'Automatic'}, 'character')
        self.receipt(manual, changed, 'b' * 24)
        reopened = LifeRecords(Store(self.root), 'peter')
        self.assertEqual(reopened.undo_auto('b' * 24), manual)
        self.assertEqual(reopened.read(), [manual])
        with self.assertRaises(ValueError):
            reopened.undo_auto('b' * 24)

    def test_existing_creation_receipt_and_same_timestamp_edit(self):
        with patch('veil.life.life_records.now', return_value='2026-11-25T20:00:00+08:00'):
            created = self.records.write({'kind': 'event', 'title': 'Walk', 'date': self.target}, 'character')
            self.receipt(None, created, 'c' * 24)
            self.assertIsNone(self.records.undo_auto('c' * 24))
            self.assertEqual(self.records.read(), [])
            before = self.records.write({'kind': 'event', 'title': 'Walk', 'date': self.target}, 'character')
            after = self.records.write({'id': before['id'], 'title': 'Long walk'}, 'character')
            self.receipt(before, after, 'd' * 24)
            changed = self.records.write({'id': before['id'], 'title': 'Other walk'}, 'user')
            self.assertEqual(changed['updated_at'], after['updated_at'])
            with self.assertRaisesRegex(ValueError, 'record changed'):
                self.records.undo_auto('d' * 24)
