import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from veil.autonomy.investigation_checkpoint import InvestigationCheckpoint
from veil.core.facts import tool_arguments_hash
from veil.core.veil_agent import Store


class InvestigationCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'data')

    def test_persists_real_tool_states_and_resumes_from_goal_not_a_plan(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        checkpoint.record('Find the fictional answer.', 'request-1', 'read_notes',
                          {'path': 'notes.txt'}, '成功', 'notes.txt', 'confirmed fictional fact')
        checkpoint.record('Find the fictional answer.', 'request-1', 'scribble',
                          {'path': 'answer.txt'}, '被拒绝', 'answer.txt', 'approval denied')
        checkpoint.record('Find the fictional answer.', 'request-1', 'scribble',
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
        self.assertIsNone(checkpoint.resume_guard('read_notes', {'path': 'notes.txt'}))
        self.assertIn('unknown outcome', checkpoint.resume_guard('scribble', {'path': 'answer.txt'}))

    def test_resumed_execution_records_unknown_outcome_and_latest_stop_reason(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        checkpoint.record('Investigate A.', 'request-1', 'scribble', {'path': 'a.txt'},
                          '结果未知', 'a.txt', 'execution started')
        checkpoint.interrupt('step_limit')

        checkpoint.record('Investigate A.', 'request-2', 'scribble', {'path': 'a.txt'},
                          '结果未知', 'a.txt', 'resumed execution started', resuming=True)
        checkpoint.interrupt('user_stop', 'request-2', resuming=True)

        saved = checkpoint.read()
        self.assertEqual(saved['reason'], 'user_stop')
        self.assertEqual(saved['evidence'][-1]['state'], '结果未确认')
        self.assertIn('unknown outcome', checkpoint.resume_guard('scribble', {'path': 'a.txt'}))

    def test_user_verified_nonexecution_releases_only_the_matching_checkpoint(self):
        from tests.timeline_support import historical_user_receipt

        checkpoint = InvestigationCheckpoint(self.store, 'test')
        for call_id in ('a', 'b'):
            args = {'path': call_id + '.txt'}
            checkpoint.record('Investigate A.', 'request-1', 'scribble', args, '结果未知',
                              args['path'], '', call_id=call_id)
            self.store.append('test/tools.jsonl', {
                'request_id': 'request-1', 'call_id': call_id, 'tool': 'scribble', 'state': '结果未知',
                'arguments_hash': tool_arguments_hash(json.dumps(args)), 'foreground_unknown': True,
                'side_effect': True, 'path': args['path'],
            })
        historical_user_receipt(self.store, 'test', 'request-1', 'a',
                                                'not_executed', 'Confirmed in fixture')
        self.assertIsNone(checkpoint.resume_guard('scribble', {'path': 'a.txt'}))
        self.assertIn('do not replay', checkpoint.resume_guard('scribble', {'path': 'b.txt'}))

    def test_old_checkpoint_released_only_by_matching_renamed_receipt(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        args = {'path': 'synthetic.txt'}
        digest = tool_arguments_hash(json.dumps(args))
        checkpoint.record('Investigate fixture.', 'request-old', 'write_file', args, '结果未知',
                          args['path'], '', call_id='original', side_effect=True)
        terminal = {'request_id': 'request-old', 'call_id': 'original', 'tool': 'shell',
                    'arguments_hash': digest, 'state': '已核实未执行', 'verified_by': 'user',
                    'path': args['path']}
        self.store.append('test/tools.jsonl', terminal)
        self.assertIn('do not replay', checkpoint.resume_guard('scribble', args))
        terminal['tool'] = 'scribble'
        self.store.append('test/tools.jsonl', {**terminal, 'arguments_hash': 'wrong-hash'})
        self.assertIn('do not replay', checkpoint.resume_guard('scribble', args))
        self.store.append('test/tools.jsonl', terminal)
        self.assertIsNone(checkpoint.resume_guard('scribble', args))
        self.store.append('test/tools.jsonl', {**terminal, 'tool': 'shell'})
        self.assertIn('do not replay', checkpoint.resume_guard('scribble', args))
        self.store.append('test/tools.jsonl', terminal)
        checkpoint.record('Investigate fixture.', 'request-new', 'scribble', args, '结果未知',
                          args['path'], '', call_id='new', side_effect=True, resuming=True)
        checkpoint.record('Investigate fixture.', 'request-new', 'scribble', args, '成功',
                          args['path'], '', call_id='new', side_effect=True, resuming=True)
        self.assertEqual([(row['tool'], row['state']) for row in checkpoint.read()['evidence']],
                         [('scribble', '成功')])

    def test_renamed_checkpoint_consolidates_exact_call_and_preserves_different_arguments(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        args = {'path': 'fixture.txt'}
        checkpoint.record('Inspect fixture.', 'request-old', 'write_file', args, '结果未知',
                          args['path'], '', side_effect=True)
        checkpoint.record('Inspect fixture.', 'request-old', 'scribble', {'path': 'other.txt'}, '成功',
                          'other.txt', '', side_effect=True)
        self.assertIn('do not replay', checkpoint.resume_guard('scribble', args))
        checkpoint.record('Inspect fixture.', 'request-old', 'write_file', args, '结果未知',
                          args['path'], '', side_effect=True)
        checkpoint.record('Inspect fixture.', 'request-old', 'scribble', args, '成功',
                          args['path'], '', side_effect=True)
        rows = checkpoint.read()['evidence']
        self.assertEqual([r['state'] for r in rows], ['结果未确认', '成功', '成功'])
        self.assertEqual(rows[-1]['tool'], 'scribble')

    def test_custom_old_checkpoint_name_requires_matching_persisted_receipt(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        args = {'path': 'fixture.txt'}
        checkpoint.record('Inspect fixture.', 'request-old', 'save_it', args, '成功',
                          args['path'], '', side_effect=True, call_id='old')
        receipt = {'request_id': 'request-old', 'call_id': 'old', 'tool': 'save_it',
                   'canonical_name': 'write_file', 'arguments_hash': tool_arguments_hash(json.dumps(args)),
                   'state': '成功'}
        self.store.append('test/tools.jsonl', {**receipt, 'request_id': 'unrelated'})
        self.assertIsNone(checkpoint.resume_guard('scribble', args))
        self.store.append('test/tools.jsonl', receipt)
        self.assertIn('do not replay', checkpoint.resume_guard('scribble', args))
        self.assertIsNone(checkpoint.resume_guard('shell', args))
        self.assertIsNone(checkpoint.resume_guard('scribble', {'path': 'other.txt'}))

    def test_rejected_stopped_and_unknown_side_effects_are_blocked(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        for state, path in (('被拒绝', 'rejected.txt'), ('已停止', 'stopped.txt'),
                            ('结果未知', 'unknown.txt')):
            checkpoint.record('Investigate A.', 'request-1', 'scribble', {'path': path},
                              state, path, 'synthetic outcome')
            self.assertIn('do not replay', checkpoint.resume_guard('scribble', {'path': path}))

    def test_interruption_survives_completion_unless_its_owner_resumes(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        checkpoint.record('Investigate A.', 'request-1', 'read_notes',
                          {'path': 'a.txt'}, '成功', 'a.txt', 'confirmed fact')
        checkpoint.interrupt('step_limit', 'request-1')

        self.assertIn('Investigate A.', checkpoint.work_context('test-conversation', 0))
        checkpoint.complete('unrelated-request')
        saved = checkpoint.read()
        self.assertEqual((saved['status'], saved['reason'], saved['goal']), ('interrupted', 'step_limit', 'Investigate A.'))
        checkpoint.complete('request-2', resuming=True)
        self.assertEqual(checkpoint.read()['status'], 'completed')

    def test_production_alias_is_classified_by_canonical_name(self):
        checkpoint = InvestigationCheckpoint(self.store, 'test')
        for alias, canonical, path in (('read_the_notes', 'read_notes', 'notes.txt'),
                                       ('scribble', 'scribble', 'answer.txt')):
            checkpoint.record('Answer from the notes.', 'request-1', alias, {'path': path},
                              '成功', path, 'confirmed', canonical_name=canonical)
        checkpoint.interrupt('step_limit', 'request-1')

        saved = checkpoint.read()
        self.assertEqual([row['read_only'] for row in saved['evidence']], [True, False])
        self.assertIn('already completed', checkpoint.resume_guard('scribble', {'path': 'answer.txt'}))
        notes = {'path': 'notes.txt'}
        self.assertIsNone(checkpoint.resume_guard('read_the_notes', notes))
        saved['evidence'][0]['time'] = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
        checkpoint._save(saved)
        self.assertIsNone(checkpoint.resume_guard('read_the_notes', notes))

    def record_wake_receipt(self, tool, args, state, *, minute, reason='', outcome='部分完成'):
        wake = f'2026-12-09T19:{minute:02d}:00+08:00'
        self.store.append('test/autonomy.jsonl', {
            'started_at': wake, 'finished_at': wake, 'result': outcome, 'result_reason': reason,
            'tools': [{'tool': tool, 'state': state}],
        })
        row = {'request_id': f'old-{minute}', 'call_id': f'old-{minute}-c1', 'tool': tool,
               'canonical_name': tool, 'arguments_hash': tool_arguments_hash(args), 'side_effect': True,
               'autonomy_run_id': wake, 'state': state}
        self.store.append('test/tools.jsonl', row)
        return row

    def wake_guard(self, current=()):
        return InvestigationCheckpoint(self.store, 'test').tool_replay_guard(
            autonomy=True, checkpoint_resuming=False, history_events=[], current_rows=current,
            regeneration_parent_message_id=None, retry_of_request_id=None)

    def test_partial_wake_blocks_replayed_write_but_allows_read_only(self):
        walk, read = 'mcp__nowhere__walk', 'mcp__nowhere__where_am_i'
        for minute, reason in ((30, '未成功或结果不可用的工具操作：shell（出错）'),
                               (40, '后台任务中断；存在未确认的工具结果时，必须先核实效果再继续。')):
            with self.subTest(reason=reason):
                self.record_wake_receipt(walk, {}, '成功', minute=minute, reason=reason)
                guard = self.wake_guard()
                self.assertIn('do not replay', guard(walk, {}, walk, True))
                self.assertIsNone(guard(read, {}, read, False))

    def test_sticker_edits_with_unknown_results_are_not_replayed(self):
        args = {'pack': 'own', 'delete': 'dot'}
        self.record_wake_receipt('stickers', args, '结果未确认', minute=30, outcome='未完成')
        guard = self.wake_guard()
        self.assertIn('do not replay', guard('stickers', args, 'stickers', True))
        self.assertIsNone(guard('stickers', {'pack': 'own'}, 'stickers', False))

    def test_can_poll_next_wake_after_a_confirmed_poll_not_an_unknown_one(self):
        for tool, args in (('mcp__galatea_garden__list_notifications', {}), ('mcp__qq__browse', {'view': 'unread'})):
            with self.subTest(tool=tool):
                row = self.record_wake_receipt(tool, args, '成功', minute=30)
                self.assertIsNone(self.wake_guard()(tool, args, tool, True))
                current = [dict(row, request_id='current', call_id='current-c1')]
                self.assertIn('do not replay', self.wake_guard(current)(tool, args, tool, True))
                self.record_wake_receipt(tool, args, '结果未确认', minute=40)
                self.assertIn('do not replay', self.wake_guard()(tool, args, tool, True))

    def test_existing_workspace_move_uses_destination_for_legacy_receipt_guard(self):
        from veil.autonomy.long_tasks import LongTaskStore

        tasks = LongTaskStore(self.store, 'test')
        tasks.invoke('quest_update', {'action': 'create', 'title': 'Test', 'goal': 'Move once'})
        task = tasks.read()
        task['pending_action'] = {'tool': 'shove_it', 'target': 'lab/old.txt',
                                  'started_at': task['created_at']}
        tasks.path.write_text(json.dumps(task), encoding='utf8')
        checkpoint = InvestigationCheckpoint(self.store, 'test', tasks)
        guard = checkpoint.tool_replay_guard(autonomy=True, checkpoint_resuming=False, history_events=[],
            regeneration_parent_message_id=None, retry_of_request_id=None)
        for destination, should_block in [('lab/old.txt', True), ('lab/new.txt', False)]:
            args = {'source': 'lab/from.txt', 'destination': destination}
            target = tasks.checkpoint_target('shove_it', args, 'shove_it')
            self.assertEqual(bool(guard('shove_it', args, 'shove_it', True, target)), should_block)

    def test_retry_can_reobserve_window_but_cannot_repeat_write(self):
        for name in ('peek_screen', 'snooping_around', 'eye_window', 'scribble'):
            args = {'window_id': 'w-1'} if name == 'eye_window' else {}
            self.store.append('test/tools.jsonl', {
                'request_id': 'original', 'call_id': name, 'tool': name,
                'canonical_name': name, 'arguments_hash': tool_arguments_hash(json.dumps(args)),
                'state': '成功', 'detail': 'previous result',
            })
        guard = InvestigationCheckpoint(self.store, 'test').tool_replay_guard(
            autonomy=False, checkpoint_resuming=False, history_events=[],
            regeneration_parent_message_id=None, retry_of_request_id='original')
        for name in ('peek_screen', 'snooping_around', 'eye_window'):
            args = {'window_id': 'w-1'} if name == 'eye_window' else {}
            self.assertIsNone(guard(name, args, name, None))
        self.assertIn('earlier attempt', guard('scribble', {}, 'scribble', None))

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
