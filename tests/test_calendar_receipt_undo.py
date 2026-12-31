import json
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
        from veil.life.calendar_db import save_undo
        with self.records.transaction() as db:
            save_undo(db, undo, before, after, after['updated_at'])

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
        restored = reopened.undo_auto('b' * 24)
        self.assertEqual(restored, {**manual, 'revision': changed['revision'] + 1})
        self.assertEqual(reopened.read(), [restored])
        with self.assertRaises(ValueError):
            reopened.delete(manual['id'], expected_revision=manual['revision'])
        with self.assertRaises(ValueError):
            reopened.undo_auto('b' * 24)

    def test_role_converting_note_to_event_gets_a_reversible_receipt(self):
        notices = []
        self.records.on_lan_record_changed = lambda *args: notices.append(args)
        original = self.records.write(dict(kind='note', title='Visit'), 'character')
        self.records.invoke(dict(action='update', id=original['id'], kind='event'))
        before, after, undo = notices.pop()
        self.assertEqual((before['kind'], after['kind']), ('note', 'event'))
        self.assertEqual(self.records.undo_auto(undo)['kind'], 'note')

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

    def test_history_is_on_demand_and_undo_restores_the_evicted_version(self):
        notices = []
        self.records.on_lan_record_changed = lambda *args: notices.append(args)
        row = self.records.write(dict(kind='event', title='Initial', content='x' * 12000), 'user')
        key = row['id']
        for i in range(50):
            row = self.records.write(dict(id=key, title=str(i)), 'user')
        args = dict(action='update', id=key, title='Changed', expected_revision=row['revision'])
        result, state, _ = self.records.invoke(args, revisions={})
        self.assertEqual(state, '成功')
        self.assertNotIn('history', json.loads(result))
        latest = json.loads(self.records.invoke(dict(action='list', id=key))[0])[0]
        self.assertNotIn('history', latest)
        page = json.loads(self.records.invoke(dict(action='history', id=key, limit=1))[0])
        self.assertEqual((page['total'], page['items'][0]['title']), (50, '49'))
        restored = LifeRecords(self.store, 'peter').undo_auto(notices[-1][2])
        self.assertEqual(restored, dict(row, revision=row['revision'] + 2))

    def test_failed_import_never_publishes_partial_calendar(self):
        root = self.records.path.parent
        root.mkdir(exist_ok=True)
        (root / 'life-records.json').write_text(json.dumps({'records': [{'id': 'kept'}]}))
        path = root / 'life-daily-checks.jsonl'
        path.write_text('{')
        with self.assertRaises(ValueError):
            self.records.read()
        path.write_text('')
        self.assertEqual(self.records.read(), [{'id': 'kept'}])
        self.assertEqual(len(list(root.glob('calendar-backup-*'))), 2)
