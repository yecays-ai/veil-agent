"""Ticket 385: one shared calendar (both see everything), Peter edits but never deletes Lan's records,
optional time, a per-day log of daily to-dos, and two daily mood emoji."""
import json
import unittest
from pathlib import Path
from unittest import mock

from tests.calendar_fixture import stored_records, temporary_calendar
from veil.life import life_records
from veil.life.calendar_db import save_record
from veil.life.life_records import LifeRecords, valid_emoji


class CalendarFixture(unittest.TestCase):
    def setUp(self):
        self.records = self.enterContext(temporary_calendar('peter'))


class SharedCalendarTests(CalendarFixture):
    def setUp(self):
        super().setUp()
        self.changes = []
        self.records.on_lan_record_changed = lambda before, after, token=None: self.changes.append((before, after))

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

    @mock.patch.object(life_records, 'now', return_value='2027-01-01T08:00:00+08:00')
    def test_event_series_edit_skip_undo_and_distinct_reminders(self, _):
        from datetime import datetime
        alerts = []
        self.records.on_lan_record_changed = lambda before, after, token: alerts.append(token)
        versions = {}
        def tool(action, **fields):
            raw, status, _ = self.records.invoke(dict(action=action, **fields), revisions=versions)
            self.assertEqual(status, '成功', raw)
            return json.loads(raw) if action != 'delete' else raw
        key = tool('create', kind='event', date='2027-01-01', repeat='weekly', title='Tea', time='09:00', remind=True)['id']
        tool('update', id=key, occurrence_day='2027-01-08', title='Coffee', time='11:00')
        tool('update', id=key, repeat='none')
        self.assertEqual(tool('list', date='2027-01-08'), [])
        tool('update', id=key, repeat='weekly')
        self.assertEqual(tool('list', date='2027-01-08')[0]['time'], '11:00')
        tool('update', id=key, occurrence_day='2027-01-15', state='cancelled')
        query = dict(kind='event', date_from='2027-01-01', date_to='2027-01-22')
        page = tool('list', **query, limit=2)
        self.assertEqual((page['total'], page['next_offset']), (3, 2))
        self.assertEqual([r['title'] for r in page['items']], ['Tea', 'Coffee'])
        self.assertEqual(tool('list', **query, offset=2)['items'][0]['date'], '2027-01-22')
        self.assertEqual(tool('list', date='2027-01-15'), [])
        upcoming = tool('list', date_from='2027-01-15', limit=1)
        self.assertEqual(upcoming['items'][0]['date'], '2027-01-22')
        self.assertIsNone(upcoming['total'])
        self.assertEqual(upcoming['next_offset'], 1)
        self.assertEqual(tool('list', date_to='2027-01-15'), page['items'])
        for day, hour in [('01', '09'), ('08', '13'), ('22', '09')]:
            at = datetime.fromisoformat(f'2027-01-{day}T{hour}:00:00+08:00')
            claim = self.records.claim_due_reminder(at)
            self.assertEqual(self.records.current_due_reminder(claim)['date'], at.date().isoformat())
            self.records.complete_due_reminder(claim)
            self.assertIsNone(self.records.claim_due_reminder(at))
        from veil.life.life_desktop import edit_desktop_record
        _, detail = edit_desktop_record(mock.Mock(life_records=self.records), {'find': key})
        self.assertEqual(detail['record']['exceptions']['2027-01-08']['reminder_missed'], '11:00')
        self.assertNotIn('reminder_missed', detail['record'])
        self.records.undo_auto(alerts[-1])
        self.assertEqual(len(tool('list', **query)), 4)
        self.assertEqual(tool('list', date='2027-01-08')[0]['title'], 'Coffee')
        tool('update', id=key, occurrence_day='2027-01-08', title='Tea', time='09:00')
        self.assertNotIn('exceptions', tool('list', id=key)[0])
        tool('update', id=key, occurrence_day='2027-02-12', remind=False)
        tool('update', id=key, remind=False)
        tool('update', id=key, occurrence_day='2027-02-12', title='Later')
        tool('update', id=key, remind=True)
        self.assertFalse(tool('list', date='2027-02-12')[0]['remind'])
        tool('update', id=key, occurrence_day='2027-02-05', time='10:00')
        tool('update', id=key, remind=False)
        self.assertFalse(tool('list', date='2027-02-05')[0]['remind'])
        tool('update', id=key, occurrence_day='2027-01-29', remind=True, remind_before=30)
        tool('update', id=key, time='', remind=False)
        alert, = tool('list', date='2027-01-29')
        self.assertEqual((alert['time'], alert['remind'], alert['remind_before']), ('09:00', True, 30))
        due = self.records.claim_due_reminder(datetime.fromisoformat('2027-01-29T08:30:00+08:00'))
        self.assertEqual(due['date'], alert['date'])
        self.records.complete_due_reminder(due)
        self.assertIsNone(self.records.claim_due_reminder(datetime.fromisoformat('2027-02-05T10:01:00+08:00')))
        self.assertEqual(self.records.invoke(dict(action='followup', id=key, occurrence_day='2027-02-05',
                                                  followup_status='completed'), revisions=versions)[1], '被拒绝')
        tool('update', id=key, occurrence_day='2027-02-05', state='completed')
        tool('update', id=key, state='cancelled')
        self.assertEqual(tool('list', date='2027-02-05'), [])
        tool('delete', id=key)
        self.assertEqual(tool('list', **query), [])

    @mock.patch.object(life_records, 'now', return_value='2027-01-01T08:00:00+08:00')
    def test_series_switch_does_not_wake_for_a_past_rescheduled_event(self, clock):
        row = self.records.write(dict(kind='event', title='Tea', date='2027-01-01', repeat='daily', time='10:00'), 'user')
        self.records.write(dict(id=row['id'], occurrence_day='2027-01-02', time='09:00'), 'user')
        clock.return_value = '2027-01-02T09:15:00+08:00'
        self.records.write(dict(id=row['id'], remind=True), 'user')
        self.assertIsNone(self.records.claim_due_reminder())
        clock.return_value = '2027-01-03T10:00:00+08:00'
        self.assertEqual(self.records.claim_due_reminder()['date'], '2027-01-03')

    @mock.patch.object(life_records, 'now', return_value='2027-01-01T08:00:00+08:00')
    def test_past_note_and_active_exception_are_read_on_their_actual_dates(self, clock):
        def call(action, **fields):
            raw, status, _ = self.records.invoke(dict(action=action, **fields))
            self.assertEqual(status, '成功', raw)
            return json.loads(raw)
        note = call('create', kind='note', title='Walk', repeat='daily')
        event = call('create', kind='event', title='Tea', repeat='daily', time='10:00', remind=True)
        call('update', id=event['id'], state='paused')
        call('update', id=event['id'], occurrence_day='2027-01-11', state='active', time='11:00')
        clock.return_value = '2027-01-11T11:00:01+08:00'
        self.assertEqual(self.records.current_due_reminder(self.records.claim_due_reminder())['id'], event['id'])
        call('update', id=note['id'], occurrence_day='2027-01-07', state='completed')
        checked, = call('list', kind='note', date='2027-01-07')
        self.assertEqual(checked['occurrence']['state'], 'completed')
        self.assertEqual(call('list', kind='note', date_from='2027-01-01', date_to='2027-01-11',
                              state='completed'), [checked])

        for state in ('paused', 'active'):
            call('update', id=note['id'], state=state)
            old, = call('list', kind='note', date='2027-01-07', state='completed')
            self.assertEqual(old['occurrence'], checked['occurrence'])

    @mock.patch('veil.life.life_records.now', return_value='2027-01-01T08:00:00+08:00')
    def test_skipped_day_does_not_hide_prior_missed_alert(self, clock):
        event = self.records.write(dict(kind='event', title='Tea', date='2027-01-01',
                                        repeat='daily', time='09:00', remind=True), 'user')
        self.records.write(dict(id=event['id'], occurrence_day='2027-01-02', state='cancelled'), 'user')
        clock.return_value = '2027-01-02T10:00:00+08:00'
        claim = self.records.claim_due_reminder()
        self.assertEqual((claim['date'], claim['outcome']), ('2027-01-01', 'missed'))
        self.records.complete_due_reminder(claim)
        self.assertIsNone(self.records.claim_due_reminder())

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

    def test_ticks_made_on_the_start_day_survive_reopen(self):
        with mock.patch.object(life_records, 'now', return_value='2026-11-18T08:00:00+08:00'):
            todo = self.records.write({'kind': 'note', 'title': '写日记', 'repeat': 'daily'}, 'Lan')
            self.records.write({'id': todo['id'], 'state': 'completed'}, 'Peter')
        self.records = LifeRecords(self.records.store, 'peter')
        with mock.patch.object(life_records, 'now', return_value='2026-11-18T12:00:00+08:00'):
            self.records.ensure_checks_started()
        checks = self.records.daily_checks()
        self.assertEqual(checks['started'], '2026-11-18')
        self.assertEqual(checks['days']['2026-11-18'][todo['id']]['by'], 'character')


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
            with self.assertRaises(ValueError):
                self.records.set_mood('2026-11-19', 'Lan', '🥰')
            with self.assertRaises(ValueError):
                self.records.set_mood('2026-11-18', 'Ghost', '🥰')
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
