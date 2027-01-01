import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from veil.autonomy.investigation_checkpoint import InvestigationCheckpoint
from veil.core.agent_types import now
from veil.core.veil_agent import Store


class FakeLongTasks:
    def __init__(self, task=None):
        self.task = task

    def read(self, key):
        return self.task if self.task and self.task['task_id'] == key else None


def evidence(tool='scribble', path='lab/a.html', state='成功', read_only=False, when=None):
    return {'time': when or now(), 'tool': tool, 'call': tool + ':x', 'state': state,
            'read_only': read_only, 'source': path, 'evidence': ''}


class WorkCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())) / 'data')
        self.long_tasks = FakeLongTasks()
        self.checkpoint = InvestigationCheckpoint(self.store, 'test', self.long_tasks)

    def make(self, rows, goal='build the page', goal_id=None):
        existing = self.checkpoint.read() or {}
        payload = {'id': existing.get('id', 'i1'), 'goal': goal, 'request_id': 'r1', 'status': 'completed',
                   'reason': '', 'updated_at': now(), 'evidence': rows}
        if goal_id:
            payload['long_task_id'] = goal_id
        if 'work' in existing:
            payload['work'] = existing['work']
        self.checkpoint._save(payload)

    def test_view_keeps_evidence_outside_the_prompt_summary(self):
        self.make([evidence(path=str(i)) for i in range(10)])
        self.checkpoint.capture_work()
        self.assertEqual(len(self.checkpoint.work_view()['confirmed']), 10)

    def test_partial_host_result_stays_partial_in_the_checkpoint(self):
        self.make([evidence(tool='shell', path='report.py', state='部分完成')])
        self.assertEqual(self.checkpoint.capture_work()['confirmed'][0]['state'], '部分完成')
        self.assertIn('shell report.py (部分完成;', self.checkpoint.work_context('day', 0))

    def test_user_stop_is_not_failed_work_but_command_failure_is(self):
        self.make([evidence(tool='shell', state='已停止'),
                   evidence(tool='scribble', path='report.py', state='出错')])
        saved = self.checkpoint.capture_work()
        self.assertEqual([row['tool'] for row in saved['failed']], ['scribble'])

    def test_a_read_only_turn_is_not_carried_forward(self):
        self.make([evidence(tool='read_notes', read_only=True)])
        self.assertIsNone(self.checkpoint.capture_work())
        self.assertIsNone(self.checkpoint.work_view())
        self.make([evidence()])
        first = self.checkpoint.capture_work()
        self.assertEqual(first['status'], 'open')
        self.assertEqual(len(first['confirmed']), 1)
        self.assertEqual(self.checkpoint.capture_work()['updated_at'], first['updated_at'])
        self.make([evidence(tool='read_notes', read_only=True)], goal='just checking')
        kept = self.checkpoint.capture_work()
        self.assertEqual(kept['id'], first['id'])
        self.assertEqual(kept['goal'], 'build the page')

    def test_unreadable_goal_preserves_request_evidence(self):
        from unittest.mock import patch

        from veil.core.agent_types import UserError
        self.make([evidence()], goal_id='a')
        with patch.object(self.long_tasks, 'read', side_effect=UserError('damaged')), self.assertLogs(level='WARNING'):
            work = self.checkpoint.capture_work()
        self.assertEqual(work['goal'], 'build the page')
        self.assertTrue(work['confirmed'])

    def test_unrelated_goal_never_replaces_the_actual_request(self):
        self.long_tasks.task = {'task_id': 'other', 'title': 'Packing', 'status': 'active'}
        self.make([evidence()])
        work = self.checkpoint.capture_work()
        self.assertEqual((work['goal'], work['long_task_id']), ('build the page', ''))

    def test_goal_comes_from_the_long_task_and_brings_its_next_step(self):
        self.long_tasks.task = {'task_id': 't1', 'title': 'Six-day hunt', 'goal': 'finish', 'status': 'active',
                                'next_step': 'check the third clue', 'updated_at': now()}
        self.make([evidence()], goal_id='t1')
        saved = self.checkpoint.capture_work()
        self.assertEqual(saved['goal'], 'Six-day hunt')
        self.assertEqual(saved['goal_source'], 'long_task')
        self.assertEqual(saved['next_step'], 'check the third clue')
        self.checkpoint.forget_request_goals({'r1'})
        self.assertEqual(self.checkpoint.work_view()['goal'], 'Six-day hunt')

    def test_unconfirmed_and_rejected_actions_keep_their_state(self):
        self.make([evidence(state='结果未知'), evidence(tool='edit_file', state='被拒绝')])
        saved = self.checkpoint.capture_work()
        self.assertEqual(len(saved['unconfirmed']), 1)
        self.assertEqual(len(saved['failed']), 1)

    def test_a_completed_long_task_closes_the_checkpoint(self):
        self.long_tasks.task = {'task_id': 't1', 'title': 'Done thing', 'goal': 'x', 'status': 'active',
                                'next_step': '', 'updated_at': now()}
        self.make([evidence()], goal_id='t1')
        self.checkpoint.capture_work()
        self.long_tasks.task['status'] = 'completed'
        saved = self.checkpoint.capture_work()
        self.assertEqual(saved['status'], 'closed')

    def test_offer_is_confirmed_once_until_another_history_chunk_is_dropped(self):
        self.make([evidence()])
        self.checkpoint.capture_work()
        self.assertNotEqual(self.checkpoint.work_context('conversation:0', 20), '')
        self.assertNotEqual(self.checkpoint.work_context('conversation:0', 20), '')
        self.assertTrue(self.checkpoint.confirm_work_injection())
        self.assertEqual(self.checkpoint.work_context('conversation:0', 20), '')
        self.assertNotEqual(self.checkpoint.work_context('conversation:0', 40), '')

    def test_lan_can_end_it_and_it_is_not_offered_again(self):
        self.make([evidence()])
        saved = self.checkpoint.capture_work()
        with self.assertRaises(Exception):
            self.checkpoint.close_work('some-other-id')
        self.assertEqual(self.checkpoint.work_view()['status'], 'open')
        self.checkpoint.close_work(saved['id'])
        self.assertEqual(self.checkpoint.work_view()['status'], 'closed')
        self.assertEqual(self.checkpoint.work_context('conversation:9', 0), '')
        self.checkpoint.capture_work()
        self.assertEqual(self.checkpoint.work_view()['status'], 'closed')
        self.make([evidence(path='lab/b.html')], goal='another task')
        new = self.checkpoint.capture_work()
        self.assertEqual((new['status'], new['goal']), ('open', 'another task'))

    def test_old_work_remains_readable_without_automatic_injection(self):
        self.make([evidence()])
        self.checkpoint.capture_work()
        value = self.checkpoint.read()
        value['work']['updated_at'] = (datetime.now().astimezone() - timedelta(hours=49)).isoformat()
        self.checkpoint._save(value)
        self.assertEqual(self.checkpoint.work_view()['status'], 'open')
        self.assertEqual(self.checkpoint.work_context('conversation:1', 0), '')

    def test_stale_evidence_is_not_injected_from_a_recent_saved_work_checkpoint(self):
        self.make([evidence()])
        self.checkpoint.capture_work()
        value = self.checkpoint.read()
        value['work']['confirmed'][0]['time'] = (datetime.now().astimezone() - timedelta(hours=49)).isoformat()
        value['work']['confirmed'][0]['path'] = 'lab/stale.html'
        value['work']['confirmed'].append(self.checkpoint._work_row(evidence(path='lab/recent.html')))
        self.checkpoint._save(value)
        block = self.checkpoint.work_context('fresh', 0)
        self.assertNotIn('lab/stale.html', block)
        self.assertIn('lab/recent.html', block)
        self.assertIn('lab/stale.html', repr(self.checkpoint.read()['work']))

    def test_broken_file_is_not_shown_and_never_injected(self):
        path = self.store.root / 'test' / 'investigation-checkpoint.json'
        path.parent.mkdir(parents=True)
        path.write_text('{not json', encoding='utf-8')
        self.assertIsNone(self.checkpoint.work_view())
        self.assertEqual(self.checkpoint.work_context('conversation:0', 0), '')

    def test_a_later_turn_without_a_recorded_goal_does_not_erase_the_known_goal(self):
        self.make([evidence()])
        self.checkpoint.capture_work()
        self.make([evidence(path='lab/b.html')], goal='')
        saved = self.checkpoint.capture_work()
        self.assertEqual(saved['goal'], 'build the page')

    def test_a_different_completed_task_does_not_close_this_work(self):
        self.make([evidence()])
        saved = self.checkpoint.capture_work()
        full = self.checkpoint.read()
        full['work']['long_task_id'] = 'taskB'
        full['evidence'] = []
        self.checkpoint._save(full)
        self.long_tasks.task = {'task_id': 'taskA', 'title': 'Other', 'goal': 'x', 'status': 'completed',
                                'next_step': '', 'updated_at': now()}
        kept = self.checkpoint.capture_work()
        self.assertEqual(kept['status'], 'open')
        self.assertEqual(kept['id'], saved['id'])

    def test_new_investigation_task_preserves_open_work_checkpoint(self):
        self.make([evidence()])
        self.checkpoint.complete()
        saved = self.checkpoint.capture_work()
        self.assertIsNotNone(saved)
        self.checkpoint.record('new investigation goal', 'req-2', 'read_notes',
                               {'path': 'notes.txt'}, '成功', 'notes.txt', 'ok')
        reloaded = self.checkpoint.work_view()
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded['id'], saved['id'])
        self.assertEqual(reloaded['status'], 'open')
        self.checkpoint.forget_request_goals({'r1'})
        task = self.checkpoint.read()
        self.assertEqual(task['goal'], 'new investigation goal')
        self.assertEqual(task['work']['goal'], '')
        self.assertTrue(task['work']['confirmed'])

    def test_stale_investigation_evidence_is_not_copied_into_new_work(self):
        old_time = (datetime.now().astimezone() - timedelta(hours=72)).isoformat()
        payload = {
            'id': 'old-i1', 'goal': 'old month-ago topic', 'request_id': 'r-old',
            'status': 'interrupted', 'reason': 'tool_failure', 'updated_at': old_time,
            'evidence': [evidence(tool='scribble', path='lab/old.txt', state='成功', read_only=False, when=old_time)],
        }
        self.checkpoint._save(payload)
        self.long_tasks.task = {'task_id': 't1', 'title': 'Current task', 'goal': 'finish',
                                'status': 'active', 'next_step': 'step 2', 'updated_at': now()}
        self.assertIsNone(self.checkpoint.capture_work())

if __name__ == '__main__':
    unittest.main()
