from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from veil.autonomy.investigation_checkpoint import InvestigationCheckpoint
from veil.core.agent_types import now
from veil.core.veil_agent import Store


class FakeLongTasks:
    def __init__(self, task=None):
        self.task = task

    def read(self):
        return self.task


def evidence(tool='write_file', path='lab/a.html', state='成功', read_only=False, when=None):
    return {'time': when or now(), 'tool': tool, 'call': tool + ':x', 'state': state,
            'read_only': read_only, 'source': path, 'evidence': ''}


class WorkCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'data')
        self.long_tasks = FakeLongTasks()
        self.checkpoint = InvestigationCheckpoint(self.store, 'test', self.long_tasks)

    def make(self, rows, goal='build the page'):
        existing = self.checkpoint.read() or {}
        payload = {'id': existing.get('id', 'i1'), 'goal': goal, 'request_id': 'r1', 'status': 'completed',
                   'reason': '', 'updated_at': now(), 'evidence': rows}
        if 'work' in existing:
            payload['work'] = existing['work']
        self.checkpoint._save(payload)

    def test_a_side_effect_turn_becomes_an_open_checkpoint(self):
        self.make([evidence(), evidence(tool='read_text_file', path='lab/a.html', state='成功', read_only=True)])
        saved = self.checkpoint.capture_work()
        self.assertEqual(saved['status'], 'open')
        self.assertEqual(saved['goal'], 'build the page')
        self.assertEqual(len(saved['confirmed']), 1)
        self.assertEqual(saved['next_step'], '')

    def test_partial_lab_result_stays_partial_in_the_checkpoint(self):
        self.make([evidence(tool='run_lab_python', path='report.py', state='部分完成')])
        self.assertEqual(self.checkpoint.capture_work()['confirmed'][0]['state'], '部分完成')
        self.assertIn('run_lab_python report.py (部分完成;', self.checkpoint.work_context('day', 0))

    def test_user_stop_is_not_failed_work_but_lab_failure_is(self):
        self.make([evidence(tool='workbench', state='已停止'),
                   evidence(tool='run_lab_python', path='report.py', state='出错')])
        saved = self.checkpoint.capture_work()
        self.assertEqual([row['tool'] for row in saved['failed']], ['run_lab_python'])

    def test_a_read_only_turn_is_not_carried_forward(self):
        self.make([evidence(tool='read_text_file', read_only=True)])
        self.assertIsNone(self.checkpoint.capture_work())
        self.assertIsNone(self.checkpoint.work_view())

    def test_read_only_turn_does_not_overwrite_unfinished_work(self):
        self.make([evidence()])
        first = self.checkpoint.capture_work()
        self.make([evidence(tool='read_text_file', read_only=True)], goal='just checking')
        kept = self.checkpoint.capture_work()
        self.assertEqual(kept['id'], first['id'])
        self.assertEqual(kept['goal'], 'build the page')

    def test_goal_comes_from_the_long_task_and_brings_its_next_step(self):
        self.long_tasks.task = {'task_id': 't1', 'title': 'Six-day hunt', 'goal': 'finish', 'status': 'active',
                                'next_step': 'check the third clue', 'updated_at': now()}
        self.make([evidence()])
        saved = self.checkpoint.capture_work()
        self.assertEqual(saved['goal'], 'Six-day hunt')
        self.assertEqual(saved['goal_source'], 'long_task')
        self.assertEqual(saved['next_step'], 'check the third clue')

    def test_unconfirmed_and_rejected_actions_keep_their_state(self):
        self.make([evidence(state='结果未知'), evidence(tool='edit_file', state='被拒绝')])
        saved = self.checkpoint.capture_work()
        self.assertEqual(len(saved['unconfirmed']), 1)
        self.assertEqual(len(saved['failed']), 1)

    def test_a_completed_long_task_closes_the_checkpoint(self):
        self.long_tasks.task = {'task_id': 't1', 'title': 'Done thing', 'goal': 'x', 'status': 'active',
                                'next_step': '', 'updated_at': now()}
        self.make([evidence()])
        self.checkpoint.capture_work()
        self.long_tasks.task['status'] = 'completed'
        saved = self.checkpoint.capture_work()
        self.assertEqual(saved['status'], 'closed')

    def test_context_is_offered_once_per_conversation(self):
        self.make([evidence()])
        self.checkpoint.capture_work()
        first = self.checkpoint.work_context('conversation:0', 0)
        self.assertIn('goal: build the page', first)
        self.assertTrue(self.checkpoint.confirm_work_injection())
        self.assertEqual(self.checkpoint.work_context('conversation:0', 0), '')
        second = self.checkpoint.work_context('conversation:120', 0)
        self.assertIn('goal: build the page', second)

    def test_a_dropped_history_chunk_offers_it_again(self):
        self.make([evidence()])
        self.checkpoint.capture_work()
        self.assertNotEqual(self.checkpoint.work_context('conversation:0', 20), '')
        self.checkpoint.confirm_work_injection()
        self.assertEqual(self.checkpoint.work_context('conversation:0', 20), '')
        self.assertNotEqual(self.checkpoint.work_context('conversation:0', 40), '')

    def test_lan_can_end_it_and_it_is_not_offered_again(self):
        self.make([evidence()])
        saved = self.checkpoint.capture_work()
        self.checkpoint.close_work(saved['id'])
        self.assertEqual(self.checkpoint.work_view()['status'], 'closed')
        self.assertEqual(self.checkpoint.work_context('conversation:9', 0), '')
        self.checkpoint.capture_work()
        self.assertEqual(self.checkpoint.work_view()['status'], 'closed')

    def test_an_unchanged_turn_does_not_extend_the_expiry(self):
        self.make([evidence()])
        first = self.checkpoint.capture_work()
        stamp = first['updated_at']
        again = self.checkpoint.capture_work()
        self.assertEqual(again['updated_at'], stamp)

    def test_old_work_is_expired(self):
        self.make([evidence()])
        self.checkpoint.capture_work()
        value = self.checkpoint.read()
        value['work']['updated_at'] = (datetime.now().astimezone() - timedelta(hours=49)).isoformat()
        self.checkpoint._save(value)
        self.assertEqual(self.checkpoint.work_view()['status'], 'expired')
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

    def test_new_work_replaces_a_closed_one(self):
        self.make([evidence()])
        self.checkpoint.capture_work()
        self.checkpoint.close_work()
        self.make([evidence(path='lab/b.html')], goal='another task')
        saved = self.checkpoint.capture_work()
        self.assertEqual(saved['status'], 'open')
        self.assertEqual(saved['goal'], 'another task')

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

    def test_an_offer_is_not_consumed_until_the_request_goes_out(self):
        self.make([evidence()])
        self.checkpoint.capture_work()
        self.assertNotEqual(self.checkpoint.work_context('conversation:0', 0), '')
        self.assertNotEqual(self.checkpoint.work_context('conversation:0', 0), '')
        self.assertTrue(self.checkpoint.confirm_work_injection())
        self.assertEqual(self.checkpoint.work_context('conversation:0', 0), '')

    def test_closing_requires_the_same_checkpoint(self):
        self.make([evidence()])
        saved = self.checkpoint.capture_work()
        with self.assertRaises(Exception):
            self.checkpoint.close_work('some-other-id')
        self.assertEqual(self.checkpoint.work_view()['status'], 'open')
        self.checkpoint.close_work(saved['id'])
        self.assertEqual(self.checkpoint.work_view()['status'], 'closed')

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
        self.checkpoint.record('new investigation goal', 'req-2', 'read_text_file',
                               {'path': 'notes.txt'}, '成功', 'notes.txt', 'ok')
        reloaded = self.checkpoint.work_view()
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded['id'], saved['id'])
        self.assertEqual(reloaded['status'], 'open')

    def test_stale_investigation_evidence_is_not_copied_into_new_work(self):
        old_time = (datetime.now().astimezone() - timedelta(hours=72)).isoformat()
        payload = {
            'id': 'old-i1', 'goal': 'old month-ago topic', 'request_id': 'r-old',
            'status': 'interrupted', 'reason': 'tool_failure', 'updated_at': old_time,
            'evidence': [evidence(tool='write_file', path='lab/old.txt', state='成功', read_only=False, when=old_time)],
        }
        self.checkpoint._save(payload)
        self.long_tasks.task = {'task_id': 't1', 'title': 'Current task', 'goal': 'finish',
                                'status': 'active', 'next_step': 'step 2', 'updated_at': now()}
        self.assertIsNone(self.checkpoint.capture_work())

    def test_peter_config_enables_the_checkpoint(self):
        import tomllib
        root = Path(__file__).resolve().parents[1]
        with (root / 'characters' / 'peter' / 'character.toml').open('rb') as handle:
            peter = tomllib.load(handle)
        self.assertTrue(peter['context']['work_checkpoint'])


if __name__ == '__main__':
    unittest.main()
