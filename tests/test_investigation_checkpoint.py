import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from veil.autonomy.investigation_checkpoint import InvestigationCheckpoint
from veil.core.veil_agent import Store


class InvestigationCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'data')

    def test_persists_real_tool_states_and_resumes_from_goal_not_a_plan(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        checkpoint.record('Find the fictional answer.', 'request-1', 'read_text_file',
                          {'path': 'notes.txt'}, '成功', 'notes.txt', 'confirmed fictional fact')
        checkpoint.record('Find the fictional answer.', 'request-1', 'write_file',
                          {'path': 'answer.txt'}, '被拒绝', 'answer.txt', 'approval denied')
        checkpoint.record('Find the fictional answer.', 'request-1', 'write_file',
                          {'path': 'answer.txt'}, '结果未知', 'answer.txt', 'process ended after dispatch')
        checkpoint.interrupt('step_limit')

        saved = checkpoint.read()
        self.assertEqual(saved['status'], 'interrupted')
        self.assertEqual([item['state'] for item in saved['evidence']], ['成功', '被拒绝', '结果未确认'])
        self.assertEqual([item['read_only'] for item in saved['evidence']], [True, False, False])

        reopened = InvestigationCheckpoint(self.store, 'test')
        reopened.capture_work()
        context = reopened.work_context('test-conversation', 0)
        self.assertIn('Find the fictional answer.', context)
        self.assertIn('confirmed fictional fact', context)
        self.assertIn('unconfirmed outcomes', context)
        self.assertIsNone(checkpoint.resume_guard('read_text_file', {'path': 'notes.txt'}))
        self.assertIn('unknown outcome', checkpoint.resume_guard('write_file', {'path': 'answer.txt'}))

    def test_unrelated_chat_does_not_change_an_interrupted_checkpoint(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        checkpoint.record('Investigate A.', 'request-1', 'read_text_file',
                          {'path': 'a.txt'}, '出错', 'a.txt', 'fictional error')
        checkpoint.interrupt('context_limit')

        self.assertIn('Investigate A.', checkpoint.work_context('test-conversation', 0))
        self.assertEqual(checkpoint.read()['goal'], 'Investigate A.')
        self.assertEqual(checkpoint.read()['reason'], 'context_limit')

    def test_resumed_execution_records_unknown_outcome_and_latest_stop_reason(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        checkpoint.record('Investigate A.', 'request-1', 'write_file', {'path': 'a.txt'},
                          '结果未知', 'a.txt', 'execution started')
        checkpoint.interrupt('step_limit')

        checkpoint.record('Investigate A.', 'request-2', 'write_file', {'path': 'a.txt'},
                          '结果未知', 'a.txt', 'resumed execution started', resuming=True)
        checkpoint.interrupt('user_stop', 'request-2', resuming=True)

        saved = checkpoint.read()
        self.assertEqual(saved['reason'], 'user_stop')
        self.assertEqual(saved['evidence'][-1]['state'], '结果未确认')
        self.assertIn('unknown outcome', checkpoint.resume_guard('write_file', {'path': 'a.txt'}))

    def test_user_verified_nonexecution_releases_only_the_matching_checkpoint(self):
        from veil.chat.chat_search import verify_autonomous_action
        from veil.core.facts import tool_arguments_hash
        import json

        checkpoint = InvestigationCheckpoint(self.store, 'test')
        for call_id in ('a', 'b'):
            args = {'path': call_id + '.txt'}
            checkpoint.record('Investigate A.', 'request-1', 'write_file', args, '结果未知',
                              args['path'], '', call_id=call_id)
            self.store.append('test/tools.jsonl', {
                'request_id': 'request-1', 'call_id': call_id, 'tool': 'write_file', 'state': '结果未知',
                'arguments_hash': tool_arguments_hash(json.dumps(args)), 'foreground_unknown': True,
                'side_effect': True, 'path': args['path'],
            })
        self.assertTrue(verify_autonomous_action(self.store, 'test', 'request-1', 'a',
                                                'not_executed', 'Confirmed in fixture', allow_foreground=True))
        self.assertIsNone(checkpoint.resume_guard('write_file', {'path': 'a.txt'}))
        self.assertIn('do not replay', checkpoint.resume_guard('write_file', {'path': 'b.txt'}))

    def test_rejected_stopped_and_unknown_side_effects_are_blocked(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        for state, path in (('被拒绝', 'rejected.txt'), ('已停止', 'stopped.txt'),
                            ('结果未知', 'unknown.txt')):
            checkpoint.record('Investigate A.', 'request-1', 'write_file', {'path': path},
                              state, path, 'synthetic outcome')
            self.assertIn('do not replay', checkpoint.resume_guard('write_file', {'path': path}))

    def test_interruption_survives_completion_unless_its_owner_resumes(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        checkpoint.record('Investigate A.', 'request-1', 'read_text_file',
                          {'path': 'a.txt'}, '成功', 'a.txt', 'confirmed fact')
        checkpoint.interrupt('step_limit', 'request-1')

        checkpoint.complete('unrelated-request')
        self.assertEqual(checkpoint.read()['status'], 'interrupted')
        checkpoint.complete('request-2', resuming=True)
        self.assertEqual(checkpoint.read()['status'], 'completed')

    def test_production_alias_is_classified_by_canonical_name(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        checkpoint.record('Read the notes.', 'request-1', 'read_the_notes',
                          {'path': 'notes.txt'}, '成功', 'notes.txt', 'confirmed fact',
                          canonical_name='read_text_file')
        checkpoint.interrupt('step_limit', 'request-1')

        saved = checkpoint.read()
        self.assertTrue(saved['evidence'][0]['read_only'])
        self.assertIsNone(checkpoint.resume_guard('read_the_notes', {'path': 'notes.txt'}))

        # A stale read-only result must be allowed through for an on-demand recheck.
        with checkpoint.store.mutex:
            saved = checkpoint._read()
            saved['evidence'][0]['time'] = (
                datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
            checkpoint._save(saved)
        self.assertIsNone(checkpoint.resume_guard('read_the_notes', {'path': 'notes.txt'}))

    def test_production_alias_side_effect_is_still_blocked(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        checkpoint.record('Write the answer.', 'request-1', 'scribble',
                          {'path': 'answer.txt'}, '成功', 'answer.txt', 'written',
                          canonical_name='write_file')
        checkpoint.interrupt('step_limit', 'request-1')

        saved = checkpoint.read()
        self.assertFalse(saved['evidence'][0]['read_only'])
        self.assertIn('already completed',
                      checkpoint.resume_guard('scribble', {'path': 'answer.txt'}))

    def test_partial_wake_blocks_replayed_write_but_allows_read_only(self):
        from veil.autonomy.investigation_checkpoint import tool_arguments_hash
        self.store.append('test/autonomy.jsonl', {
            'started_at': '2026-12-09T19:30:00+08:00',
            'finished_at': '2026-12-09T19:39:00+08:00',
            'result': '部分完成',
            'result_reason': '未成功或结果不可用的工具操作：run_command（出错）',
            'tools': [{'tool': 'mcp__nowhere__walk', 'state': '成功'}, {'tool': 'run_command', 'state': '出错'}],
        })
        self.store.append('test/tools.jsonl', {
            'request_id': 'req-1', 'call_id': 'req-1:0:c1', 'tool': 'mcp__nowhere__walk',
            'canonical_name': 'mcp__nowhere__walk', 'state': '成功', 'side_effect': True,
            'autonomy_run_id': '2026-12-09T19:30:00+08:00',
            'arguments_hash': tool_arguments_hash('{}'),
        })
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        guard = checkpoint.tool_replay_guard(
            autonomy=True, checkpoint_resuming=False, history_events=[],
            regeneration_parent_message_id=None, retry_of_request_id=None,
        )
        self.assertIn('do not replay', guard('mcp__nowhere__walk', {}, 'mcp__nowhere__walk', True))
        self.assertIsNone(guard('mcp__nowhere__where_am_i', {}, 'mcp__nowhere__where_am_i', False))

        # A genuinely interrupted wake (e.g. crash or program stop) still blocks replay.
        self.store.append('test/autonomy.jsonl', {
            'started_at': '2026-12-09T20:00:00+08:00',
            'finished_at': '2026-12-09T20:05:00+08:00',
            'result': '部分完成',
            'result_reason': '后台任务中断；存在未确认的工具结果时，必须先核实效果再继续。',
            'tools': [{'tool': 'mcp__nowhere__walk', 'state': '成功'}],
        })
        self.store.append('test/tools.jsonl', {
            'request_id': 'req-2', 'call_id': 'req-2:0:c1', 'tool': 'mcp__nowhere__walk',
            'canonical_name': 'mcp__nowhere__walk', 'state': '成功', 'side_effect': True,
            'autonomy_run_id': '2026-12-09T20:00:00+08:00',
            'arguments_hash': tool_arguments_hash('{}'),
        })
        guard2 = checkpoint.tool_replay_guard(
            autonomy=True, checkpoint_resuming=False, history_events=[],
            regeneration_parent_message_id=None, retry_of_request_id=None,
        )
        self.assertIn('do not replay', guard2('mcp__nowhere__walk', {}, 'mcp__nowhere__walk', True))

    def test_sticker_edits_with_unknown_results_are_not_replayed(self):
        from veil.core.facts import tool_arguments_hash

        tool = 'stickers'
        args = {'pack': 'own', 'delete': 'dot'}
        stamp = '2026-12-09T19:30:00+08:00'
        self.store.append('test/autonomy.jsonl', {
            'started_at': stamp, 'finished_at': '2026-12-09T19:39:00+08:00',
            'result': '未完成',
        })
        self.store.append('test/tools.jsonl', {
            'request_id': 'old', 'call_id': 'old-c1', 'tool': tool, 'canonical_name': tool,
            'side_effect': True, 'autonomy_run_id': stamp,
            'arguments_hash': tool_arguments_hash(args), 'state': '结果未确认',
        })
        guard = InvestigationCheckpoint(self.store, 'test').tool_replay_guard(
            autonomy=True, checkpoint_resuming=False, history_events=[],
            regeneration_parent_message_id=None, retry_of_request_id=None,
        )
        self.assertIn('do not replay', guard(tool, args, tool, True))
        self.assertIsNone(guard(tool, {'pack': 'own'}, tool, False))

    def test_garden_can_poll_next_wake_after_a_confirmed_poll_not_an_unknown_one(self):
        from veil.core.facts import tool_arguments_hash

        tool = 'mcp__galatea_garden__list_notifications'
        stamp = '2026-12-09T19:30:00+08:00'
        self.store.append('test/autonomy.jsonl', {
            'started_at': stamp, 'finished_at': '2026-12-09T19:39:00+08:00',
            'result': '部分完成',
        })
        row = {
            'request_id': 'old', 'call_id': 'old-c1', 'tool': tool, 'canonical_name': tool,
            'side_effect': True, 'autonomy_run_id': stamp,
            'arguments_hash': tool_arguments_hash('{}'), 'state': '成功',
        }
        self.store.append('test/tools.jsonl', row)
        checkpoint = InvestigationCheckpoint(self.store, 'test')

        def verdict(current=()):
            guard = checkpoint.tool_replay_guard(
                autonomy=True, checkpoint_resuming=False, history_events=[], current_rows=current,
                regeneration_parent_message_id=None, retry_of_request_id=None,
            )
            return guard(tool, {}, tool, True)

        self.assertIsNone(verdict())
        self.assertIn('do not replay', verdict([dict(row, request_id='current', call_id='current-c1')]))
        self.store.append('test/tools.jsonl', dict(row, request_id='other', call_id='other-c1', state='结果未确认'))
        self.assertIn('do not replay', verdict())

    def test_existing_workspace_move_uses_destination_for_legacy_receipt_guard(self):
        from veil.autonomy.long_tasks import LongTaskStore

        tasks = LongTaskStore(self.store, 'test')
        tasks.invoke('long_task_update', {'action': 'create', 'title': 'Test', 'goal': 'Move once'})
        task = tasks.read()
        task['pending_action'] = {'tool': 'move_lab_file', 'target': 'lab/old.txt',
                                  'started_at': task['created_at']}
        tasks.path.write_text(json.dumps(task), encoding='utf8')
        checkpoint = InvestigationCheckpoint(self.store, 'test', tasks)
        guard = checkpoint.tool_replay_guard(autonomy=True, checkpoint_resuming=False, history_events=[],
            regeneration_parent_message_id=None, retry_of_request_id=None)
        for destination, should_block in [('lab/old.txt', True), ('lab/new.txt', False)]:
            args = {'source': 'lab/from.txt', 'destination': destination}
            target = tasks.checkpoint_target('move_lab_file', args, 'move_lab_file')
            self.assertEqual(bool(guard('move_lab_file', args, 'move_lab_file', True, target)), should_block)

    def test_retry_can_reobserve_window_but_cannot_repeat_write(self):
        from veil.core.facts import tool_arguments_hash
        for name in ('windows_foreground', 'windows_list', 'windows_observe', 'write_file'):
            args = {'window_id': 'w-1'} if name == 'windows_observe' else {}
            self.store.append('test/tools.jsonl', {
                'request_id': 'original', 'call_id': name, 'tool': name,
                'canonical_name': name, 'arguments_hash': tool_arguments_hash(json.dumps(args)),
                'state': '成功', 'detail': 'previous result',
            })
        guard = InvestigationCheckpoint(self.store, 'test').tool_replay_guard(
            autonomy=False, checkpoint_resuming=False, history_events=[],
            regeneration_parent_message_id=None, retry_of_request_id='original')
        for name in ('windows_foreground', 'windows_list', 'windows_observe'):
            args = {'window_id': 'w-1'} if name == 'windows_observe' else {}
            self.assertIsNone(guard(name, args, name, None))
        self.assertIn('earlier attempt', guard('write_file', {}, 'write_file', None))

    def test_wake_presence_text_reports_idle_lock_and_phone_source(self):
        from types import SimpleNamespace
        from veil.autonomy.wake_context import presence_text

        stamp = datetime(2026, 12, 9, 22, 20, tzinfo=timezone(timedelta(hours=8)))
        clock = SimpleNamespace(observed_idle_seconds=lambda: 6120.0)
        controller = SimpleNamespace(
            glance=SimpleNamespace(_input_clock=clock, platform_enabled=False),
            _desktop_lock_probe=lambda: 'desktop unlocked',
        )
        rows = [
            {'role': 'user', 'time': '2026-12-09T22:15:00+08:00', 'source': 'phone', 'content': 'hi'},
            {'role': 'assistant', 'time': '2026-12-09T22:16:00+08:00', 'content': 'hey'},
        ]
        line = presence_text(controller, rows, stamp)
        self.assertIn('20:38 (1h 42m ago)', line)
        self.assertIn('desktop unlocked', line)
        self.assertIn('last chat message from phone 5m ago at 22:15', line)

        bare = SimpleNamespace(glance=None)
        self.assertEqual(presence_text(bare, [], stamp), '')
        # An unknown or missing entry source stays empty instead of being guessed as the computer.
        self.assertNotIn('last chat message from', presence_text(
            controller, [{'role': 'user', 'time': rows[0]['time']}], stamp))
        self.assertNotIn('last chat message from', presence_text(
            controller, [{'role': 'user', 'time': rows[0]['time'], 'source': 'guess'}], stamp))
        desktop = presence_text(controller, [
            {'role': 'user', 'time': rows[0]['time'], 'content': 'hi', 'source': 'desktop'},
            {'role': 'assistant', 'time': '2026-12-09T22:17:00+08:00', 'content': 'hey'},
        ], stamp)
        self.assertIn('last chat message from desktop 5m ago at 22:15', desktop)
        # Peter's reply, a system notice and a recalled message are not Lan's last message.
        recalled = presence_text(controller, [
            {'role': 'user', 'time': rows[0]['time'], 'content': 'hi', 'source': 'phone'},
            {'role': 'user', 'time': '2026-12-09T22:16:00+08:00', 'content': '[Message recalled]',
             'source': 'desktop', 'recalled': True},
            {'role': 'assistant', 'time': '2026-12-09T22:17:00+08:00', 'content': 'hey'},
            {'role': 'system', 'time': '2026-12-09T22:18:00+08:00', 'content': 'notice'},
        ], stamp)
        self.assertIn('last chat message from phone', recalled)

    def test_idle_clock_never_reports_program_start_as_recent_human_input(self):
        from veil.windows.desktop_access import IdleClock
        ticks = [10_000]
        last_input = [8_000]
        clock = IdleClock(lambda: last_input[0], lambda: ticks[0])
        ticks[0] = 15_000
        self.assertIsNone(clock.observed_idle_seconds())
        last_input[0] = 14_000
        self.assertEqual(clock.observed_idle_seconds(), 1)

    def test_production_alias_exclusion_uses_canonical_name(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        checkpoint.record('Stay quiet.', 'request-1', 'ghost_mode', {},
                          '成功', 'silence', '', canonical_name='stay_silent')
        self.assertIsNone(checkpoint.read())


if __name__ == '__main__':
    unittest.main()
