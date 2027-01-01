import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from tests.calendar_fixture import stored_records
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
        manual = stored_records(self.records)[0]
        changed = self.records.write({'id': original['id'], 'title': 'Automatic'}, 'character')
        self.receipt(manual, changed, 'b' * 24)
        reopened = LifeRecords(Store(self.root), 'peter')
        restored = reopened.undo_auto('b' * 24)
        self.assertEqual([v['title'] for v in restored['history']], ['Original', 'Automatic'])
        self.assertEqual(restored, {**manual, 'revision': changed['revision'] + 1})
        self.assertEqual(stored_records(reopened), [restored])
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

    def test_undo_event_conversion_restores_the_daily_check(self):
        notices = []
        self.records.on_lan_record_changed = lambda *args: notices.append(args)
        day = date.today().isoformat()
        event = self.records.write(dict(kind='event', title='Visit'), 'user')
        key = event['id']
        self.records.write(dict(id=key, kind='note', repeat='daily', state='completed'),
                           'character', calendar_receipt=True)
        self.assertEqual(self.records.daily_checks()['days'][day][key]['state'], 'completed')
        token = notices[-1][2]
        reopened = LifeRecords(Store(self.root), 'peter')
        self.assertEqual(reopened.undo_auto(token)['kind'], 'event')
        self.assertNotIn(key, reopened.daily_checks()['days'].get(day, {}))

        reopened.on_lan_record_changed = lambda *args: notices.append(args)
        reopened.write(dict(id=key, kind='note', repeat='daily', state='completed'), 'user')
        original_check = reopened.daily_checks()['days'][day][key]
        reopened.write(dict(id=key, kind='event', repeat='none', state='active'), 'user')
        reopened.write(dict(id=key, kind='note', repeat='daily', state='active'),
                       'character', calendar_receipt=True)
        self.assertEqual(reopened.daily_checks()['days'][day][key]['state'], 'unchecked')
        self.assertEqual(reopened.undo_auto(notices[-1][2])['kind'], 'event')
        self.assertEqual(reopened.daily_checks()['days'][day][key], original_check)

    def test_existing_creation_receipt_and_same_timestamp_edit(self):
        with patch('veil.life.life_records.now', return_value='2026-11-25T20:00:00+08:00'):
            created = self.records.write({'kind': 'event', 'title': 'Walk', 'date': self.target}, 'character')
            self.receipt(None, created, 'c' * 24)
            self.assertIsNone(self.records.undo_auto('c' * 24))
            self.assertEqual(stored_records(self.records), [])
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
        row = stored_records(self.records)[0]
        args = dict(action='update', id=key, title='Changed', expected_revision=row['revision'])
        result, state, _ = self.records.invoke(args, revisions={}, approval=lambda _: 'y')
        self.assertEqual(state, '成功')
        self.assertNotIn('history', json.loads(result))
        latest = json.loads(self.records.invoke(dict(action='list', id=key))[0])[0]
        self.assertNotIn('history', latest)
        page = json.loads(self.records.invoke(dict(action='history', id=key, limit=1))[0])
        self.assertEqual((page['total'], page['items'][0]['title']), (50, '49'))
        with self.records.transaction(read=True) as db:
            previous, = db.execute('SELECT previous FROM undo WHERE token=?', (notices[-1][2],)).fetchone()
            self.assertNotIn('history', json.loads(previous))
            self.assertEqual(db.execute('SELECT count(*) FROM edits WHERE id=?', (key,)).fetchone()[0], 51)
        restored = LifeRecords(self.store, 'peter').undo_auto(notices[-1][2])
        self.assertEqual([h['title'] for h in restored['history']], ['Initial', *map(str, range(49))])
        self.assertEqual(restored, dict(row, revision=row['revision'] + 2))

    def test_migrated_reply_ids_survive_withdrawal(self):
        from veil.life.calendar_db import save_record

        stamp = '2026-11-25T09:00:00+08:00'
        row = dict(id='s', kind='sticky', updated_at=stamp, content='Keep', date=stamp[:10],
                   revision=0, replies=[dict(id=f'legacy-{i}', at=stamp, content=text)
                                        for i, text in enumerate(('First', 'Second'))])
        with self.records.transaction() as db:
            save_record(db, row)
        self.records.delete_sticky_reply('s', 'legacy-0')
        reopened = LifeRecords(self.store, 'peter')
        saved, = stored_records(reopened)
        self.assertEqual([r['id'] for r in saved['replies']], ['legacy-0', 'legacy-1'])
        self.assertEqual([r['id'] for r in reopened.visible_sticky_replies(saved)], ['legacy-1'])
        self.assertEqual(saved['revision'], 1)

    def test_undo_does_not_rearm_a_delivered_reminder(self):
        from datetime import datetime

        from veil.life.calendar_db import save_record, save_reminder, save_undo

        stamp = '2026-11-25T09:00:00+08:00'
        original = dict(id='e', kind='event', updated_at=stamp, title='Original', state='active',
                        date=stamp[:10], time='10:00', remind=True, history=[], revision=0, reminder_revision=stamp)
        edited = dict(original, title='Renamed', reminder_revision=stamp, updated_at='2026-11-25T09:30:00+08:00')
        token = 'e' * 24
        with self.records.transaction() as db:
            save_record(db, edited)
            save_reminder(db, dict(id='e', schedule_revision=stamp, status='processed'))
            save_undo(db, token, original, edited, datetime.now().astimezone().isoformat())
        self.assertIsNone(self.records.claim_due_reminder(datetime.fromisoformat('2026-11-25T10:01:00+08:00')))
        restored = self.records.undo_auto(token)
        self.assertEqual((restored['revision'], restored['reminder_revision']), (1, stamp))
        self.assertNotIn('auto_recorded', restored)
        self.assertIsNone(self.records.claim_due_reminder(datetime.fromisoformat('2026-11-25T10:01:00+08:00')))
