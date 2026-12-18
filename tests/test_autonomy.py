import json
import queue
import tempfile
import tomllib
import unittest
from datetime import datetime, timedelta
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.autonomy.autonomy import AutonomyController
from veil.core.veil_agent import ActivityState, Budget, BudgetExceeded, Chat, RequestFailed, Store, UserError, load_character
from veil.server.web_agent import Hub


class AutonomyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('Fictional test persona', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text('''name = "Test"
user_name = "Lan"
provider = "fake"
persona = "persona/test.md"
max_output_tokens = 50
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6500
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[autonomy]
interval_minutes = 1
daily_max_runs = 2
daily_budget_cny = "2"
''', encoding='utf-8')
        self.cfg = load_character(self.root, 'test')
        self.store = Store(self.root / 'data')
        self.model = Mock(return_value=(
            '决定：暂不行动\n原因：没有适合继续的工作。\n当前关注：实验室整理\n下一步：等待新信息。',
            100, 30, 20))
        self.budget = Budget(self.store)
        self.chat = Chat(self.cfg, self.store, self.budget, self.model)
        self.activity = ActivityState(self.store.root / 'test' / 'resident-state.json')
        self.hub = Hub('Test', self.activity)
        self.controller = AutonomyController(self.chat, self.hub)

    def autonomous_message_chat(self, calls):
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 8, 'max_output_tokens': 50})
        first = SimpleNamespace(tool_calls=calls, content='独立活动总结：继续整理实验室。',
                                model_dump=lambda **_: {'role': 'assistant', 'tool_calls': []})
        final = SimpleNamespace(tool_calls=[], content=(
            '决定：发消息告诉 lan\n原因：想分享实验室进展。\n当前关注：实验室整理\n下一步：等 lan 回复。'))
        model = Mock(side_effect=[(first, 100, 30, 0), (final, 100, 20, 0)])
        return Chat(cfg, self.store, self.budget, model, output=self.hub.output), model

    def test_local_provider_refusal_ends_only_the_wake(self):
        from veil.core.agent_types import RequestNotSent

        self.activity.set(True)
        self.model.side_effect = RequestNotSent('Fixture provider is not configured.')
        self.controller.run()

        row = self.controller.rows[-1]
        self.assertEqual(row['result'], '\u5931\u8d25')
        self.assertIn('provider is not configured', row['result_reason'])
        self.assertTrue(self.activity.enabled())
        self.assertFalse(self.controller.active)
        self.assertEqual(self.budget.totals()[2], Decimal(0))
        self.assertEqual(self.budget.wake_cost('test', row['started_at']), Decimal(0))

        self.model.side_effect = None
        self.model.return_value = ('Expected foreground answer.', 100, 30, 20)
        reply = self.chat.send('Still here?')
        self.assertEqual(reply, 'Expected foreground answer.')

    def test_wake_restores_approval_only_for_confirmed_not_sent(self):
        from veil.core.agent_types import RequestNotSent

        self.activity.set(True)
        approvals = self.chat.pending_approvals
        grant = approvals.add('Fictional autonomy allowance', kind='budget', amount_cny='0.10',
                              target={'activity': 'autonomy'})
        approvals.decide(grant['id'], 'approved')
        self.model.side_effect = RequestNotSent('Known local refusal before any network request.')
        self.controller.run()

        first = self.controller.rows[-1]['started_at']
        self.assertEqual(self.budget.wake_cost('test', first), Decimal(0))
        self.assertFalse(self.budget.wake_dispatched('test', first))
        self.assertEqual(approvals.next_budget_grant('autonomy')['id'], grant['id'])
        self.assertTrue(self.activity.enabled())

        self.model.side_effect = RuntimeError('Fictional failure after possible transport dispatch.')
        self.controller.run()
        second = self.controller.rows[-1]['started_at']
        self.assertTrue(self.budget.wake_dispatched('test', second))
        self.assertGreater(self.budget.wake_cost('test', second), Decimal(0))
        self.assertIsNone(approvals.next_budget_grant('autonomy'))

    def test_empty_provider_text_ends_only_the_wake(self):
        cfg = replace(self.cfg, tools={'enabled': False})
        self.chat = Chat(cfg, self.store, self.budget, self.model)
        self.controller = AutonomyController(self.chat, self.hub)
        self.activity.set(True)
        self.model.return_value = ('', 100, 30, 20)
        self.controller.run()

        self.assertEqual(self.controller.rows[-1]['result'], '\u5931\u8d25')
        self.assertTrue(self.activity.enabled())
        self.assertFalse(self.controller.active)
        self.model.return_value = ('Expected foreground answer.', 100, 30, 20)
        self.assertEqual(self.chat.send('Still here?'), 'Expected foreground answer.')

    def test_text_only_wake_does_not_dispatch_after_an_explicit_interruption(self):
        cfg = replace(self.cfg, tools={'enabled': False})
        self.chat = Chat(cfg, self.store, self.budget, self.model)
        self.controller = AutonomyController(self.chat, self.hub)
        self.activity.set(True)
        self.hub.autonomy_interrupted.set()

        with patch.object(self.controller, "_recall_query", side_effect=AssertionError("wake already stopped")):
            self.controller.run()

        self.model.assert_not_called()
        self.assertTrue(self.activity.enabled())
        self.assertEqual(self.controller.rows[-1]['result'], '\u88ab\u6253\u65ad')
        self.assertEqual(self.budget.totals()[2], Decimal(0))

    def test_text_only_wake_discards_draft_when_interrupted_during_request(self):
        cfg = replace(self.cfg, tools={'enabled': False})
        self.chat = Chat(cfg, self.store, self.budget, self.model)
        self.controller = AutonomyController(self.chat, self.hub)
        self.activity.set(True)

        def interrupted(*_args, **_kwargs):
            self.hub.autonomy_interrupted.set()
            return ('Fixture private draft', 100, 30, 20)

        self.model.side_effect = interrupted
        self.controller.run()

        self.model.assert_called_once()
        self.assertEqual(self.controller.rows[-1]['result'], '\u88ab\u6253\u65ad')
        self.assertNotIn('Fixture private draft', str(self.controller.rows[-1]))

    def test_weekly_todos_reach_peter_on_the_right_day_and_reset_next_week(self):
        clock = ['2026-11-13T12:00:00+08:00']
        self.budget.clock = lambda: clock[0]
        self.activity.set(True)
        with patch('veil.life.life_records.now', side_effect=lambda: clock[0]), \
                patch('veil.autonomy.autonomy.datetime', wraps=datetime) as wake_clock:
            wake_clock.now.side_effect = lambda *args: datetime.fromisoformat(clock[0])
            records = self.chat.life_records
            records.ensure_checks_started()
            pack = records.write({'kind': 'note', 'date': '2026-11-13', 'repeat': 'weekly',
                                  'title': 'Pack orders'}, 'user')
            records.write({'kind': 'note', 'date': '2026-11-14', 'repeat': 'weekly',
                           'title': 'Ship orders'}, 'user')

            self.controller.run()
            request = json.dumps(self.model.call_args.args[0], ensure_ascii=False)
            self.assertIn('Pack orders [today]', request)
            self.assertNotIn('Ship orders', request)

            records.write({'id': pack['id'], 'state': 'completed'}, 'user')
            self.controller.run()
            request = json.dumps(self.model.call_args.args[0], ensure_ascii=False)
            self.assertIn('checked today by Lan: Pack orders', request)
            self.assertNotIn('Pack orders [today]', request)

            clock[0] = '2026-11-14T12:00:00+08:00'
            self.controller.run()
            request = json.dumps(self.model.call_args.args[0], ensure_ascii=False)
            self.assertIn('Ship orders [today]', request)
            self.assertNotIn('Pack orders', request)
            with self.assertRaisesRegex(ValueError, 'not scheduled for today'):
                records.write({'id': pack['id'], 'state': 'completed'}, 'user')

            clock[0] = '2026-11-20T12:00:00+08:00'
            self.controller.run()
            self.assertIn('Pack orders [today]', json.dumps(self.model.call_args.args[0], ensure_ascii=False))
            self.assertEqual(records.daily_checks()['days']['2026-11-13'][pack['id']]['state'], 'completed')

    def test_empty_wake_can_originate_an_idea_then_continue_and_deliver_it(self):
        from test_free_reply import _text_message, _tool_message

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 5, 'max_output_tokens': 50})
        self.chat = Chat(cfg, self.store, self.budget, self.model)
        self.controller = AutonomyController(self.chat, self.hub)
        idea = 'Build a riddle around a bent paper star'
        completed = 'Here is a riddle: what has five points, but none when it opens?'
        self.activity.set(True)
        self.assertEqual(self.chat.thoughts._read(), [])
        first_wake = []
        outputs = iter([
            (_text_message(f'<heart>I am curious.\n+ {idea}</heart>'), 100, 20, 0),
        ])

        def invent_idea(messages, *args, **kwargs):
            first_wake.append(json.dumps(messages, ensure_ascii=False))
            return next(outputs)

        self.model.side_effect = invent_idea
        self.controller.run()
        self.assertEqual(len(first_wake), 1)
        self.assertEqual(self.controller.rows[-1]['result'], '搁置')
        self.assertFalse(any(row.get('role') == 'assistant' for row in self.store.read(self.chat.path)))
        self.assertNotIn(idea, first_wake[0])
        self.assertNotIn('"ideas"', first_wake[0])
        self.assertEqual(self.chat.thoughts._read()[0]['text'], idea)

        def continue_idea(messages, *args, **kwargs):
            if '"ideas"' in str(messages) and not any(
                    item.get('role') == 'tool' for item in messages):
                self.assertIn(idea, str(messages))
                return _tool_message(('own-riddle', 'send_message', {'text': completed, 'done': True})), 100, 20, 0
            return _text_message('Done.'), 100, 20, 0
        self.model.side_effect = continue_idea
        self.controller.run()
        self.assertTrue(self.chat.thoughts._read()[0]['shown_at'])
        rows = self.store.read('test/chat.jsonl')
        self.assertTrue(any(row.get('content') == completed and row.get('autonomy_run_id') for row in rows))
        self.assertTrue(any(item.get('state') == '成功' and item.get('tool') == 'send_message'
                            for item in self.controller.rows[-1]['tools']))

    def test_blank_autonomous_provider_response_does_not_dispatch_again(self):
        from test_free_reply import _text_message

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 5, 'max_output_tokens': 50})
        self.chat = Chat(cfg, self.store, self.budget, self.model)
        self.controller = AutonomyController(self.chat, self.hub)
        self.activity.set(True)
        self.model.return_value = (_text_message(''), 100, 10, 0)

        self.controller.run()

        self.model.assert_called_once()
        self.assertEqual(self.controller.rows[-1]['result'], '失败')
        self.assertIn('接口没有返回文字回复', self.controller.rows[-1]['result_reason'])
        self.assertTrue(self.model.call_args.kwargs.get('tools'))
        self.assertFalse(any(row.get('role') == 'assistant' for row in self.store.read(self.chat.path)))

    def test_thought_storage_failure_is_not_reported_as_successful_quiet(self):
        self.activity.set(True)
        self.model.return_value = ('<heart>+ Sketch a ring of keys</heart>', 100, 20, 0)
        with patch.object(self.chat.thoughts, 'remember', side_effect=OSError('disk is full')):
            self.controller.run()
        self.model.assert_called_once()
        self.assertEqual(self.controller.rows[-1]['result'], '失败')
        self.assertIn('could not be saved', self.controller.rows[-1]['result_reason'])
        self.assertEqual(self.chat.thoughts._read(), [])

    def test_failed_wake_does_not_consume_an_offered_thought(self):
        self.activity.set(True)
        idea = 'Figure out whether a paper star can hold another fold'
        self.chat.thoughts.remember(idea)
        self.model.side_effect = RequestFailed('synthetic request failed')
        self.controller.run()
        self.assertIn(idea, str(self.model.call_args))
        self.assertFalse(self.chat.thoughts._read()[0].get('shown_at'))
        self.assertIsNone(self.chat.thought_offer)

    def test_peter_config_has_the_selected_autonomy_limits(self):
        path = Path(__file__).resolve().parents[1] / 'characters' / 'peter' / 'character.toml'
        with path.open('rb') as handle:
            peter = tomllib.load(handle)
        self.assertEqual(peter['autonomy']['interval_minutes'], 90)
        self.assertEqual(peter['autonomy']['daily_max_runs'], 12)
        self.assertEqual(Decimal(peter['autonomy']['daily_budget_cny']), Decimal('3'))
        self.assertEqual(peter['autonomy']['quiet_hours'], '01:00-06:00')
        self.assertNotIn('max_input_tokens', peter['autonomy'])
        self.assertEqual(peter['providers']['deepseek']['max_input_tokens'], 983040)
        self.assertEqual(peter['autonomy']['min_alarm_gap_minutes'], 15)
        self.assertTrue(peter['autonomy']['threads'])
        self.assertEqual(peter['tools']['max_steps'], 0)

    def test_wake_knows_how_long_user_was_away_despite_own_messages(self):
        path = self.store.root / 'test' / 'chat.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().astimezone()
        rows = [{'role': 'user', 'content': 'going to sleep', 'time': (stamp - timedelta(hours=6)).isoformat()},
                {'role': 'assistant', 'content': 'hi', 'time': (stamp - timedelta(minutes=5)).isoformat(),
                 'autonomy_run_id': 'wake1'}]
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        text = self.controller._context()
        self.assertIn('about 6 hours', text)
        # Phase 2B: her last visible messages are already in the included chat history.
        self.assertNotIn('going to sleep', text)
        self.assertNotIn('sleep after that message is unknown', text)
        self.assertIn('on your own 1 time(s)', text)

    def test_background_delivery_restores_the_hub_after_an_exception(self):
        self.hub.autonomy_interrupted.set()
        original = self.chat.output
        with self.assertRaisesRegex(RuntimeError,'fictional send error'):
            with self.chat.background_turn('fixture-wake', hub=self.hub, should_yield=self.controller.should_yield):
                self.assertTrue(self.hub.autonomy_busy)
                self.assertTrue(self.hub.autonomy_interrupted.is_set())
                raise RuntimeError('fictional send error')
        self.assertFalse(self.hub.autonomy_busy)
        self.assertFalse(self.hub.autonomy_interrupted.is_set())
        self.assertIsNone(self.chat.autonomy_run_id)
        self.assertIs(self.chat.output,original)

    def test_natural_wait_stays_seeded_and_bounded_without_rerolling(self):
        from datetime import datetime, timedelta
        reference = datetime.fromisoformat('2026-12-17T08:00:00+08:00')
        waits = [self.controller._natural_wait(reference+timedelta(hours=i), 60) for i in range(12)]
        self.assertEqual(waits[0],self.controller._natural_wait(reference,60))
        self.assertTrue(all(20 <= wait <= 180 for wait in waits))
        self.assertGreater(len(set(waits)),1)

    def test_wake_context_trims_the_optional_section_not_matching_lab_text(self):
        duplicate = 'same recorded sentence in both sections\n'
        with patch.object(self.controller, '_reads_text', return_value=duplicate), patch.object(
            self.controller, '_lab_context', return_value='Lab evidence:\n'+duplicate,
        ):
            whole = self.controller._context()
            self.assertEqual(whole.count(duplicate),2)
            with patch('veil.autonomy.autonomy.MAX_CONTEXT_BYTES',len(whole.encode('utf-8'))-10):
                fitted = self.controller._context()
        self.assertEqual(fitted.count(duplicate),1)
        self.assertIn('Lab evidence:\n'+duplicate,fitted)

    def test_wake_rules_come_from_the_instruction_registry(self):
        from veil import prompts
        text = self.controller._context()
        rules = prompts.text('autonomy.wake.rules')
        self.assertTrue(text.endswith(rules),
                        'wake prompt must end with the registered rules without a mandatory 4-line protocol')
        self.assertIn('Never report waking', rules)
        self.assertNotIn('Decision: ...', text)
        self.assertNotIn('Next step:', rules)

    @staticmethod
    def message_call(call_id, text):
        return SimpleNamespace(id=call_id, function=SimpleNamespace(
            name='send_message', arguments=json.dumps({'text': text}, ensure_ascii=False)))

    def test_autonomous_message_is_saved_emitted_and_summary_stays_in_autonomy_log(self):
        self.activity.set(True)
        text = '刚刚整理了实验室，想告诉你。'
        chat, model = self.autonomous_message_chat([self.message_call('call-1', text)])
        controller = AutonomyController(chat, self.hub)

        controller.run()

        rows = self.store.read('test/chat.jsonl')
        self.assertEqual([(row['role'], row['content']) for row in rows], [('assistant', text)])
        self.assertEqual(rows[0]['origin'], 'reply')
        self.assertTrue(rows[0]['autonomy_run_id'])
        self.assertEqual(len({row['autonomy_tool_call_id'] for row in rows}), 1)
        self.assertEqual([(event['kind'], event['text']) for event in self.hub.snapshot(0)['events']],
                         [('assistant', text)])
        self.assertIn(text + '\n[p.s. you sent this on your own during an autonomous wake', chat.history[0]['content'])
        self.assertEqual(len(self.store.read('test/autonomy.jsonl')), 1)
        self.assertEqual(model.call_count, 2)
        self.assertTrue(controller.rows[-1]['note'])
        self.assertEqual(self.store.read('test/tools.jsonl')[-1]['state'], '成功')

    def test_autonomous_message_without_final_note_does_not_report_tool_limit(self):
        self.activity.set(True)
        text = 'One message, no closing note.'
        chat, model = self.autonomous_message_chat([self.message_call('call-1', text)])
        first = next(model.side_effect)
        model.side_effect = [first, (SimpleNamespace(tool_calls=[], content=None), 100, 20, 0)]
        controller = AutonomyController(chat, self.hub)

        controller.run()

        self.assertEqual([row['content'] for row in self.store.read('test/chat.jsonl')], [text])
        row = self.store.read('test/autonomy.jsonl')[-1]
        self.assertEqual(row['result'], '完成')
        self.assertEqual(row['note'], '')
        self.assertEqual(row['decision'], '本次没有留下想法。')
        self.assertFalse(row.get('program_stop_reason'))

    def test_autonomous_wake_allows_more_than_three_messages(self):
        self.activity.set(True)
        calls = [self.message_call(f'call-{i}', f'消息 {i}') for i in range(1, 5)]
        chat, model = self.autonomous_message_chat(calls)
        controller = AutonomyController(chat, self.hub)

        controller.run()

        rows = self.store.read('test/chat.jsonl')
        self.assertEqual([row['content'] for row in rows], ['消息 1', '消息 2', '消息 3', '消息 4'])
        self.assertEqual(len(self.hub.snapshot(0)['events']), 4)
        tool_rows = [row for row in self.store.read('test/tools.jsonl') if row.get('state') != '进行中']
        self.assertEqual([row['state'] for row in tool_rows], ['成功', '成功', '成功', '成功'])
        self.assertEqual(model.call_count, 2)

    def test_autonomy_can_do_tool_work_and_send_a_message_in_the_same_wake(self):
        self.activity.set(True)
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 6, 'max_output_tokens': 50})
        message_call = self.message_call('message-1', '检查完了。\n\n文件也已整理好。')
        read_call = SimpleNamespace(id='read-1', function=SimpleNamespace(
            name='read_text_file', arguments=json.dumps({'path': 'lab/draft.md'})))
        first = SimpleNamespace(tool_calls=[message_call, read_call], content=None,
                                model_dump=lambda **_: {'role': 'assistant', 'tool_calls': []})
        final = SimpleNamespace(tool_calls=[], content='决定：完成检查\n原因：草稿内容正常。')
        model = Mock(side_effect=[(first, 100, 30, 0), (final, 100, 20, 0)])
        tools = SimpleNamespace(
            tools=[SimpleNamespace(name='read_text_file', description='Read a file.', inputSchema={})],
            capability_event=None, description='Authorized tools are available. ',
            preview_summary=Mock(return_value='lab/draft.md'),
            invoke=Mock(return_value=('fictional draft', '成功', 'lab/draft.md')))
        chat = Chat(cfg, self.store, self.budget, model, tools=tools, output=self.hub.output)
        controller = AutonomyController(chat, self.hub)

        controller.run()

        self.assertEqual([row['content'] for row in self.store.read('test/chat.jsonl')],
                         ['检查完了。', '文件也已整理好。'])
        tools.invoke.assert_called_once()
        name, args, approval = tools.invoke.call_args.args
        self.assertEqual((name, args), ('read_text_file', {'path': 'lab/draft.md'}))
        self.assertEqual(approval('test'), 'not asked')
        self.assertEqual(model.call_count, 2)
        self.assertEqual([row['tool'] for row in self.store.read('test/tools.jsonl') if row.get('state') != '进行中'],
                         ['send_message', 'read_text_file'])
        self.assertEqual(len(self.hub.snapshot(0)['events']), 2)
        rows = self.store.read('test/chat.jsonl')
        self.assertEqual([row['autonomy_tool_call_id'].rsplit(':', 1)[-1] for row in rows], ['0', '1'])

    def test_message_after_tool_work_keeps_a_program_origin_note(self):
        self.activity.set(True)
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 6, 'max_output_tokens': 50},
                      provider={**self.cfg.provider, 'max_input_tokens': 60000})
        write_call = SimpleNamespace(id='write-1', function=SimpleNamespace(
            name='write_file', arguments=json.dumps({'path': 'lab/draft.md', 'content': 'x'})))
        first = SimpleNamespace(tool_calls=[write_call], content=None,
                                model_dump=lambda **_: {'role': 'assistant', 'tool_calls': []})
        second = SimpleNamespace(tool_calls=[self.message_call('message-1', '写了点东西，你看看。')], content=None,
                                 model_dump=lambda **_: {'role': 'assistant', 'tool_calls': []})
        final = SimpleNamespace(tool_calls=[], content='决定：写东西\n原因：想写。')
        model = Mock(side_effect=[(first, 100, 30, 0), (second, 100, 30, 0), (final, 100, 20, 0)])
        tools = SimpleNamespace(
            tools=[SimpleNamespace(name='write_file', description='Write.', inputSchema={})],
            capability_event=None, description='Authorized tools are available. ',
            preview_summary=Mock(return_value='lab/draft.md'),
            invoke=Mock(return_value=('ok', '成功', 'lab/draft.md')))
        chat = Chat(cfg, self.store, self.budget, model, tools=tools, output=self.hub.output)

        AutonomyController(chat, self.hub).run()

        row = self.store.read('test/chat.jsonl')[0]
        self.assertEqual(row['content'], '写了点东西，你看看。')
        self.assertEqual(row['autonomy_origin'], 'your lab')
        history = [m['content'] for m in chat.recent()[0]]
        self.assertIn('on your own during an autonomous wake, after: your lab]', history[0])

    def test_configured_autonomy_limit_allows_twenty_real_tool_steps(self):
        self.activity.set(True)
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 20, 'max_output_tokens': 50})
        responses = []
        for turn in range(10):
            calls = [SimpleNamespace(id=f'read-{turn}-{index}', function=SimpleNamespace(
                name='read_text_file', arguments=json.dumps({'path': 'lab/note.md'})))
                for index in range(2)]
            message = SimpleNamespace(tool_calls=calls, content=None,
                                      model_dump=lambda **_: {'role': 'assistant', 'tool_calls': []})
            responses.append((message, 10, 5, 0))
        final = SimpleNamespace(tool_calls=[], content=(
            'Decision: stop at the configured limit\nReason: twenty steps ran\n'
            'Focus: fixture\nNext step: continue next wake'))
        responses.append((final, 10, 5, 0))
        model = Mock(side_effect=responses)
        tools = SimpleNamespace(
            tools=[SimpleNamespace(name='read_text_file', description='Read.', inputSchema={})],
            capability_event=None, capability_event_model=None,
            description='Authorized tools are available. ',
            preview_summary=Mock(return_value='lab/note.md'),
            invoke=Mock(return_value=('ok', '成功', 'lab/note.md')))
        chat = Chat(cfg, self.store, self.budget, model, tools=tools, output=lambda *_: None)
        controller = AutonomyController(chat, self.hub)

        controller.run()

        self.assertEqual(tools.invoke.call_count, 20)
        self.assertEqual(model.call_count, 11)
        self.assertIsNone(model.call_args_list[-1].kwargs['tools'])
        self.assertEqual(controller.rows[-1]['result'], '搁置')
        self.assertIn('20', controller.rows[-1]['result_reason'])
        self.assertNotIn('12', controller.rows[-1]['result_reason'])

    def wake_with_endless_reads(self, autonomy_cfg, completion, limits=None):
        self.activity.set(True)
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 20, 'max_output_tokens': 50},
                      autonomy={**self.cfg.autonomy, **autonomy_cfg})
        counter = iter(range(10 ** 6))

        def reply(*args, **kwargs):
            if kwargs.get('tools') is None:
                return (SimpleNamespace(tool_calls=[], content=(
                    'Decision: stop\nReason: limit\nFocus: fixture\nNext step: next wake')), 10, 5, 0)
            call = SimpleNamespace(id=f'read-{next(counter)}', function=SimpleNamespace(
                name='read_text_file', arguments=json.dumps({'path': 'lab/note.md'})))
            return (SimpleNamespace(tool_calls=[call], content=None,
                                    model_dump=lambda **_: {'role': 'assistant', 'tool_calls': []}),
                    10, completion, 0)
        model = Mock(side_effect=reply)
        tools = SimpleNamespace(
            tools=[SimpleNamespace(name='read_text_file', description='Read.', inputSchema={})],
            capability_event=None, capability_event_model=None,
            description='Authorized tools are available. ',
            preview_summary=Mock(return_value='lab/note.md'),
            invoke=Mock(return_value=('ok', '成功', 'lab/note.md')))
        chat = Chat(cfg, self.store, self.budget, model, tools=tools, output=lambda *_: None)
        controller = AutonomyController(chat, self.hub)
        if limits:
            self.save_activity_limits(chat, limits)
        controller.run()
        return controller, tools, model

    def save_activity_limits(self, chat, limits):
        from veil.server.web_agent import make_handler
        self.hub.chat = chat
        handler = make_handler(self.hub, 'test-token')
        request = handler.__new__(handler)
        request.headers = {'Host': '127.0.0.1:65000', 'X-Token': 'test-token'}
        request.server = SimpleNamespace(server_address=('127.0.0.1', 65000))
        request._send = Mock()
        request._post_category_budget({'limits': limits})
        self.assertEqual(request._send.call_args.args[0], 200)

    def test_settings_entry_changes_each_limit_independently_and_survives_restart(self):
        baseline = dict(self.cfg.autonomy)
        for change in ({'autonomy': '4'}, {'daily_max_runs': 12}):
            self.save_activity_limits(self.chat, change)
        expected = {**baseline, 'daily_budget_cny': Decimal('4'), 'daily_max_runs': 12}
        self.assertEqual(self.activity.autonomy_settings(self.cfg), expected)
        self.assertEqual(self.cfg.autonomy, baseline)
        self.assertEqual(self.budget.autonomy_daily, Decimal('4'))
        self.assertEqual(self.controller.daily_max_runs, 12)
        self.assertEqual(self.controller.daily_budget, Decimal('4'))
        restarted = ActivityState(self.activity.path)
        self.assertEqual(restarted.autonomy_settings(self.cfg), expected)
        restarted.set(True)
        self.assertEqual(restarted.autonomy_settings(self.cfg), expected)
        fresh_budget = Budget(self.store)
        fresh_chat = Chat(self.cfg, self.store, fresh_budget, self.model)
        fresh_controller = AutonomyController(fresh_chat, Hub('Test', restarted))
        self.assertEqual(fresh_controller.daily_max_runs, 12)
        self.assertEqual(fresh_budget.autonomy_daily, Decimal('4'))
        # Invalid combined input cannot partly save one valid amount.
        self.assertRaises(UserError, restarted.set_budget_limits,
                          {'autonomy': '9', 'daily_max_runs': '1.5'})
        self.assertEqual(restarted.autonomy_settings(self.cfg), expected)

    def test_remaining_daily_amount_and_editable_count_determine_tool_steps(self):
        self.cfg = replace(self.cfg, provider={**self.cfg.provider, 'max_input_tokens': 60000,
                                               'output_cny_per_million': Decimal('800')})
        steps = []
        for limits in ({'autonomy': '3', 'daily_max_runs': 12},
                       {'autonomy': '6'}, {'daily_max_runs': 6}):
            controller, tools, model = self.wake_with_endless_reads(
                {'run_budget_cny': Decimal('0.01'), 'max_tool_steps': 60}, 50, limits)
            steps.append(tools.invoke.call_count)
            self.assertIsNone(model.call_args_list[-1].kwargs['tools'])
            self.assertIn('动态分配', controller.rows[-1]['result_reason'])
        self.assertGreater(steps[1], steps[0])
        self.assertGreater(steps[2], steps[1])

    def test_unspent_money_pending_costs_and_restart_share_the_remaining_wakes(self):
        self.save_activity_limits(self.chat, {'autonomy': '5', 'daily_max_runs': 12})
        first = self.activity.wake_budget(self.cfg, self.budget)
        self.assertEqual(first['next_run_budget_cny'], Decimal(5) / 12)
        self.activity.set(True)
        self.controller.run()  # The model chooses to rest, leaving most of its allocation unspent.
        spent, pending = self.budget.category_totals(self.cfg.id)
        second = self.activity.wake_budget(self.cfg, self.budget)
        self.assertEqual(second['remaining_runs'], 11)
        self.assertEqual(second['next_run_budget_cny'], (Decimal(5) - spent - pending) / 11)
        self.assertGreater(second['next_run_budget_cny'], first['next_run_budget_cny'])
        with self.budget.autonomous(self.cfg.id):
            reservation, amount = self.budget.reserve_amount(self.cfg.id, 'fixture', '0.5', 'fixture')
        held = self.activity.wake_budget(self.cfg, self.budget)
        self.assertEqual(held['next_run_budget_cny'], (Decimal(5) - spent - amount) / 11)
        self.budget.release_not_sent(reservation)
        restarted = ActivityState(self.activity.path)
        self.assertEqual(restarted.wake_budget(self.cfg, Budget(self.store)), second)
        self.save_activity_limits(self.chat, {'daily_max_runs': 1})
        self.assertEqual(restarted.wake_budget(self.cfg, self.budget)['next_run_budget_cny'], 0)
        self.assertEqual(restarted.wake_budget(self.cfg, self.budget)['remaining_runs'], 0)

    def test_requests_started_by_wake_are_charged_to_its_single_pool(self):
        self.save_activity_limits(self.chat, {'autonomy': '5', 'daily_max_runs': 12})
        with self.budget.autonomous(self.cfg.id):
            reservation, amount = self.budget.reserve(
                self.cfg, category='delegate', accounting='delegated-agent', estimated_input_tokens=10)
            row = self.store.read('costs.jsonl')[-1]
            self.assertEqual(row['category'], 'autonomy')
            self.assertEqual(row['accounting'], 'delegated-agent')
            self.assertEqual(self.budget.category_totals(self.cfg.id)[1], amount)
            self.budget.release_not_sent(reservation)
        self.assertEqual(self.budget.category_totals(self.cfg.id), (Decimal(0), Decimal(0)))

    def test_saved_daily_count_is_shared_by_natural_and_alarm_wakes(self):
        self.activity.set(True)
        self.save_activity_limits(self.chat, {'daily_max_runs': 1})
        self.controller.run()
        self.assertEqual(self.controller._eligible_count(), 1)
        past = datetime.now().astimezone() - timedelta(minutes=1)
        with patch.object(self.controller, '_periodic_next_wake', return_value=past):
            self.assertFalse(self.controller.claim_due())
            self.save_activity_limits(self.chat, {'daily_max_runs': 2})
            self.assertTrue(self.controller.due())
        self.save_activity_limits(self.chat, {'daily_max_runs': 1})
        alarm = {'alarm_id': 'fixture-alarm', 'state': 'pending', 'reason': 'Fixture followup',
                 'at': (datetime.now().astimezone() - timedelta(minutes=1)).isoformat()}
        self.controller._save_alarms(self.controller._read_alarms() + [alarm])
        self.assertFalse(self.controller.claim_due(allow_periodic=False))
        self.assertEqual(self.controller._read_alarms()[-1]['missed_reason'], 'daily wake limit reached')
        self.save_activity_limits(self.chat, {'daily_max_runs': 2})
        alarm = {**alarm, 'alarm_id': 'fixture-second', 'state': 'pending'}
        self.controller._save_alarms(self.controller._read_alarms() + [alarm])
        self.assertTrue(self.controller.claim_due(allow_periodic=False))

    def test_event_story_requests_keep_their_module_limit_during_a_wake(self):
        from veil.brain.event_memory import EventMemory

        category = 'experience_memory'
        accounting = 'event-story'
        events = SimpleNamespace(cfg=self.cfg, model=self.model, budget=self.budget,
                                 cost_category=category, daily_cap=Decimal(0))
        messages = [{'role': 'user', 'content': 'Fixture event story'}]
        with self.budget.autonomous(self.cfg.id):
            before = len(self.store.read('costs.jsonl'))
            with self.assertRaises(BudgetExceeded):
                EventMemory._event_model(events, messages, accounting, 512)
            self.model.assert_not_called()
            self.assertEqual(len(self.store.read('costs.jsonl')), before)
            events.daily_cap = self.budget.estimate_reserve_amount(self.cfg, messages=messages)
            EventMemory._event_model(events, messages, accounting, 512)
            amount, pending = self.budget.category_totals(self.cfg.id, category=category)
            self.assertGreater(amount, 0)
            self.assertEqual(pending, 0)
            events.daily_cap = amount
            with self.assertRaises(BudgetExceeded):
                EventMemory._event_model(events, messages, accounting, 512)
            self.model.assert_called_once()
        restarted = Budget(self.store)
        self.assertEqual(restarted.totals(), (amount, amount, Decimal(0)))
        self.assertEqual(restarted.category_totals(self.cfg.id), (amount, Decimal(0)))
        self.assertEqual(restarted.category_totals(self.cfg.id, category=category), (amount, Decimal(0)))

    def test_invalid_saved_wake_count_uses_character_default(self):
        self.activity.set(True)
        settings = self.activity.snapshot()
        self.activity.path.write_text(json.dumps({**settings, 'daily_max_runs': '1.5'}), encoding='utf-8')
        self.assertEqual(self.controller.daily_max_runs, self.cfg.autonomy['daily_max_runs'])

    def test_unreadable_activity_state_keeps_scheduled_wakes_at_zero(self):
        self.activity.set(True)
        self.activity.path.write_text('{', encoding='utf-8')
        self.assertEqual(self.controller.daily_max_runs, 0)
        self.assertEqual(self.activity.wake_budget(self.cfg, self.budget)['remaining_runs'], 0)

    def test_activity_log_identifies_global_day_and_month_limits(self):
        self.cfg = replace(self.cfg, provider={**self.cfg.provider, 'max_input_tokens': 60000,
                                               'output_cny_per_million': Decimal('800')})
        for kind, reason in (('daily', '全程序日额度'), ('monthly', '全程序月额度')):
            self.budget.daily, self.budget.monthly = Decimal('10'), Decimal('300')
            setattr(self.budget, kind, Decimal('0.12'))
            controller, tools, model = self.wake_with_endless_reads(
                {'run_budget_cny': Decimal('5'), 'max_tool_steps': 60}, 50,
                {'autonomy': '20'})
            self.assertIn(reason, controller.rows[-1]['result_reason'])

    def test_wake_stops_when_it_has_spent_the_run_budget_not_after_twenty_steps(self):
        # Ticket 217: ¥0.25 per wake; each fixture step costs about ¥0.04, so it runs past 20 steps and then stops.
        controller, tools, model = self.wake_with_endless_reads(
            {'run_budget_cny': Decimal('0.01'), 'max_tool_steps': 60}, completion=5000,
            limits={'autonomy': '3', 'daily_max_runs': 12})
        self.assertGreater(tools.invoke.call_count, 5)
        self.assertLess(tools.invoke.call_count, 10)
        self.assertIsNone(model.call_args_list[-1].kwargs['tools'])
        row = controller.rows[-1]
        self.assertEqual(row['result'], '搁置')
        self.assertIn('0.250000', row['result_reason'])
        self.assertIn('停止开工具阈值', row['result_reason'])

    def test_cheap_wake_runs_past_twenty_steps_until_the_safety_ceiling(self):
        controller, tools, model = self.wake_with_endless_reads(
            {'run_budget_cny': Decimal('0.25'), 'max_tool_steps': 60}, completion=1)
        self.assertEqual(tools.invoke.call_count, 60)
        self.assertIn('60', controller.rows[-1]['result_reason'])

    def test_without_a_run_budget_the_configured_step_limit_still_applies(self):
        controller, tools, model = self.wake_with_endless_reads({}, completion=1)
        self.assertEqual(tools.invoke.call_count, 20)

    def test_peter_config_stops_wakes_by_cost(self):
        path = Path(__file__).resolve().parents[1] / 'characters' / 'peter' / 'character.toml'
        with path.open('rb') as handle:
            peter = tomllib.load(handle)
        self.assertNotIn('run_budget_cny', peter['autonomy'])
        self.assertEqual(peter['autonomy']['max_tool_steps'], 0)
        self.assertEqual(Decimal(peter['autonomy']['daily_budget_cny']), Decimal('3'))

    def test_untouched_long_task_counts_as_stale_but_stays_saved(self):
        _, state, _ = self.chat.long_tasks.invoke('long_task_update', {
            'action': 'create', 'title': 'Old hunt', 'goal': 'Finished long ago.'})
        self.assertEqual(state, '成功')
        task = self.chat.long_tasks.read()
        self.assertIn(task['task_id'], self.controller._context())
        later = datetime.now().astimezone() + timedelta(days=4)
        self.assertTrue(self.controller._task_is_stale(task, later))
        self.assertFalse(self.controller._task_is_stale(task, datetime.now().astimezone()))
        self.assertFalse(self.controller._task_is_stale({**task, 'pending_action': {'operation_id': 'x'}}, later))
        self.assertTrue(self.chat.long_tasks.read())

    def test_autonomous_message_gate_and_recovery_never_duplicate_a_saved_call(self):
        chat, model = self.autonomous_message_chat([])
        run_id = '2026-10-21T12:00:00+08:00'
        chat.autonomy_mode = True
        chat.autonomy_run_id = run_id
        chat.autonomy_message_lock = self.hub.cond
        chat.autonomy_message_output = self.hub.output
        chat.autonomy_should_yield = lambda: False
        text = '恢复时不要重复。\n\n这句也不要。'
        args = json.dumps({'text': text}, ensure_ascii=False)

        first = chat.send_message(args, 'request-1', 'call-1')
        duplicate = chat.send_message(args, 'request-1', 'call-1')

        self.assertEqual(first[1], '成功')
        self.assertEqual(duplicate[1], '已存在')
        self.assertEqual(len(self.store.read('test/chat.jsonl')), 2)
        self.assertEqual(len(self.hub.snapshot(0)['events']), 2)

        chat.autonomy_should_yield = lambda: True
        blocked = chat.send_message(json.dumps({'text': '不应再插入。'}), 'request-2', 'call-2')
        self.assertEqual(blocked[1], '被拒绝')
        self.assertEqual(len(self.store.read('test/chat.jsonl')), 2)

        chat.autonomy_should_yield = None
        controller = AutonomyController(chat, self.hub)
        controller.active_path.parent.mkdir(parents=True, exist_ok=True)
        controller.active_path.write_text(json.dumps({'started_at': run_id}), encoding='utf-8')
        recovered = AutonomyController(chat, self.hub)
        self.assertEqual(len(self.store.read('test/chat.jsonl')), 2)
        self.assertEqual(recovered.rows[-1]['result'], '失败')
        model.assert_not_called()

    def test_autonomous_wake_is_logged_without_changing_chat_history(self):
        self.activity.set(True)
        enabled_at = datetime.fromisoformat(self.activity.snapshot()['enabled_at']) - timedelta(minutes=4)
        self.activity.path.write_text(json.dumps({'enabled': True, 'enabled_at': enabled_at.isoformat()}),
                                      encoding='utf-8')
        self.controller.started_at = enabled_at
        self.assertTrue(self.controller.due())
        self.controller.run()
        rows = self.store.read('test/autonomy.jsonl')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['result'], '搁置')
        self.assertIn('暂不行动', rows[0]['note'])
        self.assertIn('暂不行动', rows[0]['decision'])
        self.assertEqual(self.store.read('test/chat.jsonl'), [])
        self.assertEqual(self.budget.category_totals('test')[0], Decimal('0.000420'))
        self.assertEqual(self.controller.command().split(' | ')[2], '搁置：按 Test 本次决定结束。')

    def test_recent_autonomy_record_projects_without_one_shot_consumption(self):
        self.activity.set(True)
        self.controller.run()
        activity_bytes = (self.store.root / 'test' / 'autonomy.jsonl').read_bytes()
        self.model.reset_mock()

        self.chat.send('你下午做了什么？')
        messages = self.model.call_args.args[0]
        context = '\n'.join(message['content'] for message in messages if message['role'] == 'system')
        self.assertIn('Recent experiences', context)
        self.assertIn('实验室整理', context)

        # P2-4: no one-shot consumption — follow-up turn and restarted chat still see the recent experience.
        self.model.reset_mock()
        self.chat.send('我们接着聊别的。')
        messages = self.model.call_args.args[0]
        context = '\n'.join(message['content'] for message in messages if message['role'] == 'system')
        self.assertIn('Recent experiences', context)
        self.assertIn('实验室整理', context)
        self.assertEqual((self.store.root / 'test' / 'autonomy.jsonl').read_bytes(), activity_bytes)

        restarted_model = Mock(return_value=('Fictional reply after restart', 100, 20, 0))
        restarted_chat = Chat(self.cfg, self.store, self.budget, restarted_model)
        restarted_chat.send('重启后继续聊天。')
        messages = restarted_model.call_args.args[0]
        context = '\n'.join(message['content'] for message in messages if message['role'] == 'system')
        self.assertIn('Recent experiences', context)
        self.assertIn('实验室整理', context)

        from veil.core.facts import activity_history
        looked_up = activity_history(self.store, self.cfg)
        self.assertIn('实验室整理', looked_up)

    def test_skipped_glance_is_not_a_completed_observation(self):
        from veil.core.facts import activity_view

        self.controller.run()
        row = self.store.read('test/autonomy.jsonl')[-1]
        row.update(result='完成', tools=[{'tool': 'peek_screen', 'path': '', 'state': '已降级'}])
        self.assertEqual(activity_view(row)['result'], '搁置')

    def test_failed_chat_request_keeps_recent_autonomy_experience_visible(self):
        self.activity.set(True)
        self.controller.run()
        self.model.side_effect = RequestFailed('synthetic provider failure')

        with self.assertRaises(RequestFailed):
            self.chat.send('第一次尝试。')

        failed_messages = self.model.call_args.args[0]
        failed_context = '\n'.join(message['content'] for message in failed_messages
                                   if message['role'] == 'system')
        self.assertIn('Recent experiences', failed_context)
        self.assertIn('实验室整理', failed_context)

        self.model.side_effect = None
        self.model.reset_mock()
        self.chat.send('重试。')
        messages = self.model.call_args.args[0]
        context = '\n'.join(message['content'] for message in messages if message['role'] == 'system')
        self.assertIn('Recent experiences', context)
        self.assertIn('实验室整理', context)

    def test_autonomy_context_labels_previous_tool_failure_as_historical(self):
        self.store.append('test/autonomy.jsonl', {
            'started_at': '2099-01-01T00:00:00+00:00',
            'finished_at': '2099-01-01T00:01:00+00:00',
            'decision': 'Inspect the fictional draft.', 'reason': 'A fictional check is due.',
            'tools': [{'tool': 'read_text_file', 'path': 'lab/draft.md', 'state': '出错'}, *[
                {'tool': 'write_file', 'path': f'lab/check-{i}.md', 'state': state}
                for i, state in enumerate(('结果不确定', '结果未知', '结果未确认'))
            ]],
            'lab_files_changed': [], 'result': '失败', 'result_reason': 'Synthetic read failure.',
            'current_focus': 'Fictional draft', 'next_step': 'Verify the current file state.',
            'cost_cny': '0',
        })
        controller = AutonomyController(self.chat, self.hub)

        context = controller._context()

        self.assertIn('System record | Last autonomous activity | Occurred at: 2099-01-01T00:00:00+00:00', context)
        self.assertIn('Historical execution data from that activity; current state is unknown.', context)
        self.assertIn('Synthetic read failure.', context)
        for i in range(3):
            self.assertIn(f'lab/check-{i}.md', context)

    def test_long_task_survives_controller_restart_and_is_in_autonomy_status(self):
        _, state, _ = self.chat.long_tasks.invoke('long_task_update', {
            'action': 'create', 'title': 'Three-part study', 'goal': 'Write three parts across wakes.'})
        self.assertEqual(state, '成功')
        task_id = self.chat.long_tasks.read()['task_id']
        _, state, _ = self.chat.long_tasks.invoke('long_task_update', {
            'action': 'update', 'task_id': task_id,
            'progress_update': 'Part one is saved in lab/part-one.md.',
            'next_step': 'Write part two.'})
        self.assertEqual(state, '成功')

        restarted = AutonomyController(self.chat, self.hub)
        context = restarted._context()
        self.assertIn(task_id, context)
        self.assertIn('Part one is saved in lab/part-one.md.', context)
        self.assertIn('Write part two.', context)
        shown = restarted.command()
        self.assertIn('长期任务：Three-part study（active）', shown)
        self.assertIn('下一步：Write part two.', shown)

        self.chat.long_tasks.invoke('long_task_update', {
            'action': 'update', 'task_id': task_id, 'status': 'completed',
            'progress_update': 'All three verified parts are present in lab/part-one.md through part-three.md.'})
        self.assertNotIn(task_id, restarted._context())

    def test_cost_display_counts_autonomy_for_every_character(self):
        peter = replace(self.cfg, id='peter', name='Peter')
        ghost = replace(self.cfg, id='ghost', name='Ghost')
        for cfg in (peter, ghost):
            with self.budget.autonomous(cfg.id):
                request_id, _ = self.budget.reserve(cfg)
                self.budget.settle(request_id, cfg, 100, 20, 0)

        peter_autonomy, _ = self.budget.category_totals('peter')
        ghost_autonomy, _ = self.budget.category_totals('ghost')
        total_autonomy, _ = self.budget.category_totals(None)
        self.assertGreater(total_autonomy, peter_autonomy)
        self.assertGreater(total_autonomy, ghost_autonomy)
        self.assertIn(f'自主 ¥{peter_autonomy:.6f}', self.budget.cost_lines(character='peter')[0])
        self.assertIn(f'自主 ¥{ghost_autonomy:.6f}', self.budget.cost_lines(character='ghost')[0])
        self.assertNotIn(f'自主 ¥{total_autonomy:.6f}', self.budget.cost_lines(character='ghost')[0])

    def test_autonomy_budget_blocks_before_model_request(self):
        with self.budget.autonomous('test', Decimal('0.000001')):
            with self.assertRaises(BudgetExceeded):
                self.budget.reserve(self.cfg)
        self.model.assert_not_called()

    def test_model_cache_display_includes_autonomy_requests(self):
        with self.budget.autonomous('test'):
            request_id, _ = self.budget.reserve(self.cfg)
            self.budget.settle(request_id, self.cfg, 100, 20, 50)
        self.assertIn('50%', self.budget.cost_lines()[1])
        self.assertIn('自主', self.budget.cost_lines()[1])

    def test_incomplete_autonomy_record_stops_safely(self):
        self.store.append('test/autonomy.jsonl', {'started_at': 'not-a-time', 'result': '搁置'})
        with self.assertRaises(UserError):
            AutonomyController(self.chat, self.hub)

    def test_paused_service_has_no_wake_and_daily_cap_hides_next_wake(self):
        self.assertIsNone(self.controller.next_wake())
        self.activity.set(True)
        self.controller.rows = [{'started_at': self.budget.clock(), 'result': '搁置'},
                                {'started_at': self.budget.clock(), 'result': '搁置'}]
        self.assertIsNone(self.controller.next_wake())

    def test_old_single_alarm_survives_restart_and_only_writes_the_current_format(self):
        self.activity.set(True)
        at = (datetime.now().astimezone() + timedelta(hours=1)).isoformat()
        path = 'test/autonomy-alarm.json'
        self.store.replace(path, {'alarm_id': 'legacy', 'at': at, 'state': 'pending', 'reason': 'Old alarm'})
        reopened = AutonomyController(self.chat, self.hub)
        self.assertEqual(reopened.status()['scheduled_wakes'][0]['note'], 'Old alarm')
        self.assertEqual(reopened.set_next_wake({'at': '', 'cancel': 'legacy'})[1], '成功')
        saved = json.loads((self.store.root / path).read_text(encoding='utf-8'))
        self.assertEqual([(item['alarm_id'], item['state']) for item in saved['alarms']],
                         [('legacy', 'cancelled')])
        self.assertEqual(AutonomyController(self.chat, self.hub).status()['scheduled_wakes'], [])

    def test_several_alarms_are_kept_persisted_and_the_earliest_is_shown(self):
        self.activity.set(True)
        self.controller.interval = timedelta(hours=3)
        first_at = (datetime.now().astimezone() + timedelta(hours=2)).isoformat()
        result, state, _ = self.controller.set_next_wake({
            'at': first_at, 'reason': 'Continue the spider silk research.'})
        self.assertEqual(state, '成功')
        self.assertIn('is scheduled for', result)
        second_at = (datetime.now().astimezone() + timedelta(hours=2, minutes=30)).isoformat()
        _, state, _ = self.controller.set_next_wake({
            'at': second_at, 'reason': 'Check the new measurements.'})
        self.assertEqual(state, '成功')
        saved = json.loads((self.store.root / 'test' / 'autonomy-alarm.json').read_text(encoding='utf-8'))
        self.assertEqual([alarm['state'] for alarm in saved['alarms']], ['pending', 'pending'])

        restarted = AutonomyController(self.chat, self.hub)
        # Natural wakes vary (ticket 139); keep the next one far away so the alarms decide.
        far = datetime.now().astimezone() + timedelta(days=2)
        restarted._periodic_next_wake = lambda state: far
        status = restarted.status()
        self.assertEqual(status['next_wake_reason'], 'Continue the spider silk research.')
        self.assertEqual([item['note'] for item in status['scheduled_wakes']],
                         ['Continue the spider silk research.', 'Check the new measurements.'])
        self.assertIn('Check the new measurements.', restarted.wake_count_text())

        first_id = status['scheduled_wakes'][0]['id']
        _, state, _ = restarted.set_next_wake({'at': '', 'reason': '', 'cancel': first_id})
        self.assertEqual(state, '成功')
        self.assertEqual(restarted.status()['next_wake_reason'], 'Check the new measurements.')

    def test_empty_alarm_target_cannot_cancel_pending_alarms(self):
        self.activity.set(True)
        at = (datetime.now().astimezone() + timedelta(hours=6)).isoformat()
        self.assertIn('is scheduled for', self.controller.set_next_wake({'at': at, 'reason': 'Own alarm'})[0])
        result, _, _ = self.controller.set_next_wake({'at': ''})
        self.assertIn('give its ID', result)
        self.assertEqual(len(self.controller.status()['scheduled_wakes']), 1)
        self.controller.set_next_wake({'at': '', 'cancel': 'all'})
        self.assertEqual(self.controller.status()['scheduled_wakes'], [])

    def test_peter_manages_own_life_records_and_old_alarms_through_model_requests(self):
        self.activity.set(True)
        cfg = replace(self.cfg, id='peter', tools={'enabled': True, 'max_steps': 10, 'max_output_tokens': 50},
                      provider={**self.cfg.provider, 'max_input_tokens': 60000},
                      autonomy={**self.cfg.autonomy, 'daily_max_runs': 6})
        received = []
        steps = []
        tools = SimpleNamespace(tools=[], description='', startup_notice=None, capability_event=None,
                                capability_event_model=None, capability_record=None)

        def model(messages, **options):
            received.append(list(messages))
            if not steps:
                return SimpleNamespace(tool_calls=[], content='Done.'), 100, 20, 0
            tool, args = steps.pop(0)
            self.assertIn(tool, [s['function']['name'] for s in options['tools']])
            call = SimpleNamespace(id=f'call-{len(received)}', function=SimpleNamespace(
                name=tool, arguments=json.dumps(args)))
            return SimpleNamespace(tool_calls=[call], content=None,
                                   model_dump=lambda **_: {'role': 'assistant', 'tool_calls': []}), 100, 20, 0

        def receipt():
            return next(m['content'] for m in reversed(received[-1]) if m['role'] == 'tool')

        def wake(*operations):
            steps.extend(operations)
            chat = Chat(cfg, self.store, self.budget, model, tools=tools)
            controller = AutonomyController(chat, self.hub)
            controller.run()
            self.assertFalse(steps, controller.rows)
            return chat, controller

        at = (datetime.now().astimezone() + timedelta(hours=6)).isoformat()
        chat, controller = wake(
            ('life_record', {'action': 'create', 'kind': 'plan', 'title': 'Own plan'}),
            ('set_next_wake', {'at': at, 'reason': 'Audit test reminder'}))
        alarm_id = controller.status()['scheduled_wakes'][0]['id']
        self.assertIn(alarm_id, receipt())
        chat.life_records.write({'kind': 'note', 'title': 'User note'}, 'user')
        i = len(received)
        wake(('life_record', {'action': 'list', 'kind': 'plan'}))
        self.assertIn(alarm_id, str(received[i]))
        items = json.loads(receipt())
        self.assertEqual([row['title'] for row in items], ['Own plan'])

        chat, controller = wake(
            ('life_record', {'action': 'delete', 'id': items[0]['id']}),
            ('set_next_wake', {'at': ''}),
            ('set_next_wake', {'at': '', 'cancel': alarm_id}))
        self.assertIn('Cancelled 1', receipt())
        self.assertFalse(controller.status()['scheduled_wakes'])
        self.assertEqual([r['title'] for r in chat.life_records.read()], ['User note'])
        from veil.chat.chat_search import autonomous_action_receipts
        receipts = list(autonomous_action_receipts(self.store, 'peter'))
        self.assertEqual([row['tool'] for row, _ in receipts],
                         ['life_record', 'set_next_wake', 'life_record', 'set_next_wake'])
        self.assertTrue(all(not unknown for _, unknown in receipts))

        from veil.life.life_records import LifeRecords
        save = LifeRecords._save

        def commit_then_fail(records, rows):
            save(records, rows)
            raise OSError('Isolated lost return after commit.')

        create = {'action': 'create', 'kind': 'plan', 'title': 'One plan, even after a lost return'}
        with patch.object(LifeRecords, '_save', commit_then_fail):
            wake(('life_record', create))
        receipts = list(autonomous_action_receipts(self.store, 'peter'))
        self.assertTrue(receipts[-1][1])
        self.assertEqual(receipts[-1][0]['state'], '结果未确认')
        chat, _ = wake(('life_record', create), ('life_record', {'action': 'list', 'kind': 'plan'}))
        self.assertEqual([row['title'] for row in json.loads(receipt())], [create['title']])
        self.assertEqual(len([row for row in chat.life_records.read() if row['title'] == create['title']]), 1)


    def test_next_wake_rejects_too_soon_without_rewriting_and_rejects_over_seven_days(self):
        self.activity.set(True)
        result, state, _ = self.controller.set_next_wake({
            'at': (datetime.now().astimezone() + timedelta(minutes=14)).isoformat(), 'reason': 'Continue research.'})
        self.assertEqual(state, '被拒绝')
        self.assertIn('No alarm was saved', result)
        self.assertEqual(self.controller._pending_alarms(), [])
        result, state, _ = self.controller.set_next_wake({
            'at': (datetime.now().astimezone() + timedelta(days=8)).isoformat(), 'reason': 'Continue research.'})
        self.assertEqual(state, '被拒绝')
        self.assertIn('more than 7 days', result)
        _, state, _ = self.controller.set_next_wake({
            'at': (datetime.now().astimezone() + timedelta(minutes=16)).isoformat(),
            'reason': 'Finish what I was saying.'})
        self.assertEqual(state, '成功')

    def test_next_wake_cancellation_and_late_claim_are_at_most_once(self):
        from veil.core.agent_types import AUTONOMY_WAKE
        self.activity.set(True)
        self.controller.interval = timedelta(hours=3)
        alarm = {'alarm_id': 'fixture-alarm',
                 'at': (datetime.now().astimezone() - timedelta(minutes=5)).isoformat(),
                 'reason': 'Contact Lan about the morning reminder.', 'state': 'pending'}
        self.controller._save_alarms(self.controller._read_alarms() + [alarm])
        self.hub.autonomy = self.controller
        self.assertIs(self.hub.input_fn(), AUTONOMY_WAKE)
        self.assertEqual(self.controller.claimed_wake_reason, alarm['reason'])
        self.assertIn(alarm['reason'], self.controller._context(self.controller.claimed_wake_reason))
        self.assertEqual(self.controller._read_alarms()[-1]['state'], 'consumed')

        restarted = AutonomyController(self.chat, self.hub)
        restarted.interval = timedelta(hours=3)
        self.assertFalse(restarted.due())
        self.assertFalse(restarted.claim_due())

        _, state, _ = restarted.set_next_wake({'at': '', 'reason': '', 'cancel': 'all'})
        self.assertEqual(state, '成功')
        self.assertEqual(restarted._read_alarms()[-1]['state'], 'consumed')

    def test_due_alarm_missed_at_daily_cap_is_not_replayed_next_day(self):
        self.activity.set(True)
        alarm = {'alarm_id': 'fixture-alarm',
                 'at': (datetime.now().astimezone() - timedelta(minutes=5)).isoformat(),
                 'reason': 'Contact Lan.', 'state': 'pending'}
        self.controller._save_alarms(self.controller._read_alarms() + [alarm])
        self.controller._eligible_count = lambda day=None: self.controller.daily_max_runs
        self.assertFalse(self.controller.due())
        self.assertEqual(self.controller._read_alarms()[-1]['state'], 'missed')

        restarted = AutonomyController(self.chat, self.hub)
        self.assertFalse(restarted.due())
        self.assertFalse(restarted.claim_due())

    def test_periodic_wake_remains_scheduled_before_a_later_alarm(self):
        self.activity.set(True)
        self.controller.interval = timedelta(minutes=30)
        self.controller.set_next_wake({
            'at': (datetime.now().astimezone() + timedelta(hours=4)).isoformat(),
            'reason': 'Continue research.'})
        status = self.controller.status()
        self.assertLess(datetime.fromisoformat(status['next_wake_at']),
                        datetime.fromisoformat(self.controller._read_alarms()[-1]['at']))
        self.assertIsNone(status['next_wake_reason'])

    def test_set_next_wake_tool_is_offered_as_a_direct_action(self):
        from veil.tools.tools_agent import tool_policy
        self.activity.set(True)
        names = {schema['function']['name'] for schema in self.chat.tool_schemas()}
        self.assertIn('set_next_wake', names)
        self.assertEqual(tool_policy('set_next_wake'), 'allow')
        call = SimpleNamespace(function=SimpleNamespace(
            name='set_next_wake', arguments=json.dumps({
                'at': (datetime.now().astimezone() + timedelta(hours=2)).isoformat(),
                'reason': 'Continue the research.'})))
        execution = self.chat._execute_tool_call(call, 'request', 'call', False)
        self.assertEqual(execution.state, '成功')
        self.assertIn('is scheduled for', execution.result)
        self.assertIn('Continue the research.', execution.summary)

    def test_chat_can_enqueue_several_without_interrupting_an_active_wake(self):
        self.hub.autonomy = self.controller
        self.controller.active = self.hub.autonomy_busy = True
        self.assertEqual(self.hub.submit('continue chat', 'one'), 'accepted')
        self.assertEqual(self.hub.submit('continue chat', 'one'), 'duplicate')
        self.assertEqual(self.hub.submit('another message', 'two'), 'accepted')
        self.assertFalse(self.hub.autonomy_interrupted.is_set())
        self.assertFalse(self.hub.snapshot(0)['busy'])
        queued = self.hub.inbox.get_nowait()
        self.assertEqual(queued[0], 'continue chat')
        self.assertIsNone(queued[1])
        self.assertTrue(callable(queued[2]))
        self.assertEqual(queued[3], 'one')
        self.assertEqual(self.hub.inbox.get_nowait()[3], 'two')

    def test_live_message_can_be_answered_now_without_stopping_wake(self):
        self._check_live_message_choice('send_message', {'text': 'Answer now.', 'done': True})

    def test_live_message_can_be_answered_later_without_stopping_wake(self):
        self._check_live_message_choice('reply_later', {'minutes': 2, 'note': 'Answer the incoming message.'})

    def test_live_message_can_be_left_unanswered_without_stopping_wake(self):
        self._check_live_message_choice('stay_silent', {})

    def _check_live_message_choice(self, choice, args):
        from test_tools import ToolLoopTests
        helper = ToolLoopTests()
        self.activity.set(True)
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 8, 'max_output_tokens': 50})
        def tool(name, params, key):
            return (helper.message([helper.tool_call(name, json.dumps(params), key)]), 100, 20, 0)

        def step(messages, **kwargs):
            n = model.call_count
            if n == 1:
                self.assertEqual(self.hub.submit('Earlier message', choice + '-earlier'), 'accepted')
                self.assertEqual(self.hub.submit('Live ' + choice, choice), 'accepted')
                self.assertFalse(self.hub.autonomy_interrupted.is_set())
                return tool('write_file', {'operation': 'append', 'path': 'lab/before.md', 'content': 'before'}, 'before')
            if n == 2:
                self.assertIn([{'type': 'text', 'text': 'Earlier message'}, {'type': 'text', 'text': 'Live ' + choice}], [m['content'] for m in messages if m['role'] == 'user'])
                self.assertTrue({'send_message', 'reply_later', 'stay_silent'} <= {
                    item['function']['name'] for item in kwargs['tools']})
                return tool(choice, args, 'choice')
            if n == 3:
                return tool('write_file', {'operation': 'append', 'path': 'lab/after.md', 'content': 'after'}, 'after')
            return SimpleNamespace(tool_calls=[], content='Finished my work.'), 100, 20, 0

        model = Mock(side_effect=step)
        tools = SimpleNamespace(
            tools=[SimpleNamespace(name='write_file', description='Write or append.', inputSchema={})],
            capability_event=None, capability_event_model=None, description='Available',
            preview_summary=lambda name, args: args.get('path', ''),
            invoke=Mock(return_value=('saved', '成功', 'lab/note.md')))
        chat = Chat(cfg, self.store, self.budget, model, tools=tools, output=self.hub.output)
        controller = AutonomyController(chat, self.hub)
        self.hub.chat, self.hub.autonomy = chat, controller
        chat.claim_steer, chat.steer_pending = self.hub.claim_steer, self.hub.steer_pending
        self.hub.autonomy_busy = True
        controller.run()
        self.assertEqual(model.call_count, 4)
        self.assertEqual([c.args[1]['path'] for c in tools.invoke.call_args_list],
                         ['lab/before.md', 'lab/after.md'])
        self.assertTrue(self.hub.inbox.empty())
        rows = self.store.read(chat.path)
        self.assertEqual(sum(r.get('message_id') == choice for r in rows), 1)
        self.assertEqual(sum(r.get('content') == 'Answer now.' for r in rows), int(choice == 'send_message'))
        if choice == 'reply_later':
            reminders = json.loads((self.store.root / 'test/reply-later.json').read_text('utf-8'))
            self.assertEqual(reminders['pending'][0]['batch_id'], choice)
        self.assertTrue(any(row['state'] == '成功' and row['tool'] == choice
                            for row in controller.rows[-1]['tools']))

    def test_incoming_chat_at_natural_end_stays_queued_without_extra_wake_request(self):
        self._check_queued_after_glance('end', ordinary_wake=True)

    def test_incoming_chat_at_step_limit_stays_queued(self):
        self._check_queued_after_glance('limit')

    def test_glance_passes_incoming_chat_to_next_existing_tool_request(self):
        self._check_queued_after_glance('accept')

    def test_glance_returns_unread_messages_to_normal_chat_on_request_failure(self):
        self._check_queued_after_glance('fail')

    def _check_queued_after_glance(self, outcome, *, ordinary_wake=False):
        from test_tools import ToolLoopTests
        from veil.autonomy.autonomy import GlanceController
        from veil.core.agent_types import RequestNotSent

        helper = ToolLoopTests()
        final = SimpleNamespace(tool_calls=[], content='Finished looking.')
        read = helper.message([helper.tool_call('read_file', '{"path":"lab/a.txt"}', 'read')])

        def reply(messages, **kwargs):
            contents = [json.dumps(message['content']) for message in messages if message['role'] == 'user']
            if model.call_count == 1:
                self.assertEqual(self.hub.submit('first note', 'first'), 'accepted')
                self.assertEqual(self.hub.submit('second note', 'second'), 'accepted')
                return (final if outcome == 'end' else read), 100, 20, 0
            if outcome == 'limit':
                self.assertIsNone(kwargs.get('tools'))
                self.assertFalse(any('first note' in content for content in contents))
                return final, 100, 20, 0
            self.assertTrue({'send_message', 'reply_later', 'stay_silent'} <= {
                item['function']['name'] for item in kwargs['tools']})
            self.assertTrue(any('first note' in content and 'second note' in content for content in contents))
            if outcome == 'fail':
                raise RequestNotSent('synthetic local refusal before dispatch')
            return final, 100, 20, 0

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 8, 'max_output_tokens': 50})
        model = Mock(side_effect=reply)
        tools = SimpleNamespace(
            tools=[SimpleNamespace(name='read_file', description='Read.', inputSchema={})],
            capability_event=None, capability_event_model=None, description='Available',
            preview_summary=lambda name, args: args.get('path', ''),
            invoke=Mock(return_value=('contents', '\u6210\u529f', 'lab/a.txt')))
        chat = Chat(cfg, self.store, self.budget, model, tools=tools, output=self.hub.output)
        chat.message_receipt_output = self.hub.output
        glance = GlanceController(chat, self.hub)
        self.hub.chat = chat
        chat.claim_steer, chat.steer_pending = self.hub.claim_steer, self.hub.steer_pending
        if outcome == 'limit':
            glance.max_steps = 1
        if ordinary_wake:
            self.activity.set(True)
            self.hub.autonomy_busy = True
            AutonomyController(chat, self.hub).run()
        else:
            with (patch.object(glance, '_observe', return_value=({'application': 'desktop'}, 'No active window.', None)),
                  patch.object(glance, '_desktop_is_open', return_value=True)):
                glance.run()

        self.assertEqual(model.call_count, 1 if outcome == 'end' else 2)
        self.assertFalse(any(event['kind'] == 'message_read' for event in self.hub.snapshot(0)['events']))
        self.assertFalse(any(row.get('read_message_id') for row in self.store.read('test/message-processing.jsonl')))
        stored = {row['message_id'] for row in self.store.read(chat.path) if row.get('message_id')}
        if outcome == 'accept':
            self.assertTrue(self.hub.inbox.empty())
            self.assertTrue({'first', 'second'} <= stored)
        else:
            self.assertFalse({'first', 'second'} & stored)
            upcoming = self.hub.claim_steer(wait=False)
            self.assertEqual([row['message_id'] for row in upcoming.user_events], ['first', 'second'])

    def test_chat_queued_during_due_check_wins_over_autonomy_wake(self):
        self.activity.set(True)
        self.hub.autonomy = self.controller

        def due_with_chat(*, allow_periodic=True):
            self.hub.inbox.put('continue chat')
            return True
        self.controller.due = due_with_chat
        self.assertEqual(self.hub.input_fn(), 'continue chat')
        self.assertFalse(self.hub.autonomy_busy)

    def test_interrupt_arriving_before_run_is_not_cleared(self):
        self.activity.set(True)
        self.hub.autonomy_interrupted.set()
        self.controller.run()
        row = self.store.read('test/autonomy.jsonl')[-1]
        self.assertEqual(row['result'], '被打断')

    def progress_chat(self, followup):
        from test_tools import ToolLoopTests
        helper = ToolLoopTests()
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 4, 'max_output_tokens': 50})
        call = helper.tool_call('write_file', '{"operation":"append","path":"lab/progress.md","content":"fixture"}', 'a')
        model = Mock(side_effect=[(helper.message([call]), 100, 20, 0), followup])
        tools = Mock()
        tools.tools = [SimpleNamespace(name='write_file', description='Write or append', inputSchema={})]
        tools.capability_event = None
        tools.invoke.return_value = ('saved', '成功', 'lab/progress.md')
        self.activity.set(True)
        chat = Chat(cfg, self.store, self.budget, model, tools=tools)
        return AutonomyController(chat, self.hub), model, tools

    def test_later_provider_failure_keeps_progress_and_next_wake_evidence(self):
        controller, model, tools = self.progress_chat(RuntimeError('fixture transport failed'))
        controller.run()
        row = controller.rows[-1]
        self.assertEqual(row['result'], '部分完成')
        self.assertEqual(row['lab_files_changed'], ['lab/progress.md'])
        self.assertEqual(row['tools'][0]['state'], '成功')
        restarted = AutonomyController(controller.chat, self.hub)
        self.assertIn('lab/progress.md', restarted._context())
        self.assertEqual(restarted.status()['last_activity']['result'], '部分完成')
        self.assertEqual(tools.invoke.call_count, 1)

    def test_unverified_ledger_neither_dispatches_nor_asks_for_budget(self):
        from veil.system.ledger_recovery import mark_unverified

        self.activity.set(True)
        mark_unverified(self.store.root, 'synthetic-test', 1, 'synthetic-evidence.jsonl')
        self.controller.run()
        self.model.assert_not_called()
        self.assertIsNone(self.chat.pending_approvals.pending_for('budget', 'autonomy'))
        self.assertIn('待核实', self.controller.rows[-1]['result_reason'])

    def test_interrupted_write_is_blocked_in_next_actual_wake(self):
        from test_tools import ToolLoopTests
        from veil.core.agent_types import _ToolExecution

        helper = ToolLoopTests()
        controller, model, tools = self.progress_chat(RuntimeError('fictional provider interruption'))
        controller.chat.cfg.provider['max_input_tokens'] = 12_000
        tools.preview_summary.side_effect = lambda name, args: args.get('path', name)
        controller.chat._execute_tool_call = Mock(return_value=_ToolExecution(
            'uncertain fictional write', '结果未知', 'lab/progress.md'))
        controller.run()
        self.assertEqual(controller.chat._execute_tool_call.call_count, 1)
        self.assertTrue(any(row.get('state') == '结果未知' for row in self.store.read('test/tools.jsonl')))

        chat = controller.chat
        restarted = AutonomyController(chat, self.hub)
        repeated = helper.tool_call('write_file', '{"operation":"append","path":"lab/progress.md","content":"fixture"}', 'new-id')
        model.side_effect = [
            (helper.message([repeated]), 100, 20, 0),
            (SimpleNamespace(content='paused pending verification', tool_calls=[]), 100, 20, 0),
        ]
        restarted.run()
        self.assertEqual(chat._execute_tool_call.call_count, 1)
        self.assertIn('lab/progress.md', str(model.call_args_list[-2].args[0]))
        self.assertTrue(any(row.get('state') == '被拒绝' and 'do not replay' in row.get('detail', '')
                            for row in self.store.read('test/tools.jsonl')))

    def test_routing_statistics_write_failure_keeps_successful_wake_message(self):
        text = 'Fictional wake message that must still be delivered once.'
        chat, _ = self.autonomous_message_chat([self.message_call('call-routing-lock', text)])
        self.activity.set(True)
        controller = AutonomyController(chat, self.hub)
        with patch('veil.core.model_routing.save_routing_state', side_effect=PermissionError('locked state')), \
                self.assertLogs('veil.core.model_routing', level='WARNING'):
            controller.run()
        self.assertTrue(self.activity.enabled())
        self.assertEqual(controller.rows[-1]['result'], '完成')
        deliveries = [row for row in self.store.read(chat.path) if row.get('content') == text]
        self.assertEqual(len(deliveries), 1)
        self.assertIsNotNone(deliveries[0].get('autonomy_run_id'))

    def test_one_tool_error_keeps_next_wake_and_blocks_only_the_same_write(self):
        from test_tools import ToolLoopTests
        from veil.core.agent_types import _ToolExecution
        from veil.system.runtime_monitor import RuntimeMonitor

        helper = ToolLoopTests()
        controller, model, tools = self.progress_chat(
            (SimpleNamespace(content='I will leave that for now.', tool_calls=[]), 100, 20, 0))
        chat = controller.chat
        chat.cfg.provider['max_input_tokens'] = 12_000
        chat.runtime_monitor = RuntimeMonitor(self.store, self.cfg.id, self.activity.enabled)
        tools.preview_summary.side_effect = lambda name, args: args.get('path', name)
        chat._execute_tool_call = Mock(side_effect=[
            _ToolExecution('fictional failure after dispatch', '出错', 'lab/progress.md'),
            _ToolExecution('saved independently', '成功', 'lab/other.md'),
        ])
        controller.run()
        self.assertTrue(self.activity.enabled())
        self.assertEqual(chat.runtime_monitor.snapshot()['code'], 'side_effect_result_unknown')
        same = helper.tool_call('write_file',
            '{"operation":"append","path":"lab/progress.md","content":"fixture"}', 'same')
        other = helper.tool_call('write_file',
            '{"operation":"append","path":"lab/other.md","content":"something new"}', 'other')
        model.side_effect = [
            (helper.message([same, other]), 100, 20, 0),
            (SimpleNamespace(content='Did something else instead.', tool_calls=[]), 100, 20, 0),
        ]
        AutonomyController(chat, self.hub).run()
        self.assertTrue(self.activity.enabled())
        self.assertEqual(chat._execute_tool_call.call_count, 2)
        rows = self.store.read('test/tools.jsonl')
        self.assertTrue(any(row['state'] == '被拒绝' and 'do not replay' in row.get('detail', '')
                            for row in rows))
        self.assertTrue(any(row['state'] == '成功' and row['path'] == 'lab/other.md' for row in rows))

    def test_length_stop_keeps_saved_file_and_is_not_a_personal_decision(self):
        from test_tools import ToolLoopTests
        helper = ToolLoopTests()
        denied = helper.message([helper.tool_call('write_file',
            '{"operation":"append","path":"lab/next.md","content":"fixture"}', 'b')], reasoning='x' * 14000)
        controller, model, tools = self.progress_chat((denied, 120, 20, 0))
        controller.run()
        row = controller.rows[-1]
        self.assertEqual(row['result'], '部分完成')
        self.assertIn('程序限制', row['decision'])
        self.assertIn('长度上限', row['result_reason'])
        self.assertEqual(row['lab_files_changed'], ['lab/progress.md'])
        self.assertEqual(tools.invoke.call_count, 1)
        self.assertIn('lab/progress.md', controller.command())

    def test_legacy_false_success_is_corrected_for_display_without_rewriting_file(self):
        self.controller.run()
        row = self.controller.rows[-1]
        row.update(result='完成', decision='工具调用记录超过长度上限，未执行工具。', tools=[
            {'tool': 'append_file', 'path': 'lab/progress.md', 'state': '成功'},
            {'tool': 'pulse', 'path': 'pulse', 'state': '出错'}],
            lab_files_changed=['lab/progress.md', 'lab/progress.md'])
        original = self.store.read('test/autonomy.jsonl')
        shown = self.controller.status()['last_activity']
        self.assertEqual(shown['result'], '部分完成')
        self.assertNotIn('本次决定结束', self.controller.status()['last_result'])
        self.assertEqual(shown['lab_files_changed'], ['lab/progress.md'])
        self.assertEqual(self.store.read('test/autonomy.jsonl'), original)

    def test_english_summary_keeps_natural_note_without_four_line_protocol(self):
        self.activity.set(True)
        prompt = self.controller._context()
        self.assertNotIn('Decision: ...\nReason: ...\nFocus: ...\nNext step: ...', prompt)
        self.assertIn("You don't need a saved idea or an assignment.", prompt)
        self.assertNotIn('Nobody is waiting on you', prompt)
        self.assertNotIn('only message if you actually want to share', prompt)
        self.assertIn('Never report waking.', prompt)
        self.assertIn('or simply let the moment pass', prompt)
        self.assertNotIn('Choose a safe, useful task to continue', prompt)
        self.assertNotIn('Do not force activity just to produce output.', prompt)
        self.assertNotRegex(prompt, r'[\u3400-\u9fff]')
        self.model.return_value = ('Felt quiet tonight, just rested.', 100, 20, 0)
        self.controller.run()
        self.assertEqual(self.controller.rows[-1]['note'], 'Felt quiet tonight, just rested.')
        self.assertEqual(self.controller.rows[-1]['next_step'], '')


    def activity_row(self, started, result, files, tools=(), focus='', next_step=''):
        return {'started_at': started, 'finished_at': started, 'decision': 'continue work',
                'reason': 'fixture', 'tools': list(tools), 'lab_files_changed': list(files),
                'result': result, 'result_reason': 'fixture detail', 'current_focus': focus,
                'next_step': next_step, 'cost_cny': '0'}

    def test_threads_span_more_than_the_last_two_wakes(self):
        base = datetime.now().astimezone() - timedelta(hours=4)
        rows = [self.activity_row((base + timedelta(minutes=30 * i)).isoformat(), '部分完成',
                                  ['lab/desktop-pet/companion/index.html'], next_step='fix the mouth')
                for i in range(4)]
        self.controller.rows = rows
        prompt = self.controller._context()
        self.assertIn('Threads across your recent wakes', prompt)
        self.assertIn('lab/desktop-pet', prompt)
        self.assertIn('4 wakes since', prompt)
        self.assertIn('next step recorded: fix the mouth', prompt)
        self.assertIn('not a request to continue', prompt)
        # The two most recent records are already shown separately; the thread block is the only place
        # that still names the first wake of this work.
        first = base.strftime('%m-%d %H:%M')
        self.assertIn(first, prompt)

    def test_threads_never_report_an_unfinished_wake_as_complete(self):
        base = datetime.now().astimezone() - timedelta(hours=2)
        bad = [{'tool': 'append_file', 'path': 'lab/progress.md', 'state': '出错'}]
        rows = [self.activity_row(base.isoformat(), '部分完成', ['lab/progress.md']),
                self.activity_row((base + timedelta(minutes=30)).isoformat(), '完成',
                                  ['lab/progress.md'], tools=bad)]
        self.controller.rows = rows
        prompt = self.controller._context()
        self.assertIn('lab/progress.md', prompt)
        self.assertNotIn('ended complete', prompt)
        self.assertIn('failed', prompt)

    def test_threads_show_unconfirmed_actions_instead_of_success(self):
        base = datetime.now().astimezone() - timedelta(hours=2)
        pending = [{'tool': 'append_file', 'path': 'lab/progress.md', 'state': '结果未确认'}]
        rows = [self.activity_row(base.isoformat(), '部分完成', ['lab/progress.md']),
                self.activity_row((base + timedelta(minutes=30)).isoformat(), '部分完成',
                                  ['lab/progress.md'], tools=pending)]
        self.controller.rows = rows
        prompt = self.controller._context()
        self.assertIn('1 action(s) unconfirmed', prompt)
        self.assertIn('check them before reusing that work', prompt)

    def test_one_wake_does_not_produce_a_threads_block(self):
        base = datetime.now().astimezone() - timedelta(hours=1)
        self.controller.rows = [self.activity_row(base.isoformat(), '部分完成', ['lab/redline/index.html'])]
        prompt = self.controller._context()
        self.assertNotIn('Threads across your recent wakes', prompt)

    def test_threads_can_be_switched_off(self):
        base = datetime.now().astimezone() - timedelta(hours=2)
        rows = [self.activity_row(base.isoformat(), '部分完成', ['lab/redline/index.html']),
                self.activity_row((base + timedelta(minutes=30)).isoformat(), '部分完成',
                                  ['lab/redline/index.html'])]
        self.controller.rows = rows
        self.chat.cfg.autonomy['threads'] = False
        prompt = self.controller._context()
        self.assertNotIn('Threads across your recent wakes', prompt)
        self.assertNotIn('Files you already read', prompt)

    def test_unchanged_read_is_listed_only_while_the_file_is_unchanged(self):
        from veil.autonomy.wake_context import unchanged_read_lines
        workspace = self.root / 'workspace'
        (workspace / 'lab').mkdir(parents=True)
        note = workspace / 'lab' / 'notes.html'
        note.write_text('<html></html>', encoding='utf-8')
        started = datetime.now().astimezone() - timedelta(hours=1)
        old = started.timestamp() - 3600
        note.touch()
        note.chmod(0o644)
        import os
        os.utime(note, (old, old))
        row = {'started_at': started.isoformat()}
        tools = [{'autonomy_run_id': started.isoformat(), 'tool': 'read_the_notes',
                  'path': 'lab/notes.html', 'state': '成功'}]
        canonical = lambda name: 'read_text_file' if name in ('read_the_notes', 'read_text_file') else name
        listed = unchanged_read_lines([row], tools, workspace, canonical)
        self.assertTrue(listed)
        self.assertIn('lab/notes.html', listed[0])
        self.assertIn('unchanged since', listed[0])
        os.utime(note, (started.timestamp() + 60, started.timestamp() + 60))
        self.assertEqual(unchanged_read_lines([row], tools, workspace, canonical), [])

    def test_only_successful_untruncated_file_reads_are_listed(self):
        from veil.autonomy.wake_context import unchanged_read_lines
        workspace = self.root / 'workspace'
        (workspace / 'lab').mkdir(parents=True)
        note = workspace / 'lab' / 'notes.html'
        note.write_text('body', encoding='utf-8')
        started = datetime.now().astimezone() - timedelta(hours=1)
        import os
        os.utime(note, (started.timestamp() - 60, started.timestamp() - 60))
        row = {'started_at': started.isoformat()}
        canonical = lambda name: 'read_text_file' if name == 'read_the_notes' else name
        truncated = [{'autonomy_run_id': started.isoformat(), 'tool': 'read_the_notes',
                      'path': 'lab/notes.html', 'state': '成功', 'result_state': '已截断'}]
        self.assertEqual(unchanged_read_lines([row], truncated, workspace, canonical), [])
        status = [{'autonomy_run_id': started.isoformat(), 'tool': 'nostos_status',
                   'path': 'nostos_status', 'state': '成功'}]
        self.assertEqual(unchanged_read_lines([row], status, workspace, canonical), [])
        outside = [{'autonomy_run_id': started.isoformat(), 'tool': 'read_the_notes',
                    'path': '../outside.txt', 'state': '成功'}]
        self.assertEqual(unchanged_read_lines([row], outside, workspace, canonical), [])

    def test_batch_receipt_does_not_guess_unchanged_file_identities(self):
        from veil.autonomy.wake_context import unchanged_read_lines
        workspace = self.root / 'workspace'
        (workspace / 'lab').mkdir(parents=True)
        for name in ('one.py', 'two.py'):
            path = workspace / 'lab' / name
            path.write_text('x', encoding='utf-8')
        started = datetime.now().astimezone() - timedelta(hours=1)
        import os
        for name in ('one.py', 'two.py'):
            os.utime(workspace / 'lab' / name, (started.timestamp() - 60, started.timestamp() - 60))
        row = {'started_at': started.isoformat()}
        tools = [{'autonomy_run_id': started.isoformat(), 'tool': 'binge_read',
                  'path': 'lab/one.py, lab/two.py', 'state': '成功'}]
        canonical = lambda name: 'read_multiple_files' if name == 'binge_read' else name
        self.assertEqual(unchanged_read_lines([row], tools, workspace, canonical), [])
        tools[0].update(tool='read_text_file', batch_read=True)
        self.assertEqual(unchanged_read_lines([row], tools, workspace, canonical), [])

    def test_crash_recovery_restores_only_this_wakes_confirmed_tools_and_cost(self):
        run_id = self.budget.clock()
        with self.budget.autonomous('test'):
            request_id, _ = self.budget.reserve(self.cfg)
            self.budget.settle(request_id, self.cfg, 100, 20, 0)
        self.store.append('test/tools.jsonl', {'request_id': request_id, 'autonomy_run_id': run_id,
            'tool': 'append_file', 'path': 'lab/saved.md', 'state': '成功'})
        self.store.append('test/tools.jsonl', {'request_id': request_id, 'autonomy_run_id': run_id,
            'call_id': 'old-lab-job', 'tool': 'tinker_in_lab', 'canonical_name': 'run_lab_python',
            'path': 'old Lab job', 'state': '部分完成', 'lab_outputs': ['lab/old-result.txt']})
        self.store.append('test/tools.jsonl', {'request_id': 'other', 'autonomy_run_id': 'old-wake',
            'tool': 'write_file', 'path': 'lab/unrelated.md', 'state': '成功'})
        self.controller.active_path.parent.mkdir(parents=True, exist_ok=True)
        self.controller.active_path.write_text(json.dumps({'started_at': run_id}), encoding='utf-8')
        recovered = AutonomyController(self.chat, self.hub)
        row = recovered.rows[-1]
        self.assertEqual(row['result'], '部分完成')
        self.assertEqual(row['lab_files_changed'], ['lab/saved.md', 'lab/old-result.txt'])
        self.assertEqual(len(row['tools']), 2)
        self.assertEqual(Decimal(row['cost_cny']), self.budget.category_totals('test')[0])
        self.assertIn('lab/saved.md', recovered._context())
        self.model.assert_not_called()

    def test_crash_recovery_charges_exact_wake_not_a_later_same_role_wake(self):
        when = datetime.fromisoformat(self.budget.clock())
        first, later = when.isoformat(), (when + timedelta(minutes=5)).isoformat()
        for wake_id in (first, later):
            with self.subTest(wake_id=wake_id), patch.object(self.budget, 'clock', return_value=wake_id):
                with self.budget.autonomous('test', wake_id=wake_id):
                    reservation, _ = self.budget.reserve(self.cfg)
                    self.budget.settle(reservation, self.cfg, 100, 20, 0)
        self.controller.active_path.parent.mkdir(parents=True, exist_ok=True)
        self.controller.active_path.write_text(json.dumps({'started_at': first}), encoding='utf-8')
        recovered = AutonomyController(self.chat, self.hub)
        cost = self.budget.wake_cost('test', first)
        self.assertGreater(cost, Decimal(0))
        self.assertEqual(Decimal(recovered.rows[-1]['cost_cny']), cost)
        self.assertEqual(self.budget.wake_cost('test', later), cost)
        self.model.assert_not_called()

    def test_crash_recovery_preserves_unconfirmed_tool_without_counting_it_as_success(self):
        run_id = self.budget.clock()
        self.controller.active_path.parent.mkdir(parents=True, exist_ok=True)
        self.controller.active_path.write_text(json.dumps({'started_at': run_id}), encoding='utf-8')
        self.store.append('test/tools.jsonl', {'request_id': 'interrupted', 'call_id': 'interrupted:0:read',
            'autonomy_run_id': run_id, 'tool': 'read_text_file', 'path': 'lab/notes.md', 'state': '成功'})
        self.store.append('test/tools.jsonl', {'request_id': 'interrupted', 'call_id': 'interrupted:1:write',
            'autonomy_run_id': run_id, 'tool': 'write_file', 'path': 'lab/confirmed.md', 'state': '成功'})
        self.store.append('test/tools.jsonl', {'request_id': 'interrupted', 'call_id': 'interrupted:mcp',
            'autonomy_run_id': run_id, 'tool': 'read_thread', 'path': 'read_thread', 'state': '成功',
            'canonical_tool': 'mcp__galatea_garden__read_thread',
            'tool_target': 'thread_id=42, query=PRIVATE, id=991122', 'result_id': 'id=88, title=PRIVATE'})
        self.store.append('test/tools.jsonl', {'request_id': 'interrupted', 'call_id': 'interrupted:0:append',
            'autonomy_run_id': run_id, 'tool': 'append_file', 'path': 'lab/progress.md', 'state': '进行中'})

        recovered = AutonomyController(self.chat, self.hub)
        row = recovered.rows[-1]
        self.assertEqual(row['tools'][-1], {'tool': 'append_file', 'path': 'lab/progress.md', 'state': '结果未确认'})
        self.assertEqual(row['tools'][-2], {
            'tool': 'read_thread', 'path': 'read_thread', 'state': '成功',
            'canonical_tool': 'mcp__galatea_garden__read_thread',
            'tool_target': 'thread_id=42', 'result_id': 'id=88'})
        self.assertEqual(row['lab_files_changed'], ['lab/confirmed.md'])
        self.assertEqual(row['result'], '部分完成')
        self.assertIn('先核实所有“结果未确认”', row['next_step'])
        self.assertIn('lab/progress.md', recovered._context())

    def test_failed_tools_only_are_not_reported_as_a_completed_activity(self):
        final = SimpleNamespace(tool_calls=[], content='决定：结束\n原因：工具不可用')
        controller, model, tools = self.progress_chat((final, 100, 20, 0))
        tools.invoke.return_value = ('fixture service failed', '出错', 'lab/progress.md')
        controller.run()
        row = controller.rows[-1]
        self.assertEqual(row['result'], '失败')
        self.assertEqual(row['lab_files_changed'], [])
        self.assertIn('write_file（结果未确认）', row['result_reason'])

    def test_full_lab_does_not_cut_previous_progress_or_final_format(self):
        self.controller.run()
        row = self.controller.rows[-1]
        row.update(decision='决' * 300, reason='因' * 500, current_focus='关' * 300,
                   next_step='步' * 300, result='部分完成', result_reason='错' * 400,
                   tools=[{'tool': 'append_file', 'path': 'lab/已保存.md', 'state': '成功'}] * 3,
                   lab_files_changed=['lab/已保存.md'])
        self.controller._lab_context = Mock(return_value='LAB_TEXT' + 'x' * 35000)
        text = self.controller._context()
        self.assertNotIn('LAB_TEXT', text)
        self.assertIn('lab/已保存.md', text)
        self.assertIn('步' * 300, text)
        self.assertIn('Never report waking.', text)
        self.assertLessEqual(len(text.encode('utf-8')), 32 * 1024)

    def test_oversized_state_is_trimmed_instead_of_stopping_the_wake(self):
        self.controller.run()
        self.controller.rows[-1]['decision'] = '不可丢失的状态' * 3000
        text = self.controller._context()
        self.assertLessEqual(len(text.encode('utf-8')), 32 * 1024)
        self.assertIn('Never report waking.', text)

    def test_long_previous_wake_tool_list_does_not_block_the_next_wake(self):
        tools = [{'tool': 'read_text_file', 'path': 'lab/' + 'x' * 60 + str(i), 'state': '成功'} for i in range(120)]
        self.store.append('test/autonomy.jsonl', {
            'started_at': '2099-01-01T00:00:00+00:00', 'finished_at': '2099-01-01T00:01:00+00:00',
            'decision': 'd', 'reason': 'r', 'tools': tools, 'lab_files_changed': [], 'result': '完成',
            'result_reason': 'ok', 'current_focus': 'f', 'next_step': 'n', 'cost_cny': '0'})
        context = AutonomyController(self.chat, self.hub)._context()
        self.assertIn('"successful_tool_count": 120', context)
        self.assertLess(context.count('read_text_file'), 20)

    def test_large_receipt_cannot_erase_confirmed_write_when_recovering(self):
        from test_tools import ToolLoopTests
        from veil.core.veil_agent import RequestFailed
        helper = ToolLoopTests()
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 4, 'max_output_tokens': 50})
        calls = [helper.tool_call('read_text_file', '{"path":"lab/source.md"}', 'read'),
                 helper.tool_call('write_file', '{"operation":"append","path":"lab/progress.md","content":"confirmed"}', 'write')]
        model = Mock(side_effect=[(helper.message(calls), 100, 20, 0), RuntimeError('fixture lost reply')])
        target = self.root / 'confirmed-progress.md'
        def invoke(name, args, approval, *, should_stop=None):
            if name == 'read_text_file':
                return 'x' * 6000, '成功', 'lab/source.md'
            with target.open('a', encoding='utf-8') as stream:
                stream.write('confirmed\n')
            return 'receipt' * 1800, '成功', 'lab/progress.md'
        tools = Mock()
        tools.tools = [SimpleNamespace(name=name, description=name, inputSchema={})
                       for name in ('read_text_file', 'write_file')]
        tools.capability_event = None
        tools.invoke.side_effect = invoke
        chat = Chat(cfg, self.store, self.budget, model, tools=tools, output=lambda _: None)
        controller = AutonomyController(chat, self.hub)
        run_id = self.budget.clock()
        chat.autonomy_run_id = run_id
        controller.active_path.parent.mkdir(parents=True, exist_ok=True)
        controller.active_path.write_text(json.dumps({'started_at': run_id}), encoding='utf-8')
        with self.assertRaises(RequestFailed):
            chat.send('synthetic read and append', autonomy=True)
        row = self.store.read('test/tools.jsonl')[-1]
        self.assertEqual(row['state'], '成功')
        self.assertEqual(row['result_state'], '已截断')
        recovered = AutonomyController(chat, self.hub)
        self.assertEqual(recovered.rows[-1]['lab_files_changed'], ['lab/progress.md'])
        self.assertEqual(recovered.rows[-1]['tools'][-1]['state'], '成功')
        self.assertEqual(recovered.rows[-1]['tools'][-1]['result_state'], '已截断')
        self.assertEqual(target.read_text(encoding='utf-8'), 'confirmed\n')
        self.assertEqual(tools.invoke.call_count, 2)

    def test_an_interrupted_wake_keeps_its_own_tool_snapshot(self):
        self.activity.set(True)
        own = {'tool': 'write_file', 'state': '成功', 'path': 'lab/a.txt'}
        other = {'tool': 'read_file', 'state': '成功', 'path': 'other.txt'}

        def send(*args, **kwargs):
            # The turn ran one tool, then a concurrent chat turn moved the shared live list on,
            # and only then did this wake fail.
            self.chat._autonomy_snapshots[self.chat.autonomy_run_id] = {'tools': [own]}
            self.chat.last_tool_summaries = [other]
            raise RequestFailed('synthetic provider failure')

        self.chat._autonomy_snapshots = {}
        self.chat.send = send
        self.controller.run()
        record = self.controller.rows[-1]
        self.assertEqual([own], record['tools'])
        self.assertEqual(['lab/a.txt'], record['lab_files_changed'])

    def test_failed_wake_without_snapshot_does_not_claim_another_turns_tools(self):
        self.activity.set(True)
        other = {'tool': 'write_file', 'state': '成功', 'path': 'other.txt'}

        def send(*args, **kwargs):
            self.chat.last_tool_summaries = [other]
            raise RequestFailed('synthetic provider failure')

        self.chat.send = send
        self.controller.run()
        record = self.controller.rows[-1]
        self.assertEqual([], record['tools'])
        self.assertEqual([], record['lab_files_changed'])

    def test_peters_sticker_delete_is_offered_to_the_wake_and_persists(self):
        from veil.chat.stickers import StickerLibrary

        self.activity.set(True)
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 6, 'max_output_tokens': 50},
                      provider={**self.cfg.provider, 'max_input_tokens': 60000})
        call = SimpleNamespace(id='sticker-delete', function=SimpleNamespace(
            name='stickers', arguments=json.dumps({'pack': 'own', 'delete': 'draft'})))
        first = SimpleNamespace(tool_calls=[call], content=None,
                                model_dump=lambda **_: {'role': 'assistant', 'tool_calls': []})
        final = SimpleNamespace(tool_calls=[], content='Cleaned up an old draft.')
        offered = []

        def model(*args, **kwargs):
            offered.append(kwargs.get('tools'))
            return (first, 100, 30, 0) if len(offered) == 1 else (final, 100, 20, 0)

        tools = SimpleNamespace(tools=[], description='', startup_notice=None, capability_event=None,
                                capability_event_model=None, capability_record=None)
        chat = Chat(cfg, self.store, self.budget, model, tools=tools)
        root = self.root / 'stickers'
        chat.sticker_library = StickerLibrary(root)
        original = chat.sticker_library.add_bytes('own', 'draft', b'\x89PNG\r\n\x1a\n' + b'0' * 20,
                                                   by=cfg.id, create_pack=True)
        controller = AutonomyController(chat, self.hub)
        controller.run()

        self.assertTrue(offered, controller.rows)
        schema = next(s for s in offered[0] if s['function']['name'] == 'stickers')
        self.assertIn('delete', schema['function']['parameters']['properties'])
        library = StickerLibrary(root)
        self.assertEqual(library.names('own'), ('own', []))
        self.assertIsNotNone(library.read_file(original['file']))
        self.assertTrue(any(row.get('side_effect') for row in self.store.read('test/tools.jsonl')
                            if row['tool'] == 'stickers'))

    def test_autonomy_delivers_the_original_bubbles_and_sticker_once_after_composing(self):
        from veil.chat.attachment_utils import inspect_attachment
        from veil.chat.stickers import StickerLibrary

        self.activity.set(True)
        self.hub.chat = self.chat
        self.hub.set_composing(True)
        self.chat.output = self.hub.output
        self.chat.sticker_library = StickerLibrary(self.root / 'stickers')
        self.chat.sticker_library.add_bytes('dogs', 'hello', b'\x89PNG\r\n\x1a\n' + b'0' * 20, create_pack=True)
        self.hub.media.root = self.root / 'media'
        self.hub.media.root.mkdir()
        file_bytes = b'synthetic notes'
        self.chat.attachment_reader = lambda name: {**inspect_attachment(name, file_bytes), 'data': file_bytes}
        self.chat.attachment_saver = self.hub.media.save_attachment
        expected = ['first line', 'second line', '[表情包：dogs/hello]', 'sticker caption', 'attached']

        def send_while_composing(*args, **kwargs):
            self.chat.autonomy_mode = True
            self.chat.turn_memory_refs = ['fictional-memory']
            for n, payload in enumerate(({'text': 'first line\nsecond line', 'done': True},
                                         {'sticker': 'dogs/hello', 'text': 'sticker caption'},
                                         {'file': 'notes.txt', 'text': 'attached'})):
                for _ in range(2):
                    result, state, _tool = self.chat.send_message(
                        json.dumps(payload), self.chat.autonomy_run_id, f'call-{n}')
                    self.assertEqual(state, '已暂缓')
                    self.assertIn('queued', result)
            return '决定：已经排队。'

        with patch('veil.autonomy.phone_push.notify') as notify:
            with patch.object(self.chat, 'send', side_effect=send_while_composing):
                self.controller.run()
            notify.assert_not_called()
            self.assertEqual(self.store.read(self.chat.path), [])
            self.hub._flush_autonomy_messages()
            self.assertEqual(self.store.read(self.chat.path), [])
            self.chat.turn_memory_refs = []
            self.hub.set_composing(False)
            self.hub.next_calendar_poll = float('inf')
            with patch.object(self.hub.inbox, 'get_nowait', side_effect=queue.Empty), \
                 patch.object(self.hub.inbox, 'get', side_effect=EOFError):
                with self.assertRaises(EOFError):
                    self.hub.input_fn()
            self.hub._flush_autonomy_messages()
        rows = self.store.read(self.chat.path)
        self.assertEqual([r['content'] for r in rows], expected)
        live = [e for e in self.hub.events if e['kind'] == 'assistant']
        self.assertEqual([e['message_id'] for e in live], [r['message_id'] for r in rows])
        self.assertEqual([e['text'] for e in live], expected)
        self.assertEqual(notify.call_count, len(expected))
        self.assertEqual([e['memory_refs'] for e in live], [['fictional-memory']] * len(expected))
        self.assertEqual(live[-1]['attachments'][0]['id'], rows[-1]['attachments'][0]['id'])
        self.model.assert_not_called()

    def test_queued_bubble_flushes_after_the_user_batch_commits(self):
        self.hub.chat = self.chat
        self.chat.output = self.hub.output
        self.hub.set_composing(True)
        self.chat.autonomy_mode = True
        self.chat.autonomy_run_id = 'wake-before-batch'
        self.chat.autonomy_composing_active = self.hub.is_user_composing
        self.assertEqual(self.chat.send_message('{"text": "held"}', 'wake', 'tool')[1], '已暂缓')
        self.chat.autonomy_mode = False

        self.hub.inbox.put('first')
        self.hub.inbox.put('second')
        self.hub.set_composing(False)
        with patch('veil.server.web_agent.TYPING_GRACE_SECONDS', 0):
            user_input = self.hub.input_fn()
        self.assertEqual(str(user_input), 'first\nsecond')
        self.assertEqual(self.store.read(self.chat.path), [])
        self.chat.send(str(user_input), user_events=user_input.user_events, on_input_committed=user_input.complete)
        rows = self.store.read(self.chat.path)
        self.assertEqual([(r['role'], r['content']) for r in rows[:3]],
                         [('user', 'first'), ('user', 'second'), ('assistant', 'held')])
        self.model.assert_called_once()

    def test_stop_cancels_a_queued_autonomous_bubble(self):
        self.hub.chat = self.chat
        self.hub.set_composing(True)
        self.chat.autonomy_mode = True
        self.chat.autonomy_run_id = 'wake-1'
        self.chat.autonomy_composing_active = self.hub.is_user_composing
        self.assertEqual(self.chat.send_message('{"text": "queued"}', 'reply', 'tool')[1], '已暂缓')
        self.assertTrue(self.hub.stop_turn())
        self.hub.set_composing(False)
        self.hub._flush_autonomy_messages()
        self.assertEqual(self.store.read(self.chat.path), [])

    def test_queued_bubble_survives_request_failed_and_historical_glance_thought_stays_readable(self):
        from veil.brain.recent_experiences import recent_experience_context, record_glance
        self.activity.set(True)
        self.hub.is_user_composing = lambda: True
        self.chat.output = self.hub.output

        def fail_after_defer(*args, **kwargs):
            self.chat.autonomy_mode = True
            self.chat.send_message(
                json.dumps({'text': '差点没说出的念头'}),
                self.chat.autonomy_run_id,
                'call-defer-fail',
            )
            raise RequestFailed('synthetic provider failure')

        self.chat.send = fail_after_defer
        self.controller.run()
        self.chat.flush_autonomy_messages()
        self.assertEqual([r['content'] for r in self.store.read(self.chat.path)], ['差点没说出的念头'])

        record_glance(self.store, self.cfg, {
            'started_at': '2026-12-02T00:00:00+08:00',
            'foreground': {'application': 'Code', 'title': 'editor'},
            'decision': '安静离开',
            'result': '完成',
            'result_reason': '安静离开',
            'tools': [],
            'deferred_thought': '瞄一眼时想问你累不累',
        })
        ctx = recent_experience_context(self.store, self.cfg)
        self.assertIn('瞄一眼时想问你累不累', ctx)

if __name__ == '__main__':
    unittest.main()
