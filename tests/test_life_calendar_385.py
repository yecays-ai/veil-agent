"""Ticket 385: one shared calendar (both see everything), Peter edits but never deletes Lan's records,
optional time, a per-day log of daily to-dos, and two daily mood emoji."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.calendar_fixture import stored_records
from veil.life import life_records
from veil.life.calendar_db import save_record
from veil.life.life_records import LifeRecords, valid_emoji


class CalendarFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.records = LifeRecords(SimpleNamespace(root=Path(self.temp.name), mutex=threading.RLock()), 'peter')


class SharedCalendarTests(CalendarFixture):
    def setUp(self):
        super().setUp()
        self.changes = []
        self.records.on_lan_record_changed = lambda before, after: self.changes.append((before, after))

    def test_peters_own_edits_and_lans_edits_send_no_notice(self):
        his = self.records.write({'kind': 'event', 'title': '他的', 'date': '2026-11-20'}, 'Peter')
        self.records.write({'id': his['id'], 'title': '他的改'}, 'Peter')
        hers = self.records.write({'kind': 'event', 'title': '她的', 'date': '2026-11-20'}, 'Lan')
        self.records.write({'id': hers['id'], 'title': '她自己改'}, 'Lan')
        self.records.write({'id': hers['id'], 'title': '她自己改'}, 'Peter')   # nothing actually changed
        self.assertEqual(self.changes, [])

    def test_paused_series_resumes_without_checking_an_occurrence(self):
        with mock.patch.object(life_records, 'now', return_value='2026-07-31T10:00:00+08:00'):
            for repeat in ('daily', 'weekly'):
                row = self.records.write(dict(kind='note', repeat=repeat, date='2026-08-07', title='Future'), 'user')
                for state in ('paused', 'active'):
                    args = dict(action='update', id=row['id'], state=state)
                    self.assertEqual(json.loads(self.records.invoke(args)[0])['state'], state)
                self.assertEqual(self.records.pending_daily('2026-07-31'), [])
                self.assertEqual(self.records.daily_checks()['days'], {})
                moved = self.records.invoke(dict(action='update', id=row['id'], state='active', date='2026-08-14'))
                self.assertEqual(json.loads(moved[0])['date'], '2026-08-14')

    def test_turning_lans_note_into_a_daily_one_is_reported(self):
        note = self.records.write({'kind': 'note', 'title': '喝水'}, 'Lan')
        self.records.write({'id': note['id'], 'repeat': 'daily'}, 'Peter')
        self.assertEqual(len(self.changes), 1)
        self.assertEqual(self.changes[0][1]['repeat'], 'daily')

    def test_time_is_optional_events_only_and_checked(self):
        event = self.records.write({'kind': 'event', 'title': '看电影', 'date': '2026-11-20', 'time': '19:05'}, 'Lan')
        self.assertEqual(event['time'], '19:05')
        self.assertEqual(self.records.write({'id': event['id'], 'time': ''}, 'Lan')['time'], '')
        for bad in ('25:00', '7:00', '19:5', 'evening'):
            with self.assertRaises(ValueError):
                self.records.write({'kind': 'event', 'title': 'x', 'date': '2026-11-20', 'time': bad}, 'Lan')
        with self.assertRaises(ValueError):
            self.records.write({'kind': 'note', 'title': 'x', 'time': '10:00'}, 'Lan')

    def test_event_index_keeps_today_and_filters_before_listing(self):
        with mock.patch('veil.life.life_records.now', return_value='2026-12-30T19:50:00+08:00'):
            for day in ('2026-11-29', '2026-12-30'):
                self.records.write(dict(kind='event', date=day, title=day, content='details'), 'user')
            self.records.write(dict(kind='event', state='cancelled', date=day, title='cancelled'), 'user')
            query = dict(action='list', kind='event')
            rows = json.loads(self.records.invoke(query)[0])
            self.assertEqual(rows[0]['date'], day)
            self.assertNotIn('created_at', rows[0])
            self.assertTrue(rows[0]['has_content'])
            self.assertNotIn('content', rows[0])
            today, = json.loads(self.records.invoke(dict(query, date=day, state='active'))[0])
            self.assertEqual((today['title'], today['content']), (day, 'details'))
            detail, = json.loads(self.records.invoke(dict(query, id=today['id']))[0])
            self.assertEqual(detail['content'], 'details')
            late = dict(kind='event', title='Dinner', time='20:00', remind=True)
            with self.assertRaisesRegex(ValueError, '准时'):
                self.records.write(dict(late, remind_before=15), 'user')
            self.assertTrue(self.records.write(late, 'user')['remind'])

    def test_mixed_list_keeps_standing_tasks_and_explicit_deadline_state(self):
        records = self.records
        records.write(dict(kind='note', repeat='daily', title='Diary'), 'user')
        records.write(dict(kind='plan', title='Trip'), 'user')
        records.write(dict(kind='deadline', title='Filed', state='completed'), 'user')
        old = records.write(dict(kind='event', title='Archive', date='2020-01-01'), 'user')
        with records.transaction() as db:
            for i in range(100):
                save_record(db, dict(old, id=str(i)))
        records.write(dict(kind='event', title='Today'), 'user')
        first = json.loads(records.invoke(dict(action='list'))[0])
        self.assertEqual(first['total'], 105)
        rows = first['items']
        self.assertEqual([r['title'] for r in rows[:4]], ['Today', 'Diary', 'Trip', 'Filed'])
        query = dict(action='list', kind='deadline')
        self.assertEqual(json.loads(records.invoke(query)[0]), [])
        done, = json.loads(records.invoke(dict(query, state='completed'))[0])
        self.assertEqual((done['title'], done['state']), ('Filed', 'completed'))

    def test_paged_calendar_keeps_the_tail_and_folded_notes_reachable(self):
        event = self.records.write(dict(kind='event', title='Visit', date='2026-12-31'), 'user')
        note = self.records.write(dict(kind='note', title='Finished', state='completed'), 'user')
        with self.records.transaction() as db:
            db.execute('DELETE FROM records')
            for row, prefix, count in [(event, 'e', 202), (note, 'n', 35)]:
                for i in range(count):
                    save_record(db, dict(row, id=f'{prefix}{i}'))
        query = dict(action='list', kind='event', date=event['date'], limit=200)
        first = json.loads(self.records.invoke(query)[0])
        tail = json.loads(self.records.invoke(dict(query, offset=first['next_offset']))[0])
        self.assertEqual([r['id'] for r in tail['items']], ['e200', 'e201'])
        self.assertIsNone(tail['next_offset'])
        notes = json.loads(self.records.invoke(dict(action='list', kind='note', offset=30))[0])
        self.assertEqual((notes['total'], len(notes['items'])), (35, 5))

    def test_state_filter_precedes_paging_when_yesterdays_daily_check_expires(self):
        with mock.patch.object(life_records, 'now', return_value='2026-11-18T08:00:00+08:00') as clock:
            row = self.records.write(dict(kind='note', title='Daily', repeat='daily'), 'user')
            self.records.write(dict(id=row['id'], state='completed'), 'user')
            self.records.write(dict(kind='note', title='Other'), 'user')
            query = dict(action='list', kind='note', state='active', limit=1)
            page = json.loads(self.records.invoke(dict(query, offset=0))[0])
            self.assertEqual((page['total'], page['items'][0]['title']), (1, 'Other'))
            clock.return_value = '2026-11-19T08:00:00+08:00'
            page = json.loads(self.records.invoke(query)[0])
            self.assertEqual((page['total'], page['items'][0]['title']), (2, 'Daily'))
            self.assertEqual(json.loads(self.records.invoke(dict(query, offset=3))[0])['items'], [])

    def test_range_list_returns_every_event_in_order(self):
        for day, time in (('2026-11-21', ''), ('2026-11-20', '18:00'), ('2026-11-20', '09:00'), ('2026-12-01', '')):
            self.records.write({'kind': 'event', 'title': day + time, 'date': day, 'time': time}, 'Lan')
        rows = json.loads(self.records.invoke({'action': 'list', 'date_from': '2026-11-20',
                                               'date_to': '2026-11-23'})[0])
        self.assertEqual([r['title'] for r in rows], ['2026-11-2009:00', '2026-11-2018:00', '2026-11-21'])
        self.assertEqual(self.records.invoke({'action': 'list', 'date_from': '20-11'})[1], '被拒绝')


class DailyLogTests(CalendarFixture):
    def test_each_tick_is_logged_by_day_and_the_last_one_wins(self):
        self.records.ensure_checks_started('2026-11-18')
        with mock.patch.object(life_records, 'now', return_value='2026-11-18T08:00:00+08:00'):
            todo = self.records.write({'kind': 'note', 'title': '写日记', 'repeat': 'daily'}, 'Lan')
        with mock.patch.object(life_records, 'now', return_value='2026-11-18T23:40:00+08:00'):
            self.records.write({'id': todo['id'], 'state': 'completed'}, 'Peter')
        with mock.patch.object(life_records, 'now', return_value='2026-11-19T10:00:00+08:00'):
            self.records.write({'id': todo['id'], 'state': 'completed'}, 'Lan')
            self.records.write({'id': todo['id'], 'state': 'active'}, 'Lan')
        checks = self.records.daily_checks()
        self.assertEqual(checks['started'], '2026-11-18')
        self.assertEqual(checks['days']['2026-11-18'][todo['id']]['state'], 'completed')
        self.assertEqual(checks['days']['2026-11-18'][todo['id']]['by'], 'character')
        self.assertEqual(checks['days']['2026-11-19'][todo['id']]['state'], 'unchecked')

    def test_failed_check_rolls_back_record_and_history(self):
        todo = self.records.write(dict(kind='note', title='Diary', repeat='daily'), 'user')
        with mock.patch.object(LifeRecords, '_log_check', side_effect=OSError('disk full')), self.assertRaises(OSError):
            self.records.write({'id': todo['id'], 'state': 'completed'}, 'character')
        reopened = LifeRecords(self.records.store, 'peter')
        self.assertEqual(stored_records(reopened), [dict(todo, history=[])])
        self.assertEqual(reopened.daily_checks()['days'], {})

    def test_failed_untick_preserves_last_committed_day(self):
        self.records.ensure_checks_started('2026-11-18')
        with mock.patch.object(life_records, 'now', return_value='2026-11-18T08:00:00+08:00'):
            todo = self.records.write({'kind': 'note', 'title': '写日记', 'repeat': 'daily'}, 'Lan')
        with mock.patch.object(life_records, 'now', return_value='2026-11-18T21:00:00+08:00'):
            self.records.write({'id': todo['id'], 'state': 'completed'}, 'Lan')
        with mock.patch.object(life_records, 'now', return_value='2026-11-18T22:00:00+08:00'):
            with mock.patch.object(LifeRecords, '_log_check', side_effect=OSError('locked')):
                with self.assertRaises(OSError):
                    self.records.write({'id': todo['id'], 'state': 'active'}, 'Lan')
        with mock.patch.object(life_records, 'now', return_value='2026-11-19T09:00:00+08:00'):
            self.records.write({'id': todo['id'], 'state': 'completed'}, 'Lan')
        days = self.records.daily_checks()['days']
        self.assertEqual(days['2026-11-18'][todo['id']]['state'], 'completed')
        self.assertEqual(days['2026-11-19'][todo['id']]['state'], 'completed')

    def test_a_done_note_that_becomes_daily_gets_its_first_log_line(self):
        self.records.ensure_checks_started('2026-11-18')
        with mock.patch.object(life_records, 'now', return_value='2026-11-18T09:00:00+08:00'):
            note = self.records.write({'kind': 'note', 'title': '拉伸', 'state': 'completed'}, 'Lan')
            self.records.write({'id': note['id'], 'repeat': 'daily'}, 'Lan')
        self.assertEqual(self.records.daily_checks()['days']['2026-11-18'][note['id']]['state'], 'completed')

    def test_ticks_made_on_the_start_day_before_the_log_existed_are_kept(self):
        with mock.patch.object(life_records, 'now', return_value='2026-11-18T08:00:00+08:00'):
            todo = self.records.write({'kind': 'note', 'title': '写日记', 'repeat': 'daily'}, 'Lan')
            self.records.write({'id': todo['id'], 'state': 'completed'}, 'Peter')
        rows = stored_records(self.records)
        self.records = LifeRecords(self.records.store, 'copy')
        self.records.path.parent.mkdir()
        self.records.path.with_name('life-records.json').write_text(json.dumps({'records': rows}))
        with mock.patch.object(life_records, 'now', return_value='2026-11-18T12:00:00+08:00'):
            self.records.ensure_checks_started()
        checks = self.records.daily_checks()
        self.assertEqual(checks['started'], '2026-11-18')
        self.assertEqual(checks['days']['2026-11-18'][todo['id']]['by'], 'character')

    def test_days_before_the_log_are_rebuilt_from_record_history_only_as_completions(self):
        row = {'id': 'd1', 'kind': 'note', 'title': '成长日记', 'repeat': 'daily', 'owner': '共同', 'date': '2026-11-01',
               'state': 'completed', 'completed_at': '2026-11-17T00:24:04+08:00', 'created_by': 'Lan',
               'created_at': '2026-11-01T00:00:00+08:00', 'updated_by': 'Peter',
               'updated_at': '2026-11-17T00:24:04+08:00', 'content': '', 'mood': '',
               'history': [{'at': '2026-11-15T23:50:00+08:00', 'by': 'Peter', 'state': 'completed',
                            'title': '成长日记', 'content': ''},
                           {'at': '2026-11-16T00:00:01+08:00', 'by': 'Lan', 'state': 'active',
                            'title': '成长日记', 'content': ''}]}
        self.records.path.parent.mkdir(parents=True, exist_ok=True)
        self.records.path.with_name('life-records.json').write_text(json.dumps({'records': [row]}), encoding='utf-8')
        self.records.ensure_checks_started('2026-11-18')
        days = self.records.daily_checks()['days']
        self.assertTrue(days['2026-11-15']['d1']['reconstructed'])
        self.assertEqual(days['2026-11-17']['d1']['state'], 'completed')
        self.assertNotIn('2026-11-16', days)   # an unchecked day is never invented


class MoodTests(CalendarFixture):
    def test_each_person_sets_and_clears_only_their_own_slot(self):
        with mock.patch.object(life_records, 'now', return_value='2026-11-18T12:00:00+08:00'):
            self.records.set_mood('2026-11-18', 'Lan', '🥰')
            result, state, _ = self.records.invoke({'action': 'mood', 'emoji': '😴'})
            self.assertEqual(state, '成功')
            self.assertEqual({k: v['emoji'] for k, v in self.records.moods()['2026-11-18'].items()},
                             {'user': '🥰', 'character': '😴'})
            self.records.invoke({'action': 'mood', 'emoji': ''})
            self.assertEqual(set(self.records.moods()['2026-11-18']), {'user'})
            self.records.set_mood('2026-11-18', 'Lan', '')
            self.assertEqual(self.records.moods(), {})
            with self.assertRaises(ValueError): self.records.set_mood('2026-11-19', 'Lan', '🥰')
            with self.assertRaises(ValueError): self.records.set_mood('2026-11-18', 'Ghost', '🥰')
            self.assertEqual(self.records.invoke({'action': 'mood', 'emoji': 'happy'})[1], '被拒绝')

    def test_every_emoji_in_the_full_picker_can_be_saved(self):
        # desktop/ui/src/constants/legacyEmoji.js is what "更多 emoji" offers; each one must pass the server's check.
        text = (Path(__file__).resolve().parents[1] / 'desktop' / 'ui' / 'src' / 'constants' / 'legacyEmoji.js').read_text(encoding='utf-8')
        groups = json.loads(text.split('window.VEIL_EMOJI=', 1)[1].rstrip().rstrip(';'))
        emoji = [item[0] for group in groups for item in group[1]]
        self.assertGreater(len(emoji), 1500)
        self.assertEqual([e for e in emoji if not valid_emoji(e)], [])
        for invalid in ('∑', '∞', '❤️☀️'):
            self.assertFalse(valid_emoji(invalid))
        for keycap in ('#️⃣', '1️⃣', '‼️', 'ℹ️', '〽️'):
            self.assertTrue(valid_emoji(keycap), keycap)


if __name__ == '__main__':
    unittest.main()
