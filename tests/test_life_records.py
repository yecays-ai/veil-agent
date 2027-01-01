import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.calendar_fixture import stored_records, temporary_calendar
from veil.life.life_records import LIFE_TOOL, LifeRecords, effective
from veil.tools.tool_facts import requires_replay_guard


class LifeRecordsTest(unittest.TestCase):
    def test_handwritten_text_approval_survives_restart_and_checks_the_live_version(self):
        with temporary_calendar('fixture') as records:
            row = records.write(dict(kind='note', title='Original', content='Character text'), 'character')
            key = row['id']
            self.assertEqual(records.invoke(dict(action='update', id=key, title='Own edit'))[1], '成功')
            for decision in ('n', 'stopped', 'stale', 'y'):
                records.write(dict(id=key, content='Handwritten ' * 30), 'user')
                records.invoke(dict(action='update', id=key, state='paused'))
                records = LifeRecords(records.store, 'fixture')
                revisions = {}
                visible = json.loads(records.invoke(dict(action='list', id=key), revisions=revisions)[0])[0]
                prompts, stopped = [], []

                def approve(prompt):
                    self.assertIsNone(records._active)
                    self.assertIn(key, prompt)
                    self.assertIn(visible['content'], prompt)
                    self.assertIn('Replacement', prompt)
                    prompts.append(prompt)
                    if decision == 'stale':
                        records.write(dict(id=key, content='Newer user save'), 'user')
                    if decision == 'stopped':
                        stopped.append(True)
                    return 'n' if decision == 'n' else 'y'

                _, state, _ = records.invoke(dict(action='update', id=visible['id'], content='Replacement'),
                                              revisions=revisions, approval=approve, should_stop=lambda: bool(stopped))
                self.assertEqual(len(prompts), 1)
                self.assertEqual(state, '成功' if decision == 'y' else '被拒绝')
                current = json.loads(records.invoke(dict(action='list', id=key))[0])[0]
                expected = 'Replacement' if decision == 'y' else 'Newer user save' if decision == 'stale' else visible['content']
                self.assertEqual(current['content'], expected)
                self.assertEqual(records.invoke(dict(action='update', id=key, content='No approval'))[1], '被拒绝')

    def test_deletion_approval_keeps_user_edits_until_granted(self):
        with temporary_calendar('fixture') as records:
            for author in ('user', 'character'):
                for decision in ('n', 'stopped', 'stale', 'y'):
                    row = records.write(dict(kind='event', title='Original'), author)
                    records.write(dict(id=row['id'], content='Handwritten'), 'user')
                    records = LifeRecords(records.store, 'fixture')
                    revisions = {}
                    visible = json.loads(records.invoke(dict(action='list', id=row['id']), revisions=revisions)[0])[0]
                    prompts, stopped = [], []

                    def approve(prompt):
                        self.assertIsNone(records._active)
                        self.assertIn(visible['id'], prompt)
                        self.assertIn('Handwritten', prompt)
                        prompts.append(prompt)
                        if decision == 'stale':
                            records.write(dict(id=visible['id'], content='Newer user save'), 'user')
                        if decision == 'stopped':
                            stopped.append(True)
                        return 'n' if decision == 'n' else 'y'

                    result = records.invoke(dict(action='delete', id=visible['id']), revisions=revisions,
                                            approval=approve, should_stop=lambda: bool(stopped))
                    self.assertEqual(len(prompts), 1)
                    self.assertEqual(result[1], '成功' if decision == 'y' else '被拒绝')
                    remaining = json.loads(records.invoke(dict(action='list', id=visible['id']))[0])
                    self.assertEqual(bool(remaining), decision != 'y')
                    if remaining:
                        self.assertEqual(remaining[0]['content'], 'Newer user save' if decision == 'stale' else 'Handwritten')

    def test_calendar_reads_can_repeat_but_edits_need_replay_protection(self):
        for action in LIFE_TOOL.inputSchema['properties']['action']['enum']:
            self.assertEqual(requires_replay_guard('life_record', dict(action=action), None),
                             action not in ('history', 'list'), action)

    def test_check_can_use_the_current_occurrence_without_guessing_a_date(self):
        with temporary_calendar('fixture') as records:
            revisions = {}
            created, _, _ = records.invoke(dict(action='create', kind='note', title='Walk', repeat='daily'), revisions=revisions)
            check = dict(action='update', id=json.loads(created)['id'], state='completed')
            error, state, _ = records.invoke(dict(check, occurrence_day='today'), revisions=revisions)
            self.assertEqual(state, '被拒绝')
            self.assertIn('YYYY-MM-DD', error)
            done, state, _ = records.invoke(check, revisions=revisions)
            self.assertEqual(state, '成功', done)
            self.assertEqual(json.loads(done)['state'], 'completed')

    def test_event_time_does_not_opt_into_alerts(self):
        with temporary_calendar('fixture') as records:
            args = dict(action='create', kind='event', date='2099-03-05', time='10:00')
            self.assertIn('title', records.invoke(args)[0])
            for remind in (False, True):
                args['title'] = str(remind)
                if remind:
                    args['remind'] = True
                text, state, _ = records.invoke(args)
                self.assertEqual(state, '成功', text)
                self.assertIs(json.loads(text)['remind'], remind)

    def test_legacy_calendar_cannot_be_shadowed_by_an_empty_database(self):
        from veil.life.calendar_db import LEGACY_FILES

        for name in LEGACY_FILES:
            with self.subTest(name=name), temporary_calendar('fixture') as records:
                source = records.path.with_name(name)
                source.parent.mkdir()
                source.write_bytes(b'legacy')
                with self.assertRaisesRegex(ValueError, '865e063b'):
                    records.daily_checks()
                self.assertFalse(records.path.exists())
                self.assertEqual(source.read_bytes(), b'legacy')

    def test_completion_keeps_recorded_day_across_timezones_and_id_finds_finished_deadline(self):
        with temporary_calendar('fixture') as records:
            with patch('veil.life.life_records.now', return_value='2027-01-01T00:05:00+14:00'):
                row = records.write({'kind': 'note', 'title': 'New year', 'repeat': 'daily',
                                     'state': 'completed'}, 'user')
                self.assertEqual(records.daily_checks()['days']['2027-01-01'][row['id']]['state'], 'completed')
                deadline = records.write({'kind': 'deadline', 'title': 'Finished', 'state': 'completed'}, 'user')
                listed = json.loads(records.invoke({'action': 'list', 'kind': 'deadline', 'id': deadline['id']})[0])
                self.assertEqual([r['id'] for r in listed], [deadline['id']])

    def test_notice_failure_is_reported_without_undoing_edit(self):
        with temporary_calendar('fixture') as records:
            first = records.write({'kind': 'note', 'title': 'Original'}, 'user')
            with (
                patch.object(records, 'on_lan_record_changed', side_effect=OSError('private detail')),
                self.assertLogs('veil.life.life_records', level='WARNING') as log,
            ):
                changed = records.write({'id': first['id'], 'title': 'Changed'}, 'character')
            self.assertEqual(changed['title'], 'Changed')
            self.assertEqual(stored_records(records)[0]['title'], 'Changed')
            self.assertIn('Life record saved but its notice failed (OSError)', log.output[0])
            self.assertNotIn('private detail', log.output[0])

    def test_same_create_operation_returns_existing_record_without_another_write(self):
        with temporary_calendar('fixture') as records:
            body={'kind':'note','title':'Same text is allowed','date':'2026-11-23'}
            first=records.write({**body,'create_id':'a'*32},'user')
            retry=records.write({**body,'create_id':'a'*32},'user')
            separate=records.write({**body,'create_id':'b'*32},'user')
            self.assertEqual(retry['id'],first['id'])
            self.assertEqual(retry['revision'],first['revision'])
            self.assertNotEqual(separate['id'],first['id'])
            self.assertEqual(len(stored_records(records)),2)

    def test_deadline_can_notify_days_early_and_remains_queryable(self):
        with temporary_calendar('peter') as records:
            with patch('veil.life.life_records.now', return_value='2026-11-20T19:00:00+08:00'):
                row = records.write(dict(kind='deadline', title='Submit', date='2026-11-26', time='20:00',
                                         remind=True, remind_before=3 * 1440 + 7), 'Lan')
            at = datetime.fromisoformat('2026-11-23T19:53:00+08:00')
            self.assertIsNone(records.claim_due_reminder(at - timedelta(seconds=1)))
            due = records.claim_due_reminder(at)
            self.assertEqual(records.current_due_reminder(due)['id'], row['id'])
            records.complete_due_reminder(due)
            self.assertIsNone(records.claim_due_reminder(at))
            for field in ('id', 'date'):
                found = json.loads(records.invoke({'action': 'list', 'kind': 'deadline', field: row[field]})[0])[0]
                self.assertEqual((found['id'], found['time'], found['remind'], found['remind_before']),
                                 (row['id'], '20:00', True, 3 * 1440 + 7))

    def test_reminder_claims_once_and_skips_inactive_events(self):
        with temporary_calendar('peter') as records:
            with patch('veil.life.life_records.now',return_value='2026-11-23T19:00:00+08:00'):
                event=records.write({'kind':'event','title':'Meet','date':'2026-11-23','time':'20:00',
                                     'remind':True,'remind_before':15},'Lan')
            at=datetime(2026,11,23,19,45,tzinfo=timezone(timedelta(hours=8)))
            self.assertIsNone(records.claim_due_reminder(at-timedelta(minutes=1)))
            due=records.claim_due_reminder(at)
            self.assertEqual(due['id'],event['id'])
            self.assertEqual(records.claim_due_reminder(at)['id'],event['id'])
            records.complete_due_reminder(due)
            self.assertIsNone(records.claim_due_reminder(at))
            records.write({'id':event['id'],'state':'cancelled'},'Lan')
            self.assertIsNone(records.claim_due_reminder(at+timedelta(minutes=1)))
            with self.assertRaises(ValueError):
                records.write({'kind':'event','title':'No time','remind':True},'Lan')

    def test_title_edit_after_claim_uses_latest_event_and_can_complete(self):
        with temporary_calendar('peter') as records:
            with patch('veil.life.life_records.now',return_value='2026-11-23T19:00:00+08:00'):
                event=records.write({'kind':'event','title':'Meet','date':'2026-11-23','time':'20:00',
                                     'remind':True,'remind_before':15},'Lan')
            due=records.claim_due_reminder(datetime(2026,11,23,19,45,5,
                                                     tzinfo=timezone(timedelta(hours=8))))
            self.assertEqual(due['title'],'Meet')
            with patch('veil.life.life_records.now',return_value='2026-11-23T19:45:06+08:00'):
                records.write({'id':event['id'],'title':'Meet outside'},'Lan')
            current=records.current_due_reminder(due)
            self.assertEqual(current['title'],'Meet outside')
            records.complete_due_reminder(current)
            self.assertIsNone(records.claim_due_reminder(datetime(2026,11,23,19,45,7,
                                                                  tzinfo=timezone(timedelta(hours=8)))))

    def test_cancel_invalidates_claim_and_reschedule_gets_new_claim(self):
        with temporary_calendar('peter') as records:
            with patch('veil.life.life_records.now',return_value='2026-11-23T19:00:00+08:00'):
                event=records.write({'kind':'event','title':'Meet','date':'2026-11-23','time':'20:00',
                                     'remind':True,'remind_before':15},'Lan')
            at=datetime(2026,11,23,19,45,tzinfo=timezone(timedelta(hours=8)))
            claimed=records.claim_due_reminder(at)
            with patch('veil.life.life_records.now',return_value='2026-11-23T19:45:01+08:00'):
                records.write({'id':event['id'],'state':'cancelled'},'Lan')
            self.assertIsNone(records.current_due_reminder(claimed))
            self.assertIsNone(records.claim_due_reminder(at+timedelta(minutes=1)))

            with patch('veil.life.life_records.now',return_value='2026-11-23T19:45:02+08:00'):
                records.write({'id':event['id'],'state':'active','date':'2026-11-23','time':'21:00'},'Lan')
            self.assertIsNone(records.current_due_reminder(claimed))
            new_due=records.claim_due_reminder(datetime(2026,11,23,20,45,
                                                         tzinfo=timezone(timedelta(hours=8))))
            self.assertEqual(new_due['id'],event['id'])
            self.assertEqual(new_due['time'],'21:00')
            records.complete_due_reminder(new_due)

    def test_daily_reminder_uses_original_day(self):
        with temporary_calendar('peter') as records:
            todo=records.write({'kind':'note','title':'Diary','repeat':'daily'},'Lan')
            day=datetime.now().astimezone().replace(hour=23,minute=30,second=0,microsecond=0)
            reminder=records.claim_daily_reminder(day)
            self.assertEqual(reminder['ids'],[todo['id']])
            self.assertIsNone(records.claim_daily_reminder(day))
            after_midnight=(day+timedelta(minutes=72)).isoformat()
            with patch('veil.life.life_records.now',return_value=after_midnight):
                result=records.write({'id':todo['id'],'state':'completed','occurrence_day':day.date().isoformat()},'Peter')
            self.assertEqual(result['completion_day'],day.date().isoformat())
            self.assertEqual(result['today_state'],'active')
            past=records.daily_checks()['days'][day.date().isoformat()][todo['id']]
            self.assertEqual(past['state'],'completed')
            self.assertEqual(past['at'][:10],(day+timedelta(days=1)).date().isoformat())
            self.assertEqual(stored_records(records)[0]['state'],'active')
            with patch('veil.life.life_records.now',return_value=(day+timedelta(minutes=73)).isoformat()):
                records.write({'id':todo['id'],'title':'Diary updated'},'Lan')
            self.assertEqual(records.daily_checks()['days'][day.date().isoformat()][todo['id']]['state'],'completed')

    def test_daily_reminder_and_chat_hint_cutoffs_share_the_original_day(self):
        tz=timezone(timedelta(hours=8))
        for day,hour,minute,remind,hint in (
            (23,23,29,False,False),(23,23,30,True,False),(23,23,49,True,False),
            (23,23,50,True,True),(24,5,59,True,True),(24,6,0,False,False),
        ):
            with self.subTest(day=day,hour=hour,minute=minute), temporary_calendar('peter') as records:
                with patch('veil.life.life_records.now',return_value='2026-11-23T14:00:00+08:00'):
                    todo=records.write({'kind':'note','title':'Diary','repeat':'daily'},'Lan')
                at=datetime(2026,11,day,hour,minute,tzinfo=tz)
                with patch('veil.life.life_records.now',return_value=at.isoformat()):
                    clue=records.claim_daily_hint()
                    self.assertEqual(bool(clue),hint)
                    if clue:
                        self.assertIn('2026-11-23',clue['text'])
                        self.assertIn('Diary',clue['text'])
                    self.assertIsNone(records.claim_daily_hint())
                    event=records.claim_daily_reminder()
                    self.assertEqual(bool(event),remind)
                    if event:
                        self.assertEqual(event['day'],'2026-11-23')
                        self.assertEqual(event['ids'],[todo['id']])
                    self.assertIsNone(records.claim_daily_reminder())

    def test_recent_long_tasks_count_distinct_latest_tasks_without_losing_archive(self):
        from veil.autonomy.long_tasks import LongTaskStore
        from veil.system.ledger_recovery import Store

        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory))
            tasks=LongTaskStore(store,'test')
            path='test/long-task-history.jsonl'
            for key,title in [('a','old'),('b','second'),('c','third'),('d','first copy'),('d','latest copy')]:
                store.append(path,{'task_id':key,'title':title})
            with patch.object(store,'read_tail',wraps=store.read_tail) as tail:
                self.assertEqual([row['title'] for row in tasks.history(3)],['second','third','latest copy'])
                self.assertGreater(tail.call_count,0)
            self.assertEqual([row['task_id'] for row in tasks.history()],['a','b','c','d'])

    def test_life_page_reuses_one_document_for_records_periods_and_old_ticks(self):
        from veil.life.life_desktop import desktop_records

        with temporary_calendar('peter') as records:
            store = records.store
            with patch('veil.life.life_records.now',return_value='2026-11-23T10:00:00+08:00'):
                todo=records.write({'kind':'note','title':'Diary','repeat':'daily'},'Lan')
            with patch('veil.life.life_records.now',return_value='2026-11-24T14:00:00+08:00'):
                records.write({'id':todo['id'],'state':'completed'},'Lan')
                records.edit_period({'previous':None,'start':'2026-11-24','end':None})
            migrated = LifeRecords(store, 'peter')
            with migrated.transaction() as db:
                db.execute("UPDATE checks SET body=json_set(body,'$.reconstructed',json('true'))")
            chat = SimpleNamespace(life_records=migrated, long_tasks=SimpleNamespace(read_all=dict, history=lambda current: []))
            page = desktop_records(chat, '2026-11')
            self.assertEqual(page['records'][0]['id'],todo['id'])
            self.assertEqual(page['periods'][0]['start'],'2026-11-24')
            self.assertTrue(page['daily_checks']['days']['2026-11-24'][todo['id']]['reconstructed'])

    def test_daily_hint_marks_the_previous_day_after_midnight(self):
        with temporary_calendar('peter') as records:
            with patch('veil.life.life_records.now',return_value='2026-11-20T23:30:00+08:00'):
                todo=records.write({'kind':'note','title':'Diary','repeat':'daily'},'Lan')
            with patch('veil.life.life_records.now',return_value='2026-11-20T23:51:00+08:00'):
                hint=records.claim_daily_hint()
            self.assertIn('2026-11-20',hint['text'])
            with patch('veil.life.life_records.now',return_value='2026-11-21T00:10:00+08:00'):
                result=records.write({'id':todo['id'],'state':'completed','occurrence_day':hint['day']},'Peter')
            self.assertEqual(result['completion_day'],'2026-11-20')
            yesterday=records.daily_checks()['days']['2026-11-20'][todo['id']]
            self.assertEqual(yesterday['state'],'completed')
            self.assertEqual(yesterday['at'][:10],'2026-11-21')
            self.assertNotIn('2026-11-21',records.daily_checks()['days'])
            self.assertEqual(stored_records(records)[0]['state'],'active')
            with patch('veil.life.life_records.now', return_value='2026-11-21T01:00:00+08:00'):
                records.write({'id': todo['id'], 'state': 'completed'}, 'character')
                self.assertEqual(records.pending_daily('2026-11-21'), [])

    def test_shared_records_persist_status_and_protect_lan_owner(self):
        with temporary_calendar('peter') as records:
            store = records.store
            row=records.write({'kind':'plan','title':'Play together','content':'Someday','owner':'共同','date':'2026-11-01'},'Lan')
            changed=records.write({'id':row['id'],'state':'completed'},'Peter')
            self.assertTrue(changed['completed_at'])
            self.assertEqual(changed['created_by'],'user')
            self.assertEqual(changed['updated_by'],'character')
            self.assertEqual(stored_records(LifeRecords(store,'peter'))[0]['state'],'completed')
            self.assertEqual(len(stored_records(records)),1)
            private=records.write({'kind':'note','title':'Lan diary','owner':'Lan'},'Lan')
            # Ticket 385: the calendar is shared; Peter may edit what Lan wrote (she is told) but not delete it.
            edited = records.write({'id':private['id'],'title':'Lan diary','date':'2026-11-23'},'Peter')
            history = json.loads(records.invoke(dict(action='history', id=edited['id']))[0])
            self.assertEqual((edited['created_by'], history[0]['date'], history[0]['title']),
                             ('user', private['date'], 'Lan diary'))
            self.assertEqual(records.invoke(dict(action='delete', id=private['id']))[1], '被拒绝')
            # Ticket 427: plans are calendar records now; Peter creates and converts them here.
            self.assertEqual(records.write({'kind':'plan','title':'Duplicate plan'},'Peter')['kind'],'plan')
            self.assertEqual(records.write({'id':private['id'],'kind':'plan'},'Peter')['kind'],'plan')
            with self.assertRaises(ValueError):
                records.write({'kind':'event','title':'Bad date','date':'2026-02-31'},'Lan')
            peter_note=records.write({'kind':'note','title':'Peter note'},'Peter')
            self.assertEqual(records.write({'id':peter_note['id'],'kind':'plan'},'Peter')['kind'],'plan')
            self.assertEqual(stored_records(records)[1]['title'],'Lan diary')

    def test_daily_todo_resets_at_midnight_and_one_off_notes_fold(self):
        with temporary_calendar('peter') as records:
            store = records.store
            todo=records.write({'kind':'note','title':'Write diary','repeat':'daily','owner':'Peter'},'Lan')
            done=records.write({'id':todo['id'],'state':'completed'},'Peter')
            self.assertEqual(effective(done)['state'],'completed')
            self.assertEqual(effective(done,'2999-01-01')['state'],'active')
            # completing again on a later day works and is not blocked by yesterday's check
            stale=dict(done,completed_at='2000-01-01T00:00:00')
            self.assertEqual(effective(stale)['state'],'active')
            with patch('veil.life.life_records.now', return_value='2099-01-01T12:00:00+08:00'):
                again = records.write({'id': todo['id'], 'state': 'completed'}, 'Peter')
            self.assertTrue(again['completed_at'].startswith('2099-01-01'))
            self.assertEqual(effective(again, '2099-01-01')['state'], 'completed')
            with self.assertRaises(ValueError):
                records.write({'kind':'deadline','title':'x','repeat':'daily'},'Lan')
            with self.assertRaises(ValueError):
                records.write({'kind':'diary','title':'new diary'},'Lan')
            # Ticket 385: moods moved to the two daily slots; a record no longer takes one, old text is kept.
            event=records.write({'kind':'event','title':'Out','mood':'😊','date':'2026-11-03'},'Peter')
            self.assertEqual(event['mood'],'')
            rows=[{'id':str(i),'kind':'note','state':'completed','completed_at':'2026-11-%02dT10:00:00'%(i%28+1)} for i in range(35)]
            archive = LifeRecords(store, 'archive')
            with archive.transaction() as db:
                db.executemany('INSERT INTO records VALUES (?,?)',
                               [(r['id'], json.dumps(dict(r, repeat='none'))) for r in rows])
            visible, folded = archive.desktop_rows()
            self.assertEqual((len(visible),folded),(30,5))
            self.assertEqual({r['id'] for r in visible},{str(i) for i in range(35)}-{'0','1','28','29','30'})
            records=LifeRecords(store,'legacy')
            with records.transaction() as db:
                db.execute('CREATE TABLE archived_diary(id TEXT PRIMARY KEY, body TEXT NOT NULL)')
                db.execute('INSERT INTO archived_diary VALUES (?,?)', ('old', json.dumps({'title': 'Old diary'})))
            self.assertEqual(stored_records(records), [])
            self.assertEqual(json.loads(records.invoke({'action':'list'})[0]),[])
            with self.assertRaises(ValueError):
                records.write({'id':'old','title':'changed'},'Peter')
            with records.transaction() as db:
                archived = db.execute("SELECT body FROM archived_diary WHERE id='old'").fetchone()
                self.assertEqual(json.loads(archived[0])['title'], 'Old diary')
            note=records.write({'kind':'note','title':'Visible','owner':'共同'},'Lan')
            with self.assertRaises(ValueError):
                records.write({'id':note['id'],'kind':'diary'},'Lan')
            self.assertEqual([r['title'] for r in json.loads(records.invoke({'action':'list'})[0])],['Visible'])

    def test_life_list_filters_and_deletion_protects_user_text(self):
        with temporary_calendar('peter') as records:
            plan = records.write({'kind': 'plan', 'title': 'Own plan'}, 'character')
            other = records.write({'kind': 'plan', 'title': 'Lan plan'}, 'user')
            due = records.write({'kind': 'deadline', 'title': 'Own date', 'date': '2027-01-03'}, 'character')
            records.write({'kind': 'event', 'title': 'Own event', 'date': '2027-01-02'}, 'character')
            plans, _, _ = records.invoke({'action': 'list', 'kind': 'plan'})
            self.assertEqual([r['id'] for r in json.loads(plans)], [plan['id'], other['id']])
            dates, _, _ = records.invoke({'action': 'list', 'kind': 'deadline'})
            self.assertEqual([r['id'] for r in json.loads(dates)], [due['id']])
            for item in (plan, due):
                self.assertEqual(records.invoke({'action': 'delete', 'id': item['id']})[0], 'Deleted.')
            self.assertNotEqual(records.invoke({'action': 'delete', 'id': other['id']})[0], 'Deleted.')
            reopened = LifeRecords(records.store, 'peter')
            self.assertEqual([r['title'] for r in stored_records(reopened)], ['Lan plan', 'Own event'])
            with reopened.transaction() as db:
                deleted = [json.loads(body) for body, in db.execute('SELECT body FROM deleted')]
            self.assertIn('character', [item['deleted_by'] for item in deleted])

    def test_delete_keeps_a_copy_and_only_removes_events_and_notes(self):
        with temporary_calendar('peter') as records:
            note=records.write({'kind':'note','title':'Typo','owner':'共同'},'Lan')
            plan=records.write({'kind':'plan','title':'Keep','owner':'共同'},'Lan')
            records.delete(note['id'])
            self.assertEqual([r['id'] for r in stored_records(records)],[plan['id']])
            with records.transaction() as db:
                saved = db.execute('SELECT body FROM deleted').fetchone()[0]
            self.assertIn('Typo',saved)
            with self.assertRaises(ValueError):
                records.delete(plan['id'])
            with self.assertRaises(ValueError):
                records.delete('missing')

if __name__ == '__main__':
    unittest.main()
