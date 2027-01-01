import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.calendar_fixture import stored_records
from tests.chat_fixture import TINY_PNG, _text_message, _tool_message, write_character
from tests.file_tool_fixture import file_tool_options
from veil.autonomy.autonomy import AutonomyController, activity_command
from veil.chat import bubbles, message_actions
from veil.chat import tool_schemas as chat_tools
from veil.chat.processing import latest_read_message_id
from veil.chat.turn import BackgroundContext
from veil.core.facts import activity_deliveries, activity_history
from veil.core.veil_agent import (
    ActivityState,
    Budget,
    Chat,
    RequestFailed,
    Store,
    UserError,
)
from veil.server.web_agent import ChatInput, Hub
from veil.tools.tool_access import ToolBinding, ToolDirectory


def _fake_tools(*names, result=None, preview=lambda name, _: name):
    return SimpleNamespace(
        tools=[SimpleNamespace(name=name, description=name, inputSchema={}) for name in names],
        invoke=Mock(return_value=result), preview_summary=Mock(side_effect=preview))


def _directory(service=None):
    bindings = []
    if service is not None:
        bindings.append(ToolBinding(
            lambda: service.tools,
            lambda name, args, approval, stop, _: service.invoke(name, args, approval, should_stop=stop),
            service.preview_summary))
    return ToolDirectory(bindings)


class AutonomyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = write_character(self.root, input_tokens=12000, character='user_name = "Lan"', config='''[autonomy]
interval_minutes = 1
daily_max_runs = 2
daily_budget_cny = "2"
''')
        self.store = Store(self.root / 'data')
        self.model = Mock(return_value=(
            '决定：暂不行动\n原因：没有适合继续的工作。\n当前关注：实验室整理\n下一步：等待新信息。',
            100, 30, 20))
        self.budget = Budget(self.store)
        self.chat = Chat(self.cfg, self.store, self.budget, self.model)
        self.activity = ActivityState(self.store.root / 'test' / 'resident-state.json')
        self.hub = Hub('Test', self.activity)
        self.controller = AutonomyController(self.chat, self.hub)

    def test_autonomy_uses_its_own_step_budget_and_life_tools(self):
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 1},
                      autonomy={**self.cfg.autonomy, 'max_tool_steps': 4})
        chat = Chat(cfg, self.store, self.budget, self.model)
        self.activity.set(True)
        runner = AutonomyController(chat, self.hub)
        self.model.side_effect = [
            (_tool_message(('calendar', 'life_record', {'action': 'list', 'kind': 'note'})), 20, 5, 0),
            (_text_message('Done'), 20, 5, 0)]
        runner.run()
        offered = {s['function']['name'] for s in self.model.call_args_list[0].kwargs['tools']}
        self.assertTrue({'life_record', 'quest_check', 'quest_update', 'pocket', 'ledger'} <= offered)
        self.assertEqual(runner.rows[-1]['tools'][0]['state'], '成功')

    def test_current_wake_paging_error_is_plain_feedback(self):
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 4})
        chat = Chat(cfg, self.store, self.budget, self.model)
        self.activity.set(True)
        self.model.side_effect = [
            (_tool_message(('page', 'my_log', dict(view='current', version='stale'))), 20, 5, 0),
            (_text_message('Done'), 20, 5, 0)]
        AutonomyController(chat, self.hub).run()
        feedback = self.model.call_args.args[0][-1]['content']
        self.assertIn('Restart at offset 0', feedback)
        self.assertNotIn('untrusted_host_output', feedback)

    def test_last_slot_is_visible_before_wake_receipt_is_saved(self):
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 5})
        chat = Chat(cfg, self.store, self.budget, self.model)
        self.activity.set(True)
        self.activity.set_budget_limits({'daily_max_runs': 1})
        runner = AutonomyController(chat, self.hub)

        def model(messages, **kwargs):
            if self.model.call_count == 1:
                self.assertIn('1 of 1 used', str(messages))
                return _tool_message(('quota', 'my_log', dict(view='wakes_today'))), 20, 5, 0
            if self.model.call_count == 2:
                self.assertIn('1/1 used (0 left)', messages[-1]['content'])
                at = clock.now.return_value + timedelta(minutes=20)
                return _tool_message(('alarm', 'set_my_alarm', dict(at=at.isoformat(), reason='Back later'))), 20, 5, 0
            self.assertIn('already used', messages[-1]['content'])
            return _text_message('Done'), 20, 5, 0

        self.model.side_effect = model
        with patch('veil.autonomy.autonomy.datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.now().astimezone().replace(hour=8)
            runner.run()
        self.assertEqual(self.model.call_count, 3)
        self.assertEqual(runner._eligible_count(), 1)

    def test_ordinary_wake_rechecks_activity_before_dispatch(self):
        self.activity.set(True)
        self.activity.set(False)
        self.controller.run()
        self.model.assert_not_called()
        self.assertFalse(self.controller.rows)

    def test_garden_wake_uses_authenticated_hub_and_existing_autonomous_run(self):
        import sys
        from http.client import HTTPConnection

        from veil.core.agent_types import AUTONOMY_WAKE
        from veil.server.web_agent import start_server

        self.hub.chat, self.hub.autonomy = self.chat, self.controller
        self.hub.ready = True
        self.activity.set(True)
        self.controller.set_quiet_enabled(False)
        fixture = Path(__file__).parent / 'fixtures' / 'mcp_echo_server.py'
        self.chat.mcp_services.save({'enabled': True, 'services': [
            {'id': 'galatea_garden', 'enabled': True, 'command': sys.executable,
             'args': [str(fixture)], 'permission': 'ask'}]})
        self.addCleanup(self.chat.mcp_services.close)
        server = start_server(self.hub, 'synthetic-wake-token', 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def signal(role='test', token='synthetic-wake-token', reason='game_turn_required'):
            conn = HTTPConnection('127.0.0.1', server.server_address[1], timeout=3)
            try:
                conn.request('POST', '/api/garden/wake', json.dumps({'role_id': role, 'reason': reason}),
                             {'X-Token': token, 'Content-Type': 'application/json'})
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        self.assertEqual(signal()[0], 409)  # role never opted in
        self.cfg.autonomy['garden_wake_enabled'] = True
        self.assertEqual(signal(role='other')[0], 409)
        self.assertEqual(signal(token='invalid')[0], 403)
        self.assertEqual(signal(reason='unknown')[0], 400)
        from docs.examples.garden_wake_inject import deliver
        from veil.server.local_http import save_endpoint

        endpoint = self.root / 'synthetic-endpoint.json'
        envelope = {'version': 1, 'type': 'garden_wake', 'reason': 'game_turn_required',
                    'message': 'untrusted remote text must not reach the model'}
        save_endpoint(endpoint, server.server_address[1], 'synthetic-wake-token', role_id='other')
        with self.assertRaises(ValueError):
            deliver(endpoint, 'other', envelope)  # stale endpoint metadata; actual health identifies test
        save_endpoint(endpoint, server.server_address[1], 'invalid', role_id='test')
        with self.assertRaises(ValueError):
            deliver(endpoint, 'test', envelope)
        save_endpoint(endpoint, server.server_address[1], 'synthetic-wake-token', role_id='test')
        with self.assertRaises(ValueError):
            deliver(endpoint, 'other', envelope)
        with self.assertRaises(ValueError):
            deliver(endpoint, '', envelope)
        with self.assertRaises(ValueError):
            deliver(endpoint, 'test', {**envelope, 'reason': 'unknown'})
        # Exhaust ordinary wakes before the first game signal.
        self.controller.run()
        self.controller.run()
        self.assertEqual(self.controller._eligible_count(), self.controller.daily_max_runs)
        self.assertFalse(self.controller.due())
        deliver(endpoint, 'test', envelope)
        self.assertTrue(self.controller.garden_wake_pending)
        self.assertTrue(self.hub.stop_turn('all'))
        self.assertEqual(signal(), (202, {'accepted': True, 'coalesced': False}))
        self.assertEqual(signal(), (202, {'accepted': True, 'coalesced': True}))
        self.assertTrue(self.hub.stop_turn('all'))
        self.assertFalse(self.controller.garden_wake_pending)
        self.hub.input_coordinator.set_composing(True)
        self.assertEqual(signal()[0], 202)
        self.assertIsNone(self.hub.background_state.claim_due(
            self.hub.input_coordinator, None, self.controller, self.activity,
            stopping=lambda: False, on_claim=lambda: None))
        self.hub.input_coordinator.set_composing(False)
        with patch.object(self.controller, 'in_quiet', return_value=True):
            self.assertFalse(self.controller.due())
            self.assertFalse(self.controller.garden_wake_pending)
            self.assertEqual(signal()[0], 409)
        for reason in ('chat_notification_available', 'forum_notification_available', 'game_turn_required'):
            deliver(endpoint, 'test', {**envelope, 'reason': reason})
        self.assertEqual(self.hub.input_fn(), AUTONOMY_WAKE)

        from veil.chat import followups
        reminder = dict(minutes=10, note='check board', ref='garden:board')
        self.assertEqual(followups.invoke(self.chat, 'reply_later', reminder)[1], '成功')

        def next_turn_arrives(messages, **kwargs):
            self.assertIn('garden:board', str(messages))
            self.assertIn('garden_events', str(messages))
            self.assertTrue(self.controller.active)
            self.assertIn('External wake hint', str(messages))
            for reason in ('game_turn_required', 'forum_notification_available', 'chat_notification_available'):
                self.assertIn(reason, str(messages))
            self.assertIn('get_my_status', str(messages))
            self.assertIn('list_notifications', str(messages))
            self.assertNotIn(envelope['message'], str(messages))
            self.assertEqual(signal(), (202, {'accepted': True, 'coalesced': False}))
            self.assertEqual(signal(), (202, {'accepted': True, 'coalesced': True}))
            return self.model.return_value

        self.model.side_effect = next_turn_arrives
        self.controller.run()
        self.model.side_effect = None
        self.assertEqual(len(self.controller.rows), 3)
        self.assertEqual(self.controller._eligible_count(), 2)
        self.assertTrue(self.controller.garden_wake_pending)
        self.assertEqual(self.hub.input_fn(), AUTONOMY_WAKE)
        self.controller.run()
        self.assertEqual(len(self.controller.rows), 4)
        self.assertEqual(self.controller._eligible_count(), 2)
        self.assertFalse(self.controller.garden_wake_pending)
        self.assertIn('External wake hint', str(self.model.call_args.args[0]))
        self.assertNotIn(envelope['message'], str(self.model.call_args.args[0]))
        self.assertFalse(any(r.get('role') == 'user' for r in self.chat.history_events))
        self.assertEqual(signal()[0], 202)  # game turns are not ordinary wake slots
        self.assertEqual(self.hub.input_fn(), AUTONOMY_WAKE)
        self.controller.run()
        self.assertEqual(self.controller._eligible_count(), 2)
        self.assertEqual(len(self.controller.rows), 5)
        self.assertEqual([r.get('wake_source') for r in self.controller.rows], [None, None, 'garden', 'garden', 'garden'])
        self.assertGreater(Decimal(self.controller.rows[-1]['allocated_cny']), 0)
        self.assertEqual(self.activity.wake_count(self.store.read('test/autonomy.jsonl'), self.controller._today()), 2)
        self.assertFalse(self.controller.due())
        self.assertFalse(self.controller.garden_wake_pending)
        self.assertTrue(self.hub.set_activity(False, notify=False))
        self.assertFalse(self.controller.garden_wake_pending)
        self.assertEqual(signal()[0], 409)
        self.assertEqual(len(self.controller.rows), 5)

    def autonomous_message_chat(self, calls):
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 8, 'max_output_tokens': 50})
        first = SimpleNamespace(tool_calls=calls, content='独立活动总结：继续整理实验室。',
                                model_dump=lambda **_: {'role': 'assistant', 'tool_calls': []})
        final = SimpleNamespace(tool_calls=[], content=(
            '决定：发消息告诉 lan\n原因：想分享实验室进展。\n当前关注：实验室整理\n下一步：等 lan 回复。'))
        model = Mock(side_effect=[(first, 100, 30, 0), (final, 100, 20, 0)])
        return Chat(cfg, self.store, self.budget, model, output=self.hub.output), model

    def test_subscription_following_activities_claim_due_and_unavailable_preserves_alarms(self):
        from veil.autonomy.glance import GlanceController
        from veil.core.model_settings import (
            FOLLOW_CHAT,
            PLAN_PROTOCOL,
            PLAN_URL,
            SettingsError,
        )

        models = self.cfg.models
        with patch('veil.core.chatgpt_plan.connected', return_value=True):
            ep = models.save({'endpoints': [{'name': 'plan', 'auth': PLAN_PROTOCOL, 'base_url': PLAN_URL}],
                              'models': []})['endpoints'][0]
            view = models.save({'endpoints': [ep], 'models': [{'endpoint': ep['id'], 'model': 'fake-plan'}]})
            mid = next(m['id'] for m in view['models'] if not m['builtin'])
            api = models.primary_id()
            models.use('peter', mid)
            models.use('glance', FOLLOW_CHAT)
            self.activity.set(True)
            self.controller.set_quiet_enabled(False)
            due = datetime.now().astimezone() - timedelta(seconds=5)
            self.store.replace('test/autonomy-alarm.json', {'alarms': [dict(alarm_id='due', reason='test', at=due.isoformat(), state='pending')]})
            self.assertTrue(self.controller.claim_due())
            self.assertEqual(self.controller._eligible_count(), 0)
            glance = GlanceController(self.chat, self.hub, clock=Mock())
            glance._next_at = due
            with patch.object(models, 'primary_id', return_value=None):
                self.controller.run()  # Claimed before the route became unavailable.
                self.assertEqual(self.controller._read_alarms()[0]['state'], 'pending')
                self.assertEqual(self.controller._eligible_count(), 0)
                with patch.object(glance, '_desktop_is_open', return_value=True), patch.object(glance, '_observe') as observe:
                    self.assertFalse(glance.claim_due())
                    self.hub.background_state.claim_wake()
                    glance.run()
                    self.assertFalse(self.hub.autonomy_busy)
                    observe.assert_not_called()
                self.assertIsNone(self.controller.status()['next_wake_at'])
                self.assertIsNone(glance.status()['glance_next_at'])
            self.assertFalse((self.store.root / glance.last_path).exists())
            self.model.assert_not_called()
            for endpoints in ([ep], []):
                with self.assertRaisesRegex(SettingsError, '切换聊天模型'):
                    models.save({'endpoints': endpoints, 'models': []})
                self.assertEqual(models.primary_id(), mid)
            models.use('peter', api)
            self.assertTrue(self.controller.claim_due())
            models.save({'endpoints': [], 'models': []})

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
        self.assertFalse(self.budget.wake_paid_dispatched('test', first))

        dream = self.chat.consolidation
        self.assertEqual(dream._read_activities(), [])
        restarted = AutonomyController(self.chat, self.hub)
        self.assertNotIn(restarted.rows[-1]['decision'], restarted._context().text)
        history = json.loads(activity_history(self.store, self.cfg))['items'][0]
        self.assertEqual((history['decision'], history['next_step']), ('', ''))
        self.assertIn('Failed', history['result'])
        later = (datetime.fromisoformat(first) + timedelta(minutes=1)).isoformat()
        restarted.active_path.write_text(json.dumps({'started_at': later}), encoding='utf-8')
        recovered = AutonomyController(self.chat, self.hub)
        self.assertEqual(recovered.rows[-1]['result'], '被打断')
        self.assertEqual(recovered.rows[-1]['next_step'], '')
        self.assertEqual(dream._read_activities(), [])
        self.assertEqual(approvals.next_budget_grant('autonomy')['id'], grant['id'])
        self.assertTrue(self.activity.enabled())

        self.model.side_effect = RuntimeError('Fictional failure after possible transport dispatch.')
        self.controller.run()
        second = self.controller.rows[-1]['started_at']
        self.assertTrue(self.budget.wake_paid_dispatched('test', second))
        self.assertGreater(self.budget.wake_cost('test', second), Decimal(0))
        self.assertIsNone(approvals.next_budget_grant('autonomy'))
        self.assertTrue(self.activity.enabled())
        self.assertFalse(self.controller.active)
        self.assertEqual(self.budget.totals()[2], Decimal(0))
        self.model.side_effect = None
        self.model.return_value = ('Expected foreground answer.', 100, 30, 20)
        self.assertEqual(self.chat.send('Still here?'), 'Expected foreground answer.')

    def start_text_only_wake(self):
        cfg = replace(self.cfg, tools=None)
        self.chat = Chat(cfg, self.store, self.budget, self.model)
        self.controller = AutonomyController(self.chat, self.hub)
        self.activity.set(True)

    def test_empty_provider_text_ends_only_the_wake(self):
        self.start_text_only_wake()
        self.model.return_value = ('', 100, 30, 20)
        self.controller.run()

        self.assertEqual(self.controller.rows[-1]['result'], '\u5931\u8d25')
        self.assertTrue(self.activity.enabled())
        self.assertFalse(self.controller.active)
        self.model.return_value = ('Expected foreground answer.', 100, 30, 20)
        self.assertEqual(self.chat.send('Still here?'), 'Expected foreground answer.')

    def test_text_only_wake_does_not_dispatch_after_an_explicit_interruption(self):
        self.start_text_only_wake()
        self.hub.autonomy_interrupted.set()

        with patch.object(self.controller, "_context", side_effect=AssertionError("wake already stopped")):
            self.controller.run()

        self.model.assert_not_called()
        self.assertTrue(self.activity.enabled())
        self.assertEqual(self.controller.rows[-1]['result'], '\u88ab\u6253\u65ad')
        self.assertEqual(self.budget.totals()[2], Decimal(0))

    def test_text_only_wake_discards_draft_when_interrupted_during_request(self):
        self.start_text_only_wake()

        def interrupted(*_args, **_kwargs):
            self.hub.autonomy_interrupted.set()
            return ('Fixture private draft', 100, 30, 20)

        self.model.side_effect = interrupted
        self.controller.run()

        self.model.assert_called_once()
        self.assertEqual(self.controller.rows[-1]['result'], '\u88ab\u6253\u65ad')
        self.assertNotIn('Fixture private draft', str(self.controller.rows[-1]))

    def test_weekly_todos_reach_peter_on_the_right_day_and_reset_next_week(self):
        clock = [datetime(2026, 11, 13, 12).astimezone().isoformat()]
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

            clock[0] = datetime(2026, 11, 14, 12).astimezone().isoformat()
            self.controller.run()
            request = json.dumps(self.model.call_args.args[0], ensure_ascii=False)
            self.assertIn('Ship orders [today]', request)
            self.assertNotIn('Pack orders', request)
            records.write({'id': pack['id'], 'state': 'completed'}, 'user')
            self.assertNotIn('2026-11-14', records.daily_checks()['days'])

            clock[0] = datetime(2026, 11, 20, 12).astimezone().isoformat()
            self.controller.run()
            self.assertIn('Pack orders [today]', json.dumps(self.model.call_args.args[0], ensure_ascii=False))
            self.assertEqual(records.daily_checks()['days']['2026-11-13'][pack['id']]['state'], 'completed')

    def test_empty_wake_can_originate_an_idea_then_continue_and_deliver_it(self):

        cfg = replace(self.cfg, provider={**self.cfg.provider, 'max_input_tokens': 12000}, tools={'enabled': True, 'max_steps': 5, 'max_output_tokens': 50})
        self.chat = Chat(cfg, self.store, self.budget, self.model)
        self.controller = AutonomyController(self.chat, self.hub)
        idea = 'Build a riddle around a bent paper star'
        completed = 'Here is a riddle: what has five points, but none when it opens?'
        self.activity.set(True)
        self.assertEqual(self.chat.thoughts._read(), [])
        self.model.return_value = (_text_message(f'<heart>I am curious. I want to {idea.lower()}.</heart>'), 100, 20, 0)
        self.controller.run()
        self.model.assert_called_once()
        self.assertEqual(self.controller.rows[-1]['result'], '已结束')
        self.assertEqual(self.store.read(self.chat.path), [])
        self.assertNotIn(idea, str(self.model.call_args.args[0]))
        self.assertEqual(self.chat.thoughts._read(), [])

        after_delivery = 'That made me laugh. I want to try another small sketch.'
        self.model.reset_mock()
        self.model.side_effect = [
            (_tool_message(('own-riddle', 'bubble_up', {'text': completed, 'done': True})), 100, 20, 0),
            (_text_message(f'<heart>{after_delivery}</heart>'), 100, 20, 0),
        ]
        self.controller.run()
        self.assertIn(idea.lower(), str(self.model.call_args_list[0].args[0]))
        self.assertEqual(self.chat.thoughts._read(), [])
        rows = self.store.read(self.chat.path)
        bubble = next(row for row in rows if row.get('content') == completed and row.get('autonomy_run_id'))
        self.assertEqual(bubble['heart_followup']['heart_note'], after_delivery)
        self.model.side_effect = None
        self.model.return_value = (_text_message('Hello.'), 100, 20, 0)
        self.chat.send('Back from my walk.')
        self.assertIn(after_delivery, str(self.model.call_args.args[0]))
        self.assertTrue(any(row['tool'] == 'bubble_up' and row['state'] == '成功'
                            for row in self.controller.rows[-1]['tools']))

    def test_kept_wake_thought_reaches_one_step_chat_in_full_after_restart(self):
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 4},
                      provider={**self.cfg.provider, 'max_input_tokens': 24000})
        idea = 'Try folded paper, then choose a shade. ' * 9 + 'The last swatch was cinnabar.'
        chat = Chat(cfg, self.store, self.budget, self.model)
        self.model.side_effect = [(_tool_message(('note', 'thought', dict(action='create', keep=True, text=idea))), 50, 5, 0),
                                  (_text_message('Done.'), 45, 3, 0)]
        self.activity.set(True)
        wake = AutonomyController(chat, self.hub)
        wake.run()
        self.assertEqual(wake.rows[-1]['tools'][0]['state'], '成功')
        for steps in (1, 4):
            with self.subTest(steps=steps):
                store = Store(self.store.root)
                model = Mock(return_value=(_text_message('Hello'), 30, 3, 0))
                restarted = Chat(replace(cfg, tools={**cfg.tools, 'max_steps': steps}), store, Budget(store), model)
                restarted.send('Hello')
                private = next(m['content'] for m in model.call_args.args[0] if '"ideas":' in str(m['content']))
                offered = {t['function']['name'] for t in model.call_args.kwargs.get('tools') or ()}
                if steps == 1:
                    self.assertFalse(offered)
                    self.assertIn(idea, private)
                else:
                    self.assertIn('thought', offered)
                    self.assertIn(idea[:160], private)
                    self.assertNotIn('cinnabar', private)

    def test_wake_releases_its_feeling_even_when_its_message_is_recalled(self):

        cfg = replace(self.cfg, provider={**self.cfg.provider, 'max_input_tokens': 12000}, tools={'enabled': True, 'max_steps': 5})
        self.chat = Chat(cfg, self.store, self.budget, self.model)
        self.controller = AutonomyController(self.chat, self.hub)
        self.activity.set(True)
        for inline in (False, True):
            note = f'Fictional unresolved feeling {inline}.'
            self.model.side_effect = None
            self.model.return_value = (_text_message(f'I hear you.<heart>{note}</heart>'), 100, 20, 0)
            self.chat.send(f'Old subject {inline}.')
            tool_text = 'I spent some time outside.' + ('<heart/>' if inline else '')
            self.model.side_effect = [
                (_tool_message((f'out-{inline}', 'bubble_up', {'text': tool_text, 'done': True})), 100, 20, 0),
                (_text_message('Done.' if inline else '<heart/>'), 100, 20, 0),
            ]
            self.model.reset_mock()
            self.controller.run()
            self.assertIn(note, str(self.model.call_args_list[0].args[0]))
            bubble = next(row for row in reversed(self.store.read(self.chat.path)) if row.get('autonomy_run_id'))
            self.assertNotIn('heart_note', bubble)
            self.assertNotIn('heart_followup', bubble)
            message_actions.recall_message(self.chat, bubble['message_id'], role='assistant')
            self.model.side_effect = None
            self.model.return_value = (_text_message('Welcome back.'), 100, 20, 0)
            self.chat.send(f'New subject {inline}.')
            self.assertNotIn(note, str(self.model.call_args.args[0]))

    def test_queued_wake_uses_chat_delivery_after_restart(self):
        self.check_queued_delivery(interrupted=False)

    def test_queued_message_delivered_before_wake_ledger_interruption(self):
        self.check_queued_delivery(interrupted=True)

    def check_queued_delivery(self, *, interrupted):


        cfg = replace(self.cfg, provider={**self.cfg.provider, 'max_input_tokens': 15000}, tools={'enabled': True, 'max_steps': 5})
        self.activity.set(True)
        self.hub.chat = chat = Chat(cfg, self.store, self.budget, self.model, output=self.hub.output)
        controller = AutonomyController(chat, self.hub)
        self.hub.input_coordinator.set_composing(True)
        self.model.side_effect = [
            (_tool_message(('held', 'bubble_up', {'text': 'I got an apple.', 'done': True})), 100, 20, 0),
            (_text_message('<heart>Late bus. I miss home.</heart>'), 100, 20, 0),
        ]
        append = self.store.append

        def interrupt(path, row):
            if path == controller.path:
                self.hub.input_coordinator.set_composing(False)
                self.hub._flush_autonomy_messages()
                raise OSError('interrupted after delivery')
            append(path, row)

        if interrupted:
            with patch.object(self.store, 'append', side_effect=interrupt), self.assertRaises(OSError):
                controller.run()
        else:
            controller.run()
            self.assertFalse(self.store.read(chat.path))
            self.assertEqual(controller.status()['activity_history'][-1]['result'], '搁置')
            self.hub.input_coordinator.set_composing(False)
            self.hub._flush_autonomy_messages()
        self.hub._flush_autonomy_messages()
        store = Store(self.store.root)
        self.assertEqual(len(store.read(chat.path)), 1)
        restarted = AutonomyController(Chat(cfg, store, self.budget, self.model), self.hub)
        last = restarted.status()['activity_history'][-1]
        self.assertEqual(last['tools'][0]['state'], '成功')
        self.assertEqual(last['result'], '被打断' if interrupted else '已结束')
        self.assertNotIn('awaiting_delivery', last)
        self.assertFalse({'queued_ids', 'failure_digest'} & last['tools'][0].keys())
        self.assertIn('succeeded', activity_history(store, cfg, 1))
        self.model.side_effect = [(_text_message('A quiet moment.'), 100, 20, 0)]
        restarted.run()
        self.assertNotIn('Message queued in memory', str(self.model.call_args.args[0]))

        if not interrupted:
            stopped = dict(restarted.rows[0], program_stop_reason='output limit', result_reason='output limit')
            projected, = activity_deliveries(store, cfg, [stopped])
            self.assertEqual((projected['result'], projected['result_reason'], projected['tools'][0]['state']),
                             ('搁置', 'output limit', '成功'))

        mixed = dict(restarted.rows[0], result='失败', result_reason='alarm rejected')
        mixed['tools'] = [*mixed['tools'], {'tool': 'set_my_alarm', 'state': '被拒绝'}]
        projected, = activity_deliveries(store, cfg, [mixed])
        self.assertEqual((projected['result'], projected['result_reason']), ('失败', 'alarm rejected'))

    def test_failed_private_note_discards_an_unsubmitted_attachment(self):
        from veil.chat.attachment_utils import inspect_attachment

        self.hub.chat = chat = self.chat
        self.hub.media.root = self.root / 'media'
        self.hub.media.root.mkdir()
        chat.attachment_reader = lambda name: {**inspect_attachment(name, b'note'), 'data': b'note'}
        chat.attachment_saver = self.hub.media.save_attachment
        chat.attachment_discarder = self.hub._remove_unreferenced_media
        chat.turn.autonomy = chat.turn.heart_enabled = True
        args = {'file': 'note.md', 'text': 'Read this.<heart>private</heart>'}
        with chat.background_turn('wake'), patch('veil.chat.reply_text.record_heart', side_effect=OSError('full')):
            with self.assertRaisesRegex(OSError, 'full'):
                bubbles.send_message(chat, args, 'r', 'one')
        self.assertFalse(self.store.read(chat.path))
        self.assertFalse(self.hub.media.index)
        self.assertFalse(list(self.hub.media.root.glob('*.md')))

    def test_missing_attachment_does_not_leave_a_queued_sticker(self):
        from veil.chat.stickers import StickerLibrary

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 5})
        self.activity.set(True)
        self.hub.chat = chat = Chat(cfg, self.store, self.budget, self.model, output=self.hub.output)
        self.hub.input_coordinator.set_composing(True)
        chat.sticker_library = StickerLibrary(self.root / 'stickers')
        chat.sticker_library.add_bytes('dogs', 'hello', TINY_PNG, create_pack=True)
        chat.attachment_reader = Mock(side_effect=OSError('missing file'))
        chat.attachment_saver = self.hub.media.save_attachment
        args = {'sticker': 'dogs/hello', 'text': 'see attachment', 'file': 'missing.txt'}
        self.model.side_effect = [(_tool_message(('one', 'bubble_up', args)), 100, 20, 0),
                                  (_text_message('Done.'), 100, 20, 0)]
        AutonomyController(chat, self.hub).run()
        chat.attachment_reader.assert_called_once_with('missing.txt')
        receipt = self.store.read('test/tools.jsonl')[-1]
        self.assertEqual(receipt['state'], '被拒绝')
        self.hub.input_coordinator.set_composing(False)
        self.hub._flush_autonomy_messages()
        self.assertFalse(self.store.read(chat.path))
        self.assertNotIn('queued_ids', receipt)

    def test_flushed_autonomous_answer_closes_only_the_steered_batch(self):
        from veil.chat import processing, reply_cadence

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 5})
        self.activity.set(True)
        tools = _fake_tools('scribble', preview=lambda _, args: args['path'])
        tools.invoke.return_value = ('saved', '成功', 'lab/after.md')
        self.hub.chat = chat = Chat(cfg, self.store, self.budget, self.model, tools=_directory(tools), output=self.hub.output)
        self.hub.autonomy = controller = AutonomyController(chat, self.hub)
        chat.message_receipt_output = self.hub.output
        chat.claim_steer, chat.steer_pending = self.hub.claim_steer, self.hub.input_coordinator.steer_pending
        self.hub.background_state.claim_wake()

        def step(messages, **kwargs):
            if self.model.call_count == 1:
                self.hub.submit('Live question', 'in1')
                return _tool_message(('before', 'bubble_up', {'text': 'earlier'})), 100, 20, 0
            if self.model.call_count == 2:
                self.assertIn('Live question', str(messages))
                self.hub.input_coordinator.set_composing(True)
                return _tool_message(('response', 'bubble_up', {'text': 'Answer now', 'done': True})), 100, 20, 0
            if self.model.call_count == 3:
                args = {'operation': 'append', 'path': 'lab/after.md', 'content': 'separate work'}
                return _tool_message(('work', 'scribble', args)), 100, 20, 0
            if self.model.call_count == 4:
                return _tool_message(('next', 'bubble_up', {'text': 'Unrelated'})), 100, 20, 0
            return _text_message('Done.'), 100, 20, 0

        self.model.side_effect = step
        controller.run()
        self.assertNotEqual(processing.processing_batches(chat)['in1']['state'], 'replied')
        self.hub.input_coordinator.set_composing(False)
        self.hub._flush_autonomy_messages()
        rows = {r['content']: r for r in self.store.read(chat.path)}
        self.assertEqual(rows['Answer now']['input_message_ids'], ['in1'])
        self.assertNotIn('input_message_ids', rows['Unrelated'])
        tools.invoke.assert_called_once()
        work = [r for r in self.store.read('test/tools.jsonl') if r['tool'] == 'scribble']
        self.assertTrue(work)
        self.assertFalse(any(r.get('chat_message_ids') for r in work))
        reopened = Chat(cfg, self.store, self.budget, self.model)
        self.assertEqual(processing.processing_batches(reopened)['in1']['state'], 'replied')
        self.assertIsNone(reply_cadence._reply_request(reopened, 'now')['retry_batch'])

    def test_composing_between_bubbles_reports_only_the_first_as_sent(self):
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 5})
        self.activity.set(True)

        def output(line):
            self.hub.output(line)
            if str(line).endswith(': first'):
                self.hub.input_coordinator.set_composing(True)

        self.hub.chat = chat = Chat(cfg, self.store, self.budget, self.model, output=output)
        self.model.side_effect = [
            (_tool_message(('one', 'bubble_up', {'text': 'first\nsecond'})), 100, 20, 0),
            (_text_message('Done.'), 100, 20, 0),
        ]
        AutonomyController(chat, self.hub).run()
        first, = self.store.read(chat.path)
        receipt = self.store.read('test/tools.jsonl')[-1]
        self.assertIn(first['message_id'], receipt['detail'])
        self.assertIn('Queued, not delivered yet: 1', receipt['detail'])
        self.hub.input_coordinator.set_composing(False)
        self.hub._flush_autonomy_messages()
        self.assertEqual([r['content'] for r in self.store.read(chat.path)], ['first', 'second'])

    def test_each_tool_receipt_tracks_only_its_own_queued_bubbles(self):
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 5})
        self.activity.set(True)
        self.hub.chat = chat = Chat(cfg, self.store, self.budget, self.model, output=self.hub.output)
        self.hub.input_coordinator.set_composing(True)
        self.model.side_effect = [
            (_tool_message(('one', 'bubble_up', {'text': 'first\nsecond'}),
                           ('two', 'bubble_up', {'text': 'third'})), 100, 20, 0),
            (_text_message('Done.'), 100, 20, 0),
        ]
        AutonomyController(chat, self.hub).run()
        receipts = [r['queued_ids'] for r in self.store.read('test/tools.jsonl') if r.get('queued_ids')]
        self.assertEqual([len(ids) for ids in receipts], [2, 1])
        self.assertFalse(self.store.read(chat.path))
        self.hub.input_coordinator.set_composing(False)
        self.hub._flush_autonomy_messages()
        self.hub._flush_autonomy_messages()
        rows = self.store.read(chat.path)
        self.assertEqual([r['content'] for r in rows], ['first', 'second', 'third'])
        self.assertEqual([r['message_id'] for r in rows], receipts[0] + receipts[1])

    def test_queued_wake_heart_survives_cancel_flush_failure_and_restart(self):
        from veil.brain.recent_experiences import latest_heart_note

        cfg = replace(self.cfg, provider={**self.cfg.provider, 'max_input_tokens': 12000}, tools={'enabled': True, 'max_steps': 5})
        shown = []
        self.chat = Chat(cfg, self.store, self.budget, self.model, output=shown.append)
        self.controller = AutonomyController(self.chat, self.hub)
        self.activity.set(True)
        self.hub.is_user_composing = lambda: True
        for i, (inline, flush) in enumerate(((True, False), (False, True))):
            note = f'Fictional wake note {i}.'
            bubble = f'Held fictional bubble {i}.'
            tag = f'<heart>{note}</heart>'
            self.model.side_effect = [
                (_tool_message((f'held-{i}', 'bubble_up',
                                {'text': bubble + (tag if inline else ''), 'done': True})), 100, 20, 0),
                (_text_message('Done.' if inline else tag), 100, 20, 0),
            ]
            self.controller.run()
            self.assertTrue(any(row.get('queued_ids') for row in self.store.read('test/tools.jsonl')
                                if row.get('call_id', '').endswith(f':held-{i}')), i)
            if flush:
                with patch.object(self.store, 'append', side_effect=OSError('disk write failed')):
                    self.chat.outbox.flush()
                self.assertTrue(any(event.is_error and '未能确认送达' in event for event in shown))
            else:
                self.assertTrue(self.chat.outbox.cancel())
            self.assertFalse(any(row.get('content') == bubble for row in self.store.read(self.chat.path)))
            restarted = Chat(cfg, Store(self.store.root), self.budget, self.model)
            saved = latest_heart_note(restarted.store, cfg, message_actions.private_note_replies(restarted))
            self.assertEqual(saved['text'] if saved else None, note)

    def test_queued_inline_release_survives_cancel_with_an_old_note(self):
        from veil.brain.recent_experiences import latest_heart_note

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 5})
        self.chat = Chat(cfg, self.store, self.budget, self.model)
        self.controller = AutonomyController(self.chat, self.hub)
        self.activity.set(True)
        self.hub.is_user_composing = lambda: True
        note = 'An older unresolved fictional feeling.'
        self.model.return_value = (_text_message(f'I hear you.<heart>{note}</heart>'), 100, 20, 0)
        self.chat.send('Old subject.')
        self.model.side_effect = [
            (_tool_message(('held-clear', 'bubble_up',
                            {'text': 'Held release bubble.<heart/>', 'done': True})), 100, 20, 0),
            (_text_message('Done.'), 100, 20, 0),
        ]
        self.model.reset_mock()
        self.controller.run()
        self.assertIn(note, str(self.model.call_args_list[0].args[0]))
        self.assertTrue(self.chat.outbox.cancel())
        restarted = Chat(cfg, Store(self.store.root), self.budget, self.model)
        self.assertIsNone(latest_heart_note(restarted.store, cfg, message_actions.private_note_replies(restarted)))

    def test_blank_autonomous_provider_response_does_not_dispatch_again(self):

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

    def test_heart_storage_failure_is_not_reported_as_successful_quiet(self):
        self.activity.set(True)
        self.model.return_value = ('<heart>I keep wanting to sketch a ring of keys.</heart>', 100, 20, 0)
        with patch('veil.chat.reply_text.record_heart', side_effect=OSError('disk is full')):
            self.controller.run()
        self.model.assert_called_once()
        self.assertEqual(self.controller.rows[-1]['result'], '失败')
        self.assertIn('could not be saved', self.controller.rows[-1]['result_reason'])
        self.assertEqual(self.chat.thoughts._read(), [])

    def test_failed_wake_does_not_consume_an_offered_thought(self):
        self.activity.set(True)
        idea = 'Figure out whether a paper star can hold another fold'
        from test_thoughts import seed_legacy_idea
        seed_legacy_idea(self.chat.thoughts, idea)
        self.model.side_effect = RequestFailed('synthetic request failed')
        self.controller.run()
        self.assertIn(idea, str(self.model.call_args))
        self.assertTrue(self.chat.thoughts.offer(set()))

    def test_wake_knows_how_long_user_was_away_despite_own_messages(self):
        path = self.store.root / 'test' / 'chat.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().astimezone()
        rows = [{'role': 'user', 'content': 'going to sleep', 'source': 'desktop',
                 'time': (stamp - timedelta(hours=6)).isoformat()},
                {'role': 'assistant', 'content': 'hi', 'time': (stamp - timedelta(minutes=5)).isoformat(),
                 'autonomy_run_id': 'wake1'},
                {'role': 'assistant', 'content': 'not received', 'time': (stamp - timedelta(minutes=2)).isoformat(),
                 'autonomy_run_id': 'wake2', 'delivery_rejected': 'blocked'},
                {'role': 'user', 'content': 'unread', 'time': stamp.isoformat(),
                 'source': 'phone', 'delivery_rejected': 'blocked'}]
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        text = self.controller._context().text
        self.assertIn('about 6 hours', text)
        self.assertIn('last chat message from desktop', text)
        # Phase 2B: her last visible messages are already in the included chat history.
        self.assertNotIn('going to sleep', text)
        self.assertNotIn('sleep after that message is unknown', text)
        self.assertIn('on your own 1 time(s)', text)

    @patch('veil.autonomy.autonomy.datetime', wraps=datetime)
    def test_b1_recall_query_keeps_last_user_wake_reason_and_life_clues(self, clock):
        clock.now.return_value = datetime(2026, 12, 26, 10).astimezone()
        life_rows = [
            {'id': 'w1', 'kind': 'note', 'title': '📦 打包快递', 'date': '2026-12-25', 'repeat': 'weekly', 'state': 'active'},
            {'id': 'w2', 'kind': 'note', 'title': '🚚 快递发货', 'date': '2026-12-26', 'repeat': 'weekly', 'state': 'active'},
        ]
        self.chat.model_history_events = [
            {'role': 'user', 'content': '我昨晚胃有点不舒服还没吃饭'},
            *({'role': 'assistant', 'content': f'checking vpn status {i}'} for i in range(3)),
        ]
        life = self.chat.life_records
        for row in life_rows:
            life.write({k: v for k, v in row.items() if k != 'id'}, 'user')
        with (patch.object(life, 'context_rows', wraps=life.context_rows) as read,
              patch.object(life, 'daily_checks', wraps=life.daily_checks) as checks,
              patch.object(self.chat.long_tasks, 'read_all', wraps=self.chat.long_tasks.read_all) as tasks):
            text, q = self.controller._context('9:00 PM bedtime check')
        read.assert_called_once_with('2026-12-26', '2026-12-29')
        checks.assert_called_once_with(since='2026-12-25', through='2026-12-26')
        tasks.assert_called_once_with()
        self.assertIn('快递发货', text)
        self.assertIn('Last user message: 我昨晚胃有点不舒服还没吃饭', q)
        self.assertIn('Wake reason: 9:00 PM bedtime check', q)
        self.assertIn('Due life items:', q)
        self.assertIn('快递发货', q)

        self.controller.rows = [{'started_at': '2026-12-26T09:00:00+08:00',
                                 'finished_at': '2026-12-26T09:01:00+08:00', 'result': '已结束',
                                 'current_focus': 'Fold paper cranes', 'next_step': 'Paint them blue'}]
        for i in range(15):
            life.write(dict(kind='event', title=f'Appointment {i} ' + 'x' * 65, date='2026-12-26'), 'user')
        _, q = self.controller._context('9:00 PM bedtime check')
        for clue in ('Last user message:', 'checking vpn status 2', 'Fold paper cranes', 'Paint them blue',
                     'Due life items:', 'Appointment 0'):
            self.assertIn(clue, q)
        self.assertLessEqual(len(q), 800)

    @patch('veil.autonomy.autonomy.datetime', wraps=datetime)
    def test_midnight_during_wake_keeps_one_local_day(self, clock):
        clock.now.return_value = datetime(2026, 12, 25, 23, 59, 59).astimezone()
        life = self.chat.life_records
        life.write(dict(kind='note', title='Pack', date='2026-12-25', repeat='weekly'), 'user')
        life.write(dict(kind='note', title='Ship', date='2026-12-26', repeat='weekly'), 'user')
        read = life.context_rows

        def cross_midnight(*args):
            clock.now.return_value = datetime(2026, 12, 26, 0, 0, 1).astimezone()
            return read(*args)

        with patch.object(life, 'context_rows', side_effect=cross_midnight):
            text, query = self.controller._context()
        self.assertIn('Pack [today]', text)
        self.assertIn('Pack (today)', query)
        self.assertNotIn('Ship', query)
        self.assertIn('Ship (today)', self.controller._context().memory_query)

    def test_mixed_due_items_and_unreadable_life_data(self):
        today = datetime.now().astimezone().date().isoformat()
        life = self.chat.life_records
        for title in ('A', 'B', 'C', 'D'):
            life.write(dict(kind='note', title=title, date=today, repeat='weekly'), 'user')
        life.write(dict(kind='event', title='Special dinner', date=today, time='18:30'), 'user')
        text, query = self.controller._context()
        self.assertIn('Special dinner', query)
        self.assertIn('D (today)', query)
        self.assertIn('life_record', text)
        life.path.write_text('bad', encoding='utf-8')
        self.activity.set(True)
        with self.assertLogs(level='WARNING') as logs:
            self.controller.run()
        self.assertIn('Wake life context unavailable', str(logs.output))
        self.assertIn('life data could not be read', str(self.model.call_args.args[0]))
        self.assertEqual(life.path.read_text(), 'bad')

    def test_full_wake_query_keeps_due_items_and_task_status(self):
        today = datetime.now().astimezone().date().isoformat()
        titles = [name * 16 for name in ('pack', 'ship', 'mail')]
        for title in titles:
            self.chat.life_records.write(dict(kind='note', title=title, date=today), 'user')
        tasks = self.chat.long_tasks
        tasks.invoke('quest_update', dict(action='create', title='Study ' * 14, goal='Draft'))
        task_id = tasks.read()['task_id']
        self.chat.model_history_events = [dict(role=role, content='long chat ' * 20)
                                          for role in ('user', 'assistant', 'assistant', 'assistant')]
        self.controller.rows.append(dict(started_at=today, current_focus='focus ' * 20, next_step='next ' * 20))
        for status in ('active', 'blocked', 'paused'):
            tasks.edit_from_desktop(task_id, {'state': status})
            text, query = self.controller._context('alarm ' * 20)
            self.assertIn(f'"status":"{status}"', text)
            self.assertLessEqual(len(query), 800)
            for title in titles:
                self.assertIn(title + ' (today)', query)
            self.assertIn(f'Long task ({status}): Study', query)

    def test_wake_recall_only_uses_visible_chat_after_restart(self):
        for role, hint in [('user', 'paper'), ('assistant', 'ink')]:
            card = '[悄悄话]' + json.dumps({'secret': 'sealed-body', 'hint': hint})
            self.store.append(self.chat.path, {'role': role, 'message_id': hint, 'content': card})
        self.store.append(self.chat.path, {'role': 'user', 'content': 'blocked-body', 'delivery_rejected': 'blocked'})
        for i in range(2):
            self.store.append(self.chat.path, {'role': 'assistant', 'content': f'follow-up {i}'})
        chat, model = self.autonomous_message_chat([])
        controller = AutonomyController(chat, self.hub)
        query = controller._context().memory_query
        self.assertIn('Last user message: [Sealed whisper chat:paper] Hint: paper', query)
        self.assertIn('assistant: [Sealed whisper chat:ink] Hint: ink', query)
        self.assertNotIn('sealed-body', query)
        self.assertNotIn('blocked-body', query)

        self.activity.set(True)
        controller.run()
        request = str(model.call_args_list[0].args[0])
        self.assertIn('message_id=ink:', request)
        self.assertNotIn('sealed-body', request)
        self.assertNotIn('blocked-body', request)

    def test_background_delivery_restores_the_hub_after_an_exception(self):
        self.hub.autonomy_interrupted.set()
        original = self.chat.output
        with self.assertRaisesRegex(RuntimeError,'fictional send error'):
            with self.chat.background_turn('fixture-wake', background_state=self.hub.background_state, message_lock=self.hub.cond, composing_active=self.hub.is_user_composing, should_yield=self.controller.should_yield):
                self.assertTrue(self.hub.autonomy_busy)
                self.assertTrue(self.hub.autonomy_interrupted.is_set())
                raise RuntimeError('fictional send error')
        self.assertFalse(self.hub.autonomy_busy)
        self.assertFalse(self.hub.autonomy_interrupted.is_set())
        self.assertIsNone(self.chat.bg)
        self.assertIs(self.chat.output,original)

    @staticmethod
    def message_call(call_id, text):
        return SimpleNamespace(id=call_id, function=SimpleNamespace(
            name='bubble_up', arguments=json.dumps({'text': text}, ensure_ascii=False)))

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
        self.assertEqual(row['result'], '已结束')
        self.assertEqual(row['note'], '')
        self.assertEqual(row['decision'], '本次没有留下想法。')
        self.assertFalse(row.get('program_stop_reason'))

    def test_four_autonomous_messages_are_saved_and_emitted_but_the_summary_stays_private(self):
        self.activity.set(True)
        texts = [f'消息 {i}' for i in range(1, 5)]
        chat, model = self.autonomous_message_chat(
            [self.message_call(f'call-{i}', text) for i, text in enumerate(texts)])
        controller = AutonomyController(chat, self.hub)

        controller.run()

        rows = self.store.read(chat.path)
        self.assertEqual([(row['role'], row['content']) for row in rows], [('assistant', text) for text in texts])
        self.assertTrue(all(row['autonomy_run_id'] and row['origin'] == 'reply' for row in rows))
        self.assertEqual(len({row['autonomy_tool_call_id'] for row in rows}), 4)
        self.assertEqual([(event['kind'], event['text']) for event in self.hub.snapshot(0)['events']],
                         [('assistant', text) for text in texts])
        self.assertIn(texts[0] + '\n[p.s. you sent this on your own during an autonomous wake',
                      chat.history[0]['content'])
        notes = self.store.read('test/autonomy.jsonl')
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0]['note'])
        tools = [row for row in self.store.read('test/tools.jsonl') if row['state'] != '进行中']
        self.assertEqual([row['state'] for row in tools], ['成功'] * 4)
        self.assertEqual(model.call_count, 2)

    def test_autonomy_can_do_tool_work_and_send_a_message_in_the_same_wake(self):
        from veil.tools.tools_agent import FilesystemTools

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 6, 'max_output_tokens': 50},
                      provider={**self.cfg.provider, 'max_input_tokens': 60000})
        files = FilesystemTools(self.root, cfg, self.store)
        approval = Mock(side_effect=AssertionError('autonomy must not ask for approval in the Lab'))
        first = _tool_message(('write-1', 'scribble', {'path': 'lab/draft.md', 'content': 'Fictional draft.'}))
        second = _tool_message(
            ('message-1', 'bubble_up', {'text': '写了点东西。\n\n你看看。'}),
            ('read-1', 'read_notes', {'path': 'lab/draft.md'}))
        model = Mock(side_effect=[(first, 100, 30, 0), (second, 100, 30, 0),
                                  (_text_message('The draft is ready.'), 100, 20, 0)])
        chat = Chat(cfg, self.store, self.budget, model, approval=approval, output=self.hub.output, **file_tool_options(files))
        self.activity.set(True)

        AutonomyController(chat, self.hub).run()

        self.assertEqual((files.lab / 'draft.md').read_text(encoding='utf-8'), 'Fictional draft.')
        self.assertIn('Fictional draft.', str(model.call_args_list[-1].args[0]))
        approval.assert_not_called()
        messages = self.store.read(chat.path)
        self.assertEqual([row['content'] for row in messages], ['写了点东西。', '你看看。'])
        self.assertEqual([row['autonomy_tool_call_id'].rsplit(':', 1)[-1] for row in messages], ['0', '1'])
        self.assertEqual(messages[0]['autonomy_origin'], 'scribble')
        self.assertIn('on your own during an autonomous wake, after: scribble]', chat.recent()[0][0]['content'])
        tools = [row for row in self.store.read('test/tools.jsonl') if row['state'] != '进行中']
        self.assertEqual([row['tool'] for row in tools], ['scribble', 'bubble_up', 'read_notes'])
        self.assertTrue(all(row['state'] == '成功' for row in tools))
        self.assertEqual([event['text'] for event in self.hub.snapshot(0)['events']], ['写了点东西。', '你看看。'])
        self.assertEqual(model.call_count, 3)

    def wake_with_endless_reads(self, autonomy_cfg, completion, limits=None, batch=1, closing_error=None):
        self.activity.set(True)
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 20, 'max_output_tokens': 50},
                      autonomy={**self.cfg.autonomy, **autonomy_cfg})
        counter = iter(range(10 ** 6))

        def reply(*args, **kwargs):
            if kwargs.get('tools') is None:
                if closing_error:
                    raise closing_error
                return (SimpleNamespace(tool_calls=[], content=(
                    'Decision: stop\nReason: limit\nFocus: fixture\nNext step: next wake')), 10, 5, 0)
            calls = [SimpleNamespace(id=f'read-{next(counter)}', function=SimpleNamespace(
                name='read_notes', arguments=json.dumps({'path': 'lab/note.md'}))) for _ in range(batch)]
            message = SimpleNamespace(tool_calls=calls, content=None,
                                      model_dump=lambda **_: {'role': 'assistant', 'tool_calls': []})
            return message, 10, completion, 0
        model = Mock(side_effect=reply)
        tools = _fake_tools('read_notes', result=('ok', '成功', 'lab/note.md'),
                            preview=lambda *_: 'lab/note.md')
        chat = Chat(cfg, self.store, self.budget, model, tools=_directory(tools), output=lambda *_: None)
        controller = AutonomyController(chat, self.hub)
        if limits:
            self.save_activity_limits(chat, limits)
        controller.run()
        return controller, tools, model

    def save_activity_limits(self, chat, limits):
        from veil.server.local_http import LocalRequestHandler
        self.hub.chat = chat
        request = LocalRequestHandler.__new__(LocalRequestHandler)
        request.headers = {'Host': '127.0.0.1:65000', 'X-Token': 'test-token'}
        request.server = SimpleNamespace(hub=self.hub, token='test-token', gateway_token=None, server_address=('127.0.0.1', 65000))

        response = request._post_category_budget({'limits': limits})
        self.assertEqual(response.status_code, 200)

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
            self.assertEqual(model.call_count, tools.invoke.call_count)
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

    def test_activity_receipt_tracks_late_charges_without_rewriting_the_wake(self):
        self.activity.set(True)
        self.controller.run()
        original = self.controller.rows[-1]
        run_id = original['started_at']
        with self.chat.background_turn(run_id):
            request, amount = self.budget.reserve(self.cfg)
            self.budget.mark_dispatched(request)
        pending = self.controller.status()['activity_history'][-1]
        self.assertEqual(Decimal(pending['pending_cny']), amount)
        self.assertEqual(pending['cost_cny'], original['cost_cny'])
        self.assertIn('待结', activity_command(self.chat, self.controller))
        self.budget.settle(request, self.cfg, 100, 1, 0)
        reopened = AutonomyController(self.chat, self.hub)
        latest = reopened.status()['activity_history'][-1]
        self.assertEqual(latest['pending_cny'], '0')
        self.assertGreater(Decimal(latest['cost_cny']), Decimal(original['cost_cny']))
        self.assertIn('¥' + latest['cost_cny'], activity_command(self.chat, reopened))
        self.assertNotIn('待结', activity_command(self.chat, reopened))
        self.assertEqual(activity_command(self.chat), activity_command(self.chat, reopened))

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
        self.assertGreater(self.controller.next_wake().date(), datetime.now().astimezone().date())
        past = datetime.now().astimezone() - timedelta(minutes=1)
        with patch.object(self.controller, '_periodic_next_wake', return_value=past):
            self.assertFalse(self.controller.claim_due())
            self.save_activity_limits(self.chat, {'daily_max_runs': 2})
            self.assertTrue(self.controller.due())
        self.save_activity_limits(self.chat, {'daily_max_runs': 1})
        alarm = {'alarm_id': 'fixture-alarm', 'state': 'pending', 'reason': 'Fixture followup',
                 'at': (datetime.now().astimezone() - timedelta(minutes=1)).isoformat()}
        self.store.replace('test/autonomy-alarm.json', {'alarms': self.controller._read_alarms() + [alarm]})
        self.assertFalse(self.controller.claim_due(allow_periodic=False))
        self.assertEqual(self.controller._read_alarms()[-1]['missed_reason'], 'daily wake limit reached')
        self.save_activity_limits(self.chat, {'daily_max_runs': 2})
        alarm = {**alarm, 'alarm_id': 'fixture-second', 'state': 'pending'}
        self.store.replace('test/autonomy-alarm.json', {'alarms': self.controller._read_alarms() + [alarm]})
        self.assertTrue(self.controller.claim_due(allow_periodic=False))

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
        # ¥0.25 per wake; each fixture step costs about ¥0.04, so it runs past 20 steps and then stops.
        controller, tools, model = self.wake_with_endless_reads(
            {'run_budget_cny': Decimal('0.01'), 'max_tool_steps': 60}, completion=5000,
            limits={'autonomy': '3', 'daily_max_runs': 12})
        self.assertGreater(tools.invoke.call_count, 5)
        self.assertLess(tools.invoke.call_count, 10)
        self.assertEqual(model.call_count, tools.invoke.call_count)
        row = controller.rows[-1]
        self.assertEqual(row['result'], '搁置')
        self.assertIn('0.250000', row['result_reason'])
        self.assertIn('停止开工具阈值', row['result_reason'])

    def test_cheap_wake_runs_past_twenty_steps_until_the_safety_ceiling(self):
        controller, tools, model = self.wake_with_endless_reads(
            {'run_budget_cny': Decimal('0.25'), 'max_tool_steps': 60}, completion=1)
        self.assertEqual(tools.invoke.call_count, 60)
        self.assertIn('60', controller.rows[-1]['result_reason'])

    def test_subscription_wake_keeps_tools_at_zero_money_budget(self):
        from veil.core.model_settings import PLAN_PROTOCOL, PLAN_URL

        models = self.cfg.models
        view = models.save({'endpoints': [{'name': 'Subscription', 'auth': PLAN_PROTOCOL, 'base_url': PLAN_URL}], 'models': []})
        endpoint = view['endpoints'][0]
        view = models.save({'endpoints': [endpoint], 'models': [{'endpoint': endpoint['id'],
                            'model': 'gpt-6.3-astra', 'billing': 'subscription', 'max_input_tokens': 100000}]})
        mid = next(m['id'] for m in view['models'] if not m['builtin'])
        models.use('autonomy', mid)
        models.save({'limits': {'daily_cny': '1', 'monthly_cny': '1'}})
        paid_cfg = replace(self.cfg, provider={**self.cfg.provider, 'cny_per_call': Decimal(1)})
        paid_hold, _ = self.budget.reserve(paid_cfg)
        self.budget.mark_dispatched(paid_hold)
        self.budget.settle(paid_hold, paid_cfg, 1, 1, 0)
        controller, tools, model = self.wake_with_endless_reads({'max_tool_steps': 3}, completion=1,
                                                               limits={'autonomy': '0'})
        self.assertEqual(tools.invoke.call_count, 3)
        self.assertEqual(Decimal(controller.rows[-1]['cost_cny']), Decimal(0))
        self.assertIn('3', controller.rows[-1]['result_reason'])

    def test_closing_timeout_does_not_schedule_another_tool_turn(self):
        controller, tools, model = self.wake_with_endless_reads(
            {'max_tool_steps': 1}, completion=1, closing_error=TimeoutError('closing timeout'))
        self.assertEqual((tools.invoke.call_count, model.call_count), (1, 2))
        self.assertIsNone(model.call_args.kwargs.get('tools'))
        self.assertFalse(controller.chat.paused_tasks.has_paused_tasks())

    def test_limit_mid_batch_leaves_no_program_text_in_the_model_note(self):
        controller, tools, model = self.wake_with_endless_reads({'max_tool_steps': 1}, completion=1, batch=2)
        self.assertEqual((tools.invoke.call_count, model.call_count), (1, 2))
        self.assertIsNone(model.call_args.kwargs.get('tools'))
        results = [m['content'] for m in model.call_args.args[0] if m['role'] == 'tool']
        self.assertEqual(results, ['ok', 'Not run: tool limit reached.'])
        self.assertIn('Decision: stop', controller.rows[-1]['note'])
        self.assertTrue(controller.rows[-1]['program_stop_reason'])

    def test_without_a_run_budget_the_configured_step_limit_still_applies(self):
        controller, tools, model = self.wake_with_endless_reads({}, completion=1, batch=2)
        self.assertEqual(tools.invoke.call_count, 20)
        self.assertEqual(model.call_count, 11)
        self.assertIsNone(model.call_args.kwargs.get('tools'))
        self.assertIn('20', controller.rows[-1]['result_reason'])
        self.assertIn('Decision: stop', controller.rows[-1]['note'])

    def test_autonomous_message_gate_and_recovery_never_duplicate_a_saved_call(self):
        chat, model = self.autonomous_message_chat([])
        run_id = '2026-10-21T12:00:00+08:00'
        chat.turn.autonomy = True
        chat.bg = BackgroundContext(run_id=run_id, message_lock=self.hub.cond, on_message=self.hub.output, should_yield=lambda: False)
        text = '恢复时不要重复。\n\n这句也不要。'
        args = json.dumps({'text': text}, ensure_ascii=False)

        first = bubbles.send_message(chat, args, 'request-1', 'call-1')
        duplicate = bubbles.send_message(chat, args, 'request-1', 'call-1')

        self.assertEqual(first[1], '成功')
        self.assertEqual(duplicate[1], '已存在')
        self.assertEqual(len(self.store.read('test/chat.jsonl')), 2)
        self.assertEqual(len(self.hub.snapshot(0)['events']), 2)

        chat.bg.should_yield = lambda: True
        blocked = bubbles.send_message(chat, json.dumps({'text': '不应再插入。'}), 'request-2', 'call-2')
        self.assertEqual(blocked[1], '被拒绝')
        self.assertEqual(len(self.store.read('test/chat.jsonl')), 2)

        chat.bg.should_yield = None
        controller = AutonomyController(chat, self.hub)
        controller.active_path.parent.mkdir(parents=True, exist_ok=True)
        controller.active_path.write_text(json.dumps({'started_at': run_id}), encoding='utf-8')
        recovered = AutonomyController(chat, self.hub)
        self.assertEqual(len(self.store.read('test/chat.jsonl')), 2)
        self.assertEqual(recovered.rows[-1]['result'], '被打断')
        model.assert_not_called()

    def test_phone_activity_is_not_injected_into_chat_or_wake(self):
        from veil.phone_activity import activity, record_wifi_lock
        directory = self.store.root / 'test'
        key = activity(directory, 'pair', device='demo')['key']
        activity(directory, 'report', device='demo', key=key, body={'event': '打开 测试相册\n专注开启 休息'})
        target = 'fixture-iphone'
        activity(directory, 'wifi_on', device='demo', target=target)
        record_wifi_lock(directory, target, True)
        self.model.assert_not_called()
        self.activity.set(True)
        self.controller.run()
        self.assertNotIn('打开 测试相册', str(self.model.call_args.args[0]))
        self.assertNotIn('手机已锁定', str(self.model.call_args.args[0]))
        record_wifi_lock(directory, target, False)
        self.chat.send('现在呢？')
        messages = str(self.model.call_args.args[0])
        self.assertNotIn('测试相册', messages)
        self.assertNotIn('专注开启 休息', messages)
        self.assertNotIn('手机已解锁', messages)
        self.assertNotIn(target, messages)
        self.assertNotIn(key, messages)
        activity(directory, 'disable', device='demo')
        self.chat.send('再看一次')
        self.assertNotIn('测试相册', str(self.model.call_args.args[0]))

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
        self.assertEqual(rows[0]['result'], '已结束')
        self.assertIn('暂不行动', rows[0]['note'])
        self.assertIn('暂不行动', rows[0]['decision'])
        self.assertEqual(self.store.read('test/chat.jsonl'), [])
        self.assertEqual(self.budget.category_totals('test')[0], Decimal('0.000420'))
        self.assertEqual(activity_command(self.chat, self.controller).split(' | ')[2], '已结束：按 Test 本次决定结束。')

    def test_recent_autonomy_experience_survives_failed_chat_followup_and_restart(self):

        self.activity.set(True)
        self.controller.run()
        path = self.store.root / 'test' / 'autonomy.jsonl'
        activity_bytes = path.read_bytes()

        def check_context(model):
            messages = model.call_args.args[0]
            text = '\n'.join(message['content'] for message in messages if message['role'] == 'system')
            self.assertIn('Recent experiences', text)
            self.assertIn('实验室整理', text)

        self.model.side_effect = RequestFailed('synthetic provider failure')
        with self.assertRaises(RequestFailed):
            self.chat.send('第一次尝试。')
        check_context(self.model)
        self.model.side_effect = None
        for message in ('你下午做了什么？', '我们接着聊别的。'):
            self.chat.send(message)
            check_context(self.model)

        restarted_model = Mock(return_value=('Fictional reply after restart', 100, 20, 0))
        Chat(self.cfg, self.store, self.budget, restarted_model).send('重启后继续聊天。')
        check_context(restarted_model)
        self.assertIn('实验室整理', activity_history(self.store, self.cfg))
        self.assertEqual(path.read_bytes(), activity_bytes)

    def test_glance_restarts_timer_at_budget_day_rollover(self):
        from datetime import datetime, timedelta, timezone

        from veil.autonomy.glance import GlanceController
        glance = GlanceController(self.chat, self.hub)
        current = datetime(2026, 1, 2, tzinfo=timezone.utc)
        glance._desktop_is_open = Mock(return_value=True)
        glance._budget_day = '2026-01-01'
        glance._next_at = current
        glance._rng = Mock()
        glance._rng.randint.return_value = 15
        glance.minimum = glance.maximum = 15

        def refreshed_budget():
            glance._budget_day = '2026-01-02'
            return glance._budget_day, True

        glance._budget_available = refreshed_budget
        with patch('veil.autonomy.glance.datetime') as clock:
            clock.now.return_value = current
            self.assertFalse(glance.due())
        self.assertEqual(glance._next_at, current + timedelta(minutes=15))

    def test_skipped_glance_is_not_a_completed_observation(self):
        from veil.core.facts import activity_view

        row = {'result': '完成', 'tools': [{'tool': 'peek_screen', 'path': '', 'state': '已降级'}]}
        self.assertEqual(activity_view(row)['tools'][0]['state'], '已降级')
        self.assertEqual(activity_view(row)['result'], row['result'])

    def test_wake_exposes_lab_directory_for_on_demand_browsing(self):
        workspace = self.root.resolve()
        lab = workspace / 'lab'
        lab.mkdir()
        (lab / 'notes.md').write_text('Newest idea: a cursor-stealing pet.', encoding='utf-8')
        self.chat.files = SimpleNamespace(workspace=workspace, lab=lab)
        context = self.controller._context().text
        self.assertIn('Lab directory (workspace-relative): "lab". Browse with case_the_lab.', context)
        self.assertNotIn('Newest idea: a cursor-stealing pet.', context)

    def test_autonomy_context_labels_previous_tool_failure_as_historical(self):
        self.store.append('test/autonomy.jsonl', {
            'started_at': '2099-01-01T00:00:00+00:00',
            'finished_at': '2099-01-01T00:01:00+00:00',
            'decision': 'Inspect the fictional draft.', 'reason': 'A fictional check is due.',
            'tools': [{'tool': 'read_notes', 'path': 'lab/draft.md', 'state': '出错'}, *[
                {'tool': 'scribble', 'path': f'lab/check-{i}.md', 'state': state}
                for i, state in enumerate(('结果不确定', '结果未知', '结果未确认'))
            ]],
            'lab_files_changed': [], 'result': '失败', 'result_reason': 'Synthetic read failure.',
            'current_focus': 'Fictional draft', 'next_step': 'Verify the current file state.',
            'cost_cny': '0',
        })
        controller = AutonomyController(self.chat, self.hub)

        context = controller._context().text

        self.assertIn('System record | Last autonomous activity | Occurred at: 2099-01-01T00:00:00+00:00', context)
        self.assertIn('Historical execution data from that activity; current state is unknown.', context)
        self.assertIn('Synthetic read failure.', context)
        for i in range(3):
            self.assertIn(f'lab/check-{i}.md', context)

    def test_long_task_survives_controller_restart_and_is_in_autonomy_status(self):
        _, state, _ = self.chat.long_tasks.invoke('quest_update', {
            'action': 'create', 'title': 'Three-part study', 'goal': 'Write three parts across wakes.'})
        self.assertEqual(state, '成功')
        task_id = self.chat.long_tasks.read()['task_id']
        _, state, _ = self.chat.long_tasks.invoke('quest_update', {
            'action': 'update', 'task_id': task_id,
            'progress_update': 'Part one is saved in lab/part-one.md.',
            'next_step': 'Write part two.'})
        self.assertEqual(state, '成功')

        restarted = AutonomyController(self.chat, self.hub)
        context = restarted._context().text
        self.assertIn(task_id, context)
        self.assertIn('Part one is saved in lab/part-one.md.', context)
        self.assertIn('Write part two.', context)
        shown = activity_command(self.chat, restarted)
        self.assertIn('长期任务：Three-part study（active）', shown)
        self.assertIn('下一步：Write part two.', shown)

        self.chat.long_tasks.invoke('quest_update', {
            'action': 'update', 'task_id': task_id, 'status': 'completed',
            'progress_update': 'All three verified parts are present in lab/part-one.md through part-three.md.'})
        self.assertNotIn(task_id, restarted._context().text)

    def test_cost_display_counts_autonomy_for_every_character(self):
        peter = replace(self.cfg, id='peter', name='Peter')
        ghost = replace(self.cfg, id='ghost', name='Ghost')
        for cfg in (peter, ghost):
            with self.budget.autonomous(cfg.id):
                request_id, _ = self.budget.reserve(cfg)
                self.budget.settle(request_id, cfg, 100, 20, 50)

        peter_autonomy, _ = self.budget.category_totals('peter')
        ghost_autonomy, _ = self.budget.category_totals('ghost')
        total_autonomy, _ = self.budget.category_totals(None)
        self.assertGreater(total_autonomy, peter_autonomy)
        self.assertGreater(total_autonomy, ghost_autonomy)
        self.assertIn(f'自主 ¥{peter_autonomy:.6f}', self.budget.cost_lines(character='peter')[0])
        self.assertIn(f'自主 ¥{ghost_autonomy:.6f}', self.budget.cost_lines(character='ghost')[0])
        self.assertNotIn(f'自主 ¥{total_autonomy:.6f}', self.budget.cost_lines(character='ghost')[0])
        self.assertIn('50%', self.budget.cost_lines()[1])
        self.assertIn('自主', self.budget.cost_lines()[1])

    def test_incomplete_autonomy_record_stops_safely(self):
        self.store.append('test/autonomy.jsonl', {'started_at': 'not-a-time', 'result': '搁置'})
        with self.assertRaises(UserError):
            AutonomyController(self.chat, self.hub)

    def test_linked_alarm_reads_current_record_after_restart(self):
        self.activity.set(True)
        self.controller.set_quiet_enabled(False)
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 4})
        self.chat = Chat(cfg, self.store, self.budget, self.model)
        self.controller = AutonomyController(self.chat, self.hub)
        row = self.chat.life_records.write(dict(kind='sticky', content='tea'), 'user')
        at = datetime.now().astimezone() + timedelta(hours=2)
        args = dict(at=at.isoformat(), reason='wall', ref='life:' + row['id'])
        self.assertEqual(self.controller.set_my_alarm(args)[1], '成功')
        self.chat.life_records.reply_to_sticky(row['id'], 'ok')
        restarted = AutonomyController(self.chat, self.hub)
        with patch('veil.autonomy.autonomy.datetime', wraps=datetime) as clock:
            clock.now.return_value = at + timedelta(minutes=1)
            self.assertTrue(restarted.claim_due())
        info = json.loads(restarted.claimed_wake_reason)
        self.assertEqual(info['current']['revision'], row['revision'] + 1)
        self.assertEqual(info['ref'], args['ref'])

    def test_several_alarms_are_kept_persisted_and_the_earliest_is_shown(self):
        self.activity.set(True)
        self.controller.interval = timedelta(hours=3)
        first_at = (datetime.now().astimezone() + timedelta(hours=2)).isoformat()
        result, state, _ = self.controller.set_my_alarm({
            'at': first_at, 'reason': 'Continue the spider silk research.'})
        self.assertEqual(state, '成功')
        self.assertIn('is scheduled for', result)
        second_at = (datetime.now().astimezone() + timedelta(hours=2, minutes=30)).isoformat()
        _, state, _ = self.controller.set_my_alarm({
            'at': second_at, 'reason': 'Check the new measurements.'})
        self.assertEqual(state, '成功')
        saved = json.loads((self.store.root / 'test' / 'autonomy-alarm.json').read_text(encoding='utf-8'))
        self.assertEqual([alarm['state'] for alarm in saved['alarms']], ['pending', 'pending'])

        restarted = AutonomyController(self.chat, self.hub)
        # Natural wakes vary; keep the next one far away so the alarms decide.
        far = datetime.now().astimezone() + timedelta(days=2)
        restarted._periodic_next_wake = lambda state: far
        status = restarted.status()
        self.assertEqual(datetime.fromisoformat(status['next_wake_at']), datetime.fromisoformat(first_at))
        brief = restarted.wake_count_text()
        self.assertIn('Continue the spider silk research.', brief)
        self.assertIn('2 pending', brief)
        self.assertNotIn('Check the new measurements.', brief)
        first_id = saved['alarms'][0]['alarm_id']
        _, state, _ = restarted.set_my_alarm({'at': '', 'reason': '', 'cancel': first_id})
        self.assertEqual(state, '成功')
        self.assertNotIn(first_id, restarted.wake_count_text())
        self.assertIn('Check the new measurements.', restarted.wake_count_text())
        self.assertIn('give its ID', restarted.set_my_alarm({'at': ''})[0])
        self.assertEqual(len(restarted._pending_alarms()), 1)
        restarted.set_my_alarm({'at': '', 'cancel': 'all'})
        self.assertEqual(restarted._pending_alarms(), [])

    def test_peter_manages_own_life_records_and_old_alarms_through_model_requests(self):
        from veil.tools.tool_access import tool_policy

        self.assertIn('set_my_alarm', {tool['function']['name'] for tool in chat_tools.tool_schemas(self.chat)})
        self.assertEqual(tool_policy('set_my_alarm'), 'allow')
        self.activity.set(True)
        cfg = replace(self.cfg, id='peter', tools={'enabled': True, 'max_steps': 10, 'max_output_tokens': 50},
                      provider={**self.cfg.provider, 'max_input_tokens': 60000},
                      autonomy={**self.cfg.autonomy, 'daily_max_runs': 6})
        received = []
        steps = []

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
            chat = Chat(cfg, self.store, self.budget, model, tools=_directory())
            controller = AutonomyController(chat, self.hub)
            controller.run()
            self.assertFalse(steps, controller.rows)
            return chat, controller

        at = (datetime.now().astimezone() + timedelta(hours=6)).isoformat()
        chat, controller = wake(
            ('life_record', {'action': 'create', 'kind': 'plan', 'title': 'Own plan'}),
            ('set_my_alarm', {'at': at, 'reason': 'Audit test reminder'}))
        alarm_id = controller._pending_alarms()[0]['alarm_id']
        self.assertIn(alarm_id, receipt())
        self.assertIn('is scheduled for', receipt())
        chat.life_records.write({'kind': 'note', 'title': 'User note'}, 'user')
        i = len(received)
        wake(('life_record', {'action': 'list', 'kind': 'plan'}))
        self.assertIn(alarm_id, str(received[i]))
        items = json.loads(receipt())
        self.assertEqual([row['title'] for row in items], ['Own plan'])

        chat, controller = wake(
            ('life_record', {'action': 'delete', 'id': items[0]['id'], 'expected_revision': items[0]['revision']}),
            ('set_my_alarm', {'at': ''}),
            ('set_my_alarm', {'at': '', 'cancel': alarm_id}))
        self.assertIn('Cancelled 1', receipt())
        self.assertFalse(controller._pending_alarms())
        self.assertEqual([r['title'] for r in stored_records(chat.life_records)], ['User note'])
        from veil.tools.tool_facts import side_effect_receipts
        receipts = list(side_effect_receipts(r for r in self.store.read('peter/tools.jsonl') if r.get('autonomy_run_id')))
        self.assertEqual([row['tool'] for row, _ in receipts],
                         ['life_record', 'set_my_alarm', 'life_record', 'set_my_alarm'])
        self.assertTrue(all(not unknown for _, unknown in receipts))

        from veil.life.life_records import LifeRecords
        save = LifeRecords.write

        def commit_then_fail(records, *args, **kwargs):
            save(records, *args, **kwargs)
            raise OSError('Isolated lost return after commit.')

        create = {'action': 'create', 'kind': 'plan', 'title': 'One plan, even after a lost return'}
        with patch.object(LifeRecords, 'write', commit_then_fail):
            wake(('life_record', create))
        receipts = list(side_effect_receipts(r for r in self.store.read('peter/tools.jsonl') if r.get('autonomy_run_id')))
        self.assertTrue(receipts[-1][1])
        self.assertEqual(receipts[-1][0]['state'], '结果未确认')
        chat, _ = wake(('life_record', create), ('life_record', {'action': 'list', 'kind': 'plan'}))
        self.assertEqual([row['title'] for row in json.loads(receipt())], [create['title']])
        self.assertEqual(len([row for row in stored_records(chat.life_records) if row['title'] == create['title']]), 1)


    def test_next_wake_allows_near_and_long_range_but_not_past(self):
        self.activity.set(True)
        result, state, _ = self.controller.set_my_alarm({
            'at': (datetime.now().astimezone() + timedelta(minutes=-1)).isoformat(), 'reason': 'Continue research.'})
        self.assertEqual(state, '被拒绝')
        self.assertIn('No alarm was saved', result)
        self.assertEqual(self.controller._pending_alarms(), [])
        result, state, _ = self.controller.set_my_alarm({
            'at': (datetime.now().astimezone() + timedelta(days=8)).isoformat(), 'reason': 'Continue research.'})
        self.assertEqual(state, '成功', result)
        self.assertEqual(len(AutonomyController(self.chat, self.hub)._pending_alarms()), 1)
        _, state, _ = self.controller.set_my_alarm({
            'at': (datetime.now().astimezone() + timedelta(minutes=1)).isoformat(),
            'reason': 'Finish what I was saying.' * 20})
        self.assertEqual(state, '成功')

    def test_next_wake_cancellation_and_late_claim_are_at_most_once(self):
        from veil.core.agent_types import AUTONOMY_WAKE
        self.activity.set(True)
        self.controller.interval = timedelta(hours=3)
        alarm = {'alarm_id': 'fixture-alarm',
                 'at': (datetime.now().astimezone() - timedelta(minutes=5)).isoformat(),
                 'reason': 'Contact Lan about the morning reminder.', 'state': 'pending'}
        self.store.replace('test/autonomy-alarm.json', {'alarms': self.controller._read_alarms() + [alarm]})
        self.hub.autonomy = self.controller
        self.assertIs(self.hub.input_fn(), AUTONOMY_WAKE)
        self.assertEqual(self.controller.claimed_wake_reason, alarm['reason'])
        self.assertIn(alarm['reason'], self.controller._context(self.controller.claimed_wake_reason).text)
        self.assertEqual(self.controller._read_alarms()[-1]['state'], 'claimed')

        restarted = AutonomyController(self.chat, self.hub)
        restarted.interval = timedelta(hours=3)
        self.assertFalse(restarted.due())
        self.assertFalse(restarted.claim_due())

        _, state, _ = restarted.set_my_alarm({'at': '', 'reason': '', 'cancel': 'all'})
        self.assertEqual(state, '成功')
        self.assertEqual(restarted._read_alarms()[-1]['state'], 'missed')

    def test_periodic_wake_remains_scheduled_before_a_later_alarm(self):
        self.activity.set(True)
        self.controller.interval = timedelta(minutes=30)
        self.controller.set_my_alarm({
            'at': (datetime.now().astimezone() + timedelta(hours=4)).isoformat(),
            'reason': 'Continue research.'})
        status = self.controller.status()
        self.assertLess(datetime.fromisoformat(status['next_wake_at']),
                        datetime.fromisoformat(self.controller._read_alarms()[-1]['at']))

    def test_live_message_can_be_answered_now_without_stopping_wake(self):
        self._check_live_message_choice('bubble_up', {'text': 'Answer now.', 'done': True})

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
                self.assertEqual(self.hub.submit('Earlier message', choice + '-earlier').status, 'accepted')
                self.assertEqual(self.hub.submit('Live ' + choice, choice).status, 'accepted')
                self.assertEqual(self.hub.submit('Live ' + choice, choice).status, 'duplicate')
                self.assertFalse(self.hub.autonomy_interrupted.is_set())
                return tool('scribble', {'operation': 'append', 'path': 'lab/before.md', 'content': 'before'}, 'before')
            if n == 2:
                self.assertIn(f'chat:{choice}-earlier, chat:{choice}', str(messages))
                self.assertIn([{'type': 'text', 'text': 'Earlier message'}, {'type': 'text', 'text': 'Live ' + choice}], [m['content'] for m in messages if m['role'] == 'user'])
                self.assertTrue({'bubble_up', 'reply_later', 'stay_silent'} <= {
                    item['function']['name'] for item in kwargs['tools']})
                return (helper.message([
                    helper.tool_call('scribble', json.dumps({'operation': 'append', 'path': 'lab/chat.md', 'content': 'for this chat'}), 'chat'),
                    helper.tool_call(choice, json.dumps(args), 'choice'),
                    *([helper.tool_call('stay_silent', '{}', 'wait')] if choice == 'reply_later' else []),
                ]), 100, 20, 0)
            if n == 3:
                return tool('scribble', {'operation': 'append', 'path': 'lab/after.md', 'content': 'after'}, 'after')
            return SimpleNamespace(tool_calls=[], content='Finished my work.'), 100, 20, 0

        model = Mock(side_effect=step)
        tools = _fake_tools('scribble', preview=lambda _, args: args.get('path', ''))
        tools.invoke.side_effect = lambda _, args, *a, **kw: ('saved', '成功', args['path'])
        chat = Chat(cfg, self.store, self.budget, model, tools=_directory(tools), output=self.hub.output)
        controller = AutonomyController(chat, self.hub)
        self.hub.chat, self.hub.autonomy = chat, controller
        chat.message_receipt_output = self.hub.output
        chat.claim_steer, chat.steer_pending = self.hub.claim_steer, self.hub.input_coordinator.steer_pending
        self.hub.background_state.claim_wake()
        controller.run()
        self.assertEqual(model.call_count, 4)
        self.assertEqual([c.args[1]['path'] for c in tools.invoke.call_args_list],
                         ['lab/before.md', 'lab/chat.md', 'lab/after.md'])
        events = self.hub.snapshot(0)['events']
        self.assertEqual([(e['kind'], e.get('message_id')) for e in events
                          if e['kind'] in ('message_processing', 'message_read')],
                         [('message_processing', choice), ('message_read', choice)])
        traces = [e['text'] for e in events if e['kind'] == 'trace']
        self.assertTrue(any('lab/chat.md' in e for e in traces), traces)
        self.assertFalse(any('lab/before.md' in e or 'lab/after.md' in e for e in traces), traces)
        processing = self.store.read('test/message-processing.jsonl')
        self.assertEqual(processing[0]['message_ids'], [choice + '-earlier', choice])
        if choice == 'bubble_up':
            answer = next(e for e in events if e['kind'] == 'assistant' and e['text'] == 'Answer now.')
            self.assertEqual(answer['input_message_ids'], processing[0]['message_ids'])
        self.assertEqual(processing[0]['read_message_id'], choice)
        self.assertEqual(processing[-1]['state'], {'bubble_up': 'replied', 'reply_later': 'reply_later', 'stay_silent': 'silent'}[choice])
        tool_rows = self.store.read('test/tools.jsonl')
        self.assertEqual({row['path'] for row in tool_rows if row.get('chat_message_ids') and row['tool'] == 'scribble'}, {'lab/chat.md'})
        from veil.system.request_snapshots import for_request
        snapshots = for_request(self.store.root, cfg.id, processing[0]['request_id'])['steps']
        self.assertTrue(snapshots)
        self.assertFalse(snapshots[0]['message_ids'])
        self.assertTrue(any(step['message_ids'] == [choice + '-earlier', choice] for step in snapshots))
        self.assertFalse(snapshots[-1]['message_ids'])
        restarted = Chat(cfg, self.store, self.budget, model, tools=_directory(tools))
        self.assertEqual(latest_read_message_id(restarted), choice)
        from veil.server.chat_timeline import restore_chat_timeline
        restored_hub = Hub('Test', self.activity)
        restored_hub.chat = restarted
        restore_chat_timeline(restored_hub, restarted)
        restored = restored_hub.snapshot(0)['events']
        self.assertEqual([e['message_id'] for e in restored if e['kind'] == 'message_read'], [choice])
        restored_tools = [e['text'] for e in restored if e['kind'] == 'trace']
        self.assertTrue(any('lab/chat.md' in e for e in restored_tools), restored_tools)
        self.assertFalse(any('lab/before.md' in e or 'lab/after.md' in e for e in restored_tools), restored_tools)
        self.assertTrue(self.hub.input_coordinator.is_empty())
        rows = self.store.read(chat.path)
        self.assertEqual(sum(r.get('message_id') == choice for r in rows), 1)
        self.assertEqual(sum(r.get('content') == 'Answer now.' for r in rows), int(choice == 'bubble_up'))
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

    def test_autonomous_wake_returns_unread_messages_to_normal_chat_on_request_failure(self):
        self._check_queued_after_glance('fail', ordinary_wake=True)

    def _check_queued_after_glance(self, outcome, *, ordinary_wake=False):
        from test_tools import ToolLoopTests

        from veil.autonomy.glance import GlanceController
        from veil.core.agent_types import RequestNotSent

        helper = ToolLoopTests()
        final = SimpleNamespace(tool_calls=[], content='Finished looking.')
        read = helper.message([helper.tool_call('read_file', '{"path":"lab/a.txt"}', 'read')])

        def reply(messages, **kwargs):
            contents = [json.dumps(message['content']) for message in messages if message['role'] == 'user']
            if model.call_count == 1:
                self.assertEqual(self.hub.submit('first note', 'first').status, 'accepted')
                self.assertEqual(self.hub.submit('second note', 'second').status, 'accepted')
                return (final if outcome == 'end' else read), 100, 20, 0
            if outcome == 'limit':
                self.assertFalse(kwargs.get('tools'))
                self.assertFalse(any('first note' in content for content in contents))
                return final, 100, 20, 0
            self.assertTrue({'bubble_up', 'reply_later', 'stay_silent'} <= {
                item['function']['name'] for item in kwargs['tools']})
            self.assertTrue(any('first note' in content and 'second note' in content for content in contents))
            if outcome == 'fail':
                raise RequestNotSent('synthetic local refusal before dispatch')
            return final, 100, 20, 0

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 8, 'max_output_tokens': 50})
        model = Mock(side_effect=reply)
        tools = _fake_tools('read_file', result=('contents', '成功', 'lab/a.txt'),
                            preview=lambda _, args: args.get('path', ''))
        chat = Chat(cfg, self.store, self.budget, model, tools=_directory(tools), output=self.hub.output)
        chat.message_receipt_output = self.hub.output
        glance = GlanceController(chat, self.hub)
        self.hub.chat = chat
        chat.claim_steer, chat.steer_pending = self.hub.claim_steer, self.hub.input_coordinator.steer_pending
        if outcome == 'limit':
            glance.max_steps = 1
        if ordinary_wake:
            self.activity.set(True)
            self.hub.background_state.claim_wake()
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
            self.assertTrue(self.hub.input_coordinator.is_empty())
            self.assertTrue({'first', 'second'} <= stored)
        else:
            self.assertFalse({'first', 'second'} & stored)
            upcoming = self.hub.claim_steer(wait=False)
            self.assertEqual([row['message_id'] for row in upcoming.user_events], ['first', 'second'])

    def test_silent_rhythm_is_saved_and_read_by_status_and_model_context(self):
        _, state, _ = self.controller.adjust_my_clock({
            'mode': 'silent', 'minutes': 30, 'reason': 'Let the work rest.'})
        self.assertEqual(state, '成功')
        self.hub.chat, self.hub.autonomy = self.chat, self.controller
        self.assertNotIn('Let the work rest.', str(self.hub.snapshot(0)))
        self.assertIn('no natural wakes', self.controller.wake_count_text())

    def test_stopping_during_voice_wait_does_not_forward_transcript(self):
        self.hub.chat = self.chat
        for shutdown in (False, True):
            with self.subTest(shutdown=shutdown):
                self.hub.stopping = False
                self.chat.user_stop.clear()
                self.hub.busy = True
                def finish_transcript(_timeout):
                    if shutdown:
                        self.hub.request_stop()
                    else:
                        self.chat.user_stop.set()
                    return True
                complete = Mock()
                item = ChatInput('', {'id': 'fixture', 'kind': 'voice'}, complete)
                with patch.object(self.hub.media, 'start_voice_transcription', return_value=Mock(wait=finish_transcript)):
                    if shutdown:
                        with self.assertRaises(EOFError):
                            self.hub._chat_input(item)
                    else:
                        self.assertIsNone(self.hub._chat_input(item))
                complete.assert_called_once_with(False)
                self.assertFalse(self.hub.input_coordinator.transcribing_voice)
                self.model.assert_not_called()

    def test_chat_queued_during_due_check_wins_over_autonomy_wake(self):
        self.activity.set(True)
        self.hub.autonomy = self.controller

        def due_with_chat(*, allow_periodic=True):
            self.hub.input_coordinator.enqueue(ChatInput('continue chat', None))
            return True
        self.controller.due = due_with_chat
        self.assertEqual(self.hub.input_fn(), 'continue chat')
        self.assertFalse(self.hub.autonomy_busy)

    def progress_chat(self, followup):
        from test_tools import ToolLoopTests
        helper = ToolLoopTests()
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 4, 'max_output_tokens': 50})
        call = helper.tool_call('scribble', '{"operation":"append","path":"lab/progress.md","content":"fixture"}', 'a')
        model = Mock(side_effect=[(helper.message([call]), 100, 20, 0), followup])
        tools = _fake_tools('scribble', result=('saved', '成功', 'lab/progress.md'))
        self.activity.set(True)
        chat = Chat(cfg, self.store, self.budget, model, tools=_directory(tools))
        return AutonomyController(chat, self.hub), model, tools

    def test_unverified_ledger_neither_dispatches_nor_asks_for_budget(self):
        from veil.system.ledger_recovery import mark_unverified

        self.activity.set(True)
        mark_unverified(self.store.root, 'synthetic-test', 1, 'synthetic-evidence.jsonl')
        self.controller.run()
        self.model.assert_not_called()
        self.assertIsNone(self.chat.pending_approvals.pending_for('budget', 'autonomy'))
        self.assertIn('待核实', self.controller.rows[-1]['result_reason'])

    def test_routing_statistics_write_failure_keeps_successful_wake_message(self):
        text = 'Fictional wake message that must still be delivered once.'
        chat, _ = self.autonomous_message_chat([self.message_call('call-routing-lock', text)])
        self.activity.set(True)
        controller = AutonomyController(chat, self.hub)
        with patch('veil.core.model_routing.save_routing_state', side_effect=PermissionError('locked state')), \
                self.assertLogs('veil.core.model_routing', level='WARNING'):
            controller.run()
        self.assertTrue(self.activity.enabled())
        self.assertEqual(controller.rows[-1]['result'], '已结束')
        deliveries = [row for row in self.store.read(chat.path) if row.get('content') == text]
        self.assertEqual(len(deliveries), 1)
        self.assertIsNotNone(deliveries[0].get('autonomy_run_id'))

    def test_interrupted_write_is_blocked_in_next_actual_wake(self):
        from test_tools import ToolLoopTests


        helper = ToolLoopTests()
        controller, model, tools = self.progress_chat(RuntimeError('fictional provider interruption'))
        chat = controller.chat
        chat.cfg.provider['max_input_tokens'] = 12_000
        tools.preview_summary.side_effect = lambda name, args: args['path']
        lab = self.root / 'lab'
        lab.mkdir()

        def apply_write(name, args, approval, **kwargs):
            path = self.root / args['path']
            with path.open('a', encoding='utf-8') as stream:
                stream.write(args['content'])
            if path.name == 'progress.md':
                return 'fictional write committed but reply lost', '结果未知', args['path']
            return 'saved independently', '成功', args['path']

        tools.invoke.side_effect = apply_write
        controller.run()
        self.assertTrue(self.activity.enabled())
        self.assertTrue(any(row['state'] == '结果未知' for row in self.store.read('test/tools.jsonl')))
        same = helper.tool_call('scribble',
            '{"operation":"append","path":"lab/progress.md","content":"fixture"}', 'new-id')
        other = helper.tool_call('scribble',
            '{"operation":"append","path":"lab/other.md","content":"new"}', 'other')
        model.side_effect = [
            (helper.message([same, other]), 100, 20, 0),
            (SimpleNamespace(content='Did something else instead.', tool_calls=[]), 100, 20, 0),
        ]
        AutonomyController(chat, self.hub).run()
        self.assertTrue(self.activity.enabled())
        self.assertEqual(tools.invoke.call_count, 2)
        self.assertIn('lab/progress.md', str(model.call_args_list[-2].args[0]))
        rows = self.store.read('test/tools.jsonl')
        self.assertTrue(any(row['state'] == '被拒绝' and 'do not replay' in row.get('detail', '') for row in rows))
        self.assertTrue(any(row['state'] == '成功' and row['path'] == 'lab/other.md' for row in rows))
        self.assertEqual((lab / 'progress.md').read_text(encoding='utf-8'), 'fixture')
        self.assertEqual((lab / 'other.md').read_text(encoding='utf-8'), 'new')

    def test_uncertain_write_cannot_be_replayed_under_another_goal(self):
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 5})
        def append(name, args, approval, **kwargs):
            path = self.root / args['path']
            path.parent.mkdir(exist_ok=True)
            with path.open('a', encoding='utf-8') as stream:
                stream.write(args['content'])
            return 'fixture receipt', '结果未知' if path.name == 'uncertain.txt' else '成功', args['path']
        tools = _fake_tools('scribble', preview=lambda _, args: args['path'])
        tools.invoke.side_effect = append
        chat = Chat(cfg, self.store, self.budget, self.model, tools=_directory(tools))
        self.activity.set(True)
        for title in ('Atlas', 'Birch'):
            chat.long_tasks.invoke('quest_update', dict(action='create', title=title, goal=title))
        goals = list(chat.long_tasks.read_all())
        for goal in goals:
            calls = [('focus', 'quest_update', dict(action='focus', task_id=goal))]
            calls.extend((file, 'scribble', dict(operation='append', path='lab/' + file, content='fixture'))
                         for file in ('uncertain.txt', 'known.txt'))
            self.model.side_effect = [(_tool_message(*calls), 100, 20, 0), (_text_message('Done'), 20, 5, 0)]
            AutonomyController(chat, self.hub).run()
        for file, expected in (('uncertain.txt', 'fixture'), ('known.txt', 'fixturefixture')):
            self.assertEqual((self.root / 'lab' / file).read_text(encoding='utf-8'), expected)
        from veil.core.facts import tool_fact_rows
        rows = [row for row, _ in tool_fact_rows(self.store.read('test/tools.jsonl')) if row['tool'] == 'scribble']
        self.assertEqual([(r.get('task_id'), r['state']) for r in rows if r['state'] != '被拒绝'],
                         [(goals[0], '结果未确认'), (goals[0], '成功'), (goals[1], '成功')])
        denied, = [r for r in rows if r['state'] == '被拒绝']
        self.assertEqual(denied['request_id'], rows[-1]['request_id'])
        self.assertIn('do not replay', denied['detail'])
        self.assertEqual(tools.invoke.call_count, 3)

    def test_length_stop_keeps_saved_file_and_is_not_a_personal_decision(self):
        from test_tools import ToolLoopTests
        helper = ToolLoopTests()
        denied = helper.message([helper.tool_call('scribble',
            '{"operation":"append","path":"lab/next.md","content":"fixture"}', 'b')], reasoning='x' * 26000)
        controller, model, tools = self.progress_chat((denied, 120, 20, 0))
        controller.run()
        row = controller.rows[-1]
        self.assertEqual(row['result'], '搁置')
        self.assertIn('程序限制', row['decision'])
        self.assertIn('长度上限', row['result_reason'])
        self.assertEqual(row['lab_files_changed'], ['lab/progress.md'])
        self.assertEqual(tools.invoke.call_count, 1)
        self.assertIn('lab/progress.md', activity_command(self.chat, controller))

    def test_legacy_status_and_tool_failure_are_read_together_without_rewriting_file(self):
        self.activity.set(True)
        self.controller.run()
        row = self.controller.rows[-1]
        row.pop('note')
        row.update(result='完成', result_reason='', decision='工具调用记录超过长度上限，未执行工具。', tools=[
            {'tool': 'append_file', 'path': 'lab/progress.md', 'state': '成功'},
            {'tool': 'pulse', 'path': 'pulse', 'state': '出错'}],
            lab_files_changed=['lab/progress.md', 'lab/progress.md'])
        self.store.rewrite_records('test/autonomy.jsonl', [0], lambda *_: row)
        original = self.store.read('test/autonomy.jsonl')
        shown = AutonomyController(self.chat, self.hub).status()['activity_history'][-1]
        self.assertEqual(shown['result'], '完成')
        self.assertTrue(any(t['state'] == '出错' for t in shown['tools']))
        self.assertNotIn('本次决定结束', shown['result_reason'])
        self.assertEqual(shown['lab_files_changed'], ['lab/progress.md'])
        self.assertEqual(self.store.read('test/autonomy.jsonl'), original)

    def test_english_summary_keeps_natural_note_without_four_line_protocol(self):
        self.activity.set(True)
        self.model.return_value = ('Felt quiet tonight, just rested.', 100, 20, 0)
        self.controller.run()
        self.assertEqual(self.controller.rows[-1]['note'], 'Felt quiet tonight, just rested.')
        restarted = AutonomyController(self.chat, self.hub)
        self.assertIn('Felt quiet tonight, just rested.', restarted._context().memory_query)
        self.assertEqual(self.controller.rows[-1]['next_step'], '')


    def test_old_wake_artifact_keeps_its_exact_path(self):
        now = datetime.now().astimezone()
        path = 'Studio files/work/index.html'
        self.controller.rows = [{'started_at': (now - timedelta(hours=4-i)).isoformat(),
                                 'result': '已结束', 'lab_files_changed': [path] if i == 0 else [],
                                 'next_step': '', 'tools': []} for i in range(4)]
        self.assertIn(path, self.controller._context().text)
        self.chat.cfg.autonomy['threads'] = False
        self.assertNotIn(path, self.controller._context().text)

    def test_crash_recovery_restores_only_this_wakes_confirmed_tools_and_cost(self):
        when = datetime.fromisoformat(self.budget.clock())
        run_id, later = when.isoformat(), (when + timedelta(minutes=5)).isoformat()
        with patch.object(self.budget, 'clock', return_value=run_id), self.budget.autonomous('test', wake_id=run_id):
            request_id, _ = self.budget.reserve(self.cfg)
            self.budget.settle(request_id, self.cfg, 100, 20, 0)
        with patch.object(self.budget, 'clock', return_value=later), self.budget.autonomous('test', wake_id=later):
            other_request, _ = self.budget.reserve(self.cfg)
            self.budget.settle(other_request, self.cfg, 150, 30, 0)
        receipts = [
            {'tool': 'read_notes', 'path': 'lab/notes.md', 'state': '成功'},
            {'tool': 'append_file', 'path': 'lab/saved.md', 'state': '成功'},
            {'tool': 'tinker_in_lab', 'canonical_name': 'run_lab_python', 'path': 'old Lab job',
             'state': '部分完成', 'lab_outputs': ['lab/old-result.txt']},
            {'tool': 'read_thread', 'path': 'read_thread', 'state': '成功',
             'canonical_tool': 'mcp__galatea_garden__read_thread',
             'tool_target': 'thread_id=42, query=PRIVATE, id=991122', 'result_id': 'id=88, title=PRIVATE'},
            {'tool': 'append_file', 'path': 'lab/progress.md', 'state': '进行中'},
        ]
        for index, tool in enumerate(receipts):
            self.store.append('test/tools.jsonl', dict(tool, request_id=request_id,
                call_id=f'wake:{index}', autonomy_run_id=run_id))
        self.store.append('test/tools.jsonl', {'request_id': other_request, 'autonomy_run_id': later,
            'tool': 'scribble', 'path': 'lab/unrelated.md', 'state': '成功'})
        self.controller.active_path.parent.mkdir(parents=True, exist_ok=True)
        self.controller.active_path.write_text(json.dumps({'started_at': run_id}), encoding='utf-8')

        recovered = AutonomyController(self.chat, self.hub)
        row = recovered.rows[-1]
        self.assertEqual(row['result'], '被打断')
        self.assertEqual(row['lab_files_changed'], ['lab/saved.md', 'lab/old-result.txt'])
        self.assertEqual(len(row['tools']), len(receipts))
        self.assertEqual(row['tools'][-1]['call_id'], 'wake:4')
        self.assertEqual(row['tools'][-1]['state'], '结果未确认')
        read = row['tools'][-2]
        self.assertEqual(read['call_id'], 'wake:3')
        self.assertTrue(read['request_id'])
        self.assertEqual({k: v for k, v in read.items() if k not in ('call_id', 'request_id')},
                         {'tool': 'mcp__galatea_garden__read_thread', 'path': 'mcp__galatea_garden__read_thread', 'state': '成功',
            'canonical_tool': 'mcp__galatea_garden__read_thread', 'tool_target': 'thread_id=42', 'result_id': 'id=88'})
        self.assertGreater(self.budget.wake_cost('test', later), Decimal(0))
        self.assertEqual(Decimal(row['cost_cny']), self.budget.wake_cost('test', run_id))
        self.assertEqual(row['next_step'], '')
        text = recovered._context().text
        self.assertIn('"state": "unconfirmed"', text)
        row['next_step'] = '先核实所有“结果未确认”的操作及已留存文件，再继续，勿重复写入。'
        self.store.append('test/tools.jsonl', dict(receipts[-1], request_id=request_id, call_id='wake:4',
                                                   autonomy_run_id=run_id, state='已核实执行', verified_by='user'))
        self.assertNotIn('"state": "unconfirmed"', recovered._context().text)
        self.assertNotIn('先核实所有', recovered._context().text)
        self.assertIn('verified by user', str(activity_history(self.store, self.cfg, 1)))
        self.assertIn('lab/saved.md', text)
        self.assertIn('lab/progress.md', text)
        self.assertNotIn('lab/unrelated.md', text)
        self.model.assert_not_called()

    def test_timed_out_write_does_not_complete_a_wake(self):
        final = SimpleNamespace(tool_calls=[], content='Finished checking.')
        controller, _, tools = self.progress_chat((final, 100, 20, 0))
        tools.invoke.return_value = ('Approval timed out.', '已暂缓', 'lab/progress.md')
        controller.run()
        row = controller.status()['activity_history'][-1]
        self.assertEqual(row['result'], '已结束')
        self.assertEqual(row['tools'][0]['state'], '已暂缓')

    def test_failed_tools_only_are_not_reported_as_a_completed_activity(self):
        final = SimpleNamespace(tool_calls=[], content='决定：结束\n原因：工具不可用')
        controller, model, tools = self.progress_chat((final, 100, 20, 0))
        tools.invoke.return_value = ('fixture service failed', '出错', 'lab/progress.md')
        controller.run()
        row = controller.rows[-1]
        self.assertEqual(row['result'], '已结束')
        self.assertEqual(row['lab_files_changed'], [])
        self.assertEqual(row['tools'][0]['state'], '结果未确认')

    def test_later_preview_remains_usable_in_the_next_wake(self):
        from veil.tools.tools_agent import FilesystemTools

        for lab, step in (('lab', 1), ('studio', 7), ('Creative Lab', 31)):
            with self.subTest(lab=lab, step=step):
                root = self.root / lab
                cfg = write_character(root, input_tokens=12000, config=f'[tools]\nenabled = true\nmax_steps = 6\nlab = "{lab}"\n')
                store = Store(root / 'data')
                files = FilesystemTools(root, cfg, store)
                path = f'{lab}/work/item.html'
                page = files.workspace / path
                page.parent.mkdir()
                page.write_text('Half finished', encoding='utf-8')
                (files.lab / 'latest.txt').write_text('Unrelated bait text' * 1800, encoding='utf-8')
                listed = files.invoke('case_the_lab', {'path': f'{lab}/work'}, None)[0]
                self.assertIn('[FILE] ' + path, listed)

                def model(messages, **kwargs):
                    payload = '\n'.join(str(m['content']) for m in messages if m.get('content'))
                    self.assertNotIn('Unrelated bait text', payload)
                    self.assertIn('let the moment pass', payload)
                    if messages[-1]['role'] == 'tool':
                        self.assertEqual(messages[-1]['content'], 'Half finished')
                        return _text_message('I will leave it here for now.'), 20, 5, 0
                    self.assertIn('test_drive', payload)
                    visible = json.loads(payload.split('"saved_files": ', 1)[1].split(']', 1)[0] + ']')
                    self.assertEqual(visible, [path])
                    return _tool_message(('read', 'read_notes', {'path': visible[0]})), 20, 5, 0

                chat = Chat(cfg, store, Budget(store), model, **file_tool_options(files))
                self.addCleanup(chat.mcp_services.close)
                activity = ActivityState(store.root / cfg.id / 'resident-state.json')
                activity.set(True)
                controller = AutonomyController(chat, Hub('Test', activity))
                controller.rows = [{'started_at': (datetime.now().astimezone() - timedelta(days=1)).isoformat(), 'result': '已结束',
                                    'lab_files_changed': [path], 'tools':
                                    [dict(tool='quest_check', path='task', state='成功')] * (step - 1)
                                    + [dict(tool='test_drive', path=path, preview_path=path, state='成功')]}]
                controller.run()
                self.assertEqual(controller.rows[-1]['note'], 'I will leave it here for now.')
                self.assertEqual(page.read_text(encoding='utf-8'), 'Half finished')

    def test_service_confirmation_resolves_only_for_its_receipt_identity(self):
        from veil.core.facts import activity_actions

        start = datetime.now().astimezone().isoformat()
        pending = {'tool': 'mcp__fixture__write', 'path': 'same thread', 'state': '待确认',
                   'request_id': 'request', 'call_id': 'operation', 'tool_target': 'thread_id=5'}
        row = {'started_at': start, 'result': '已结束', 'note': 'I left this work here.', 'tools': [pending]}
        self.store.append('test/tools.jsonl', {**pending, 'call_id': 'other-action',
                                              'state': '成功', 'autonomy_run_id': start})
        shown, = activity_deliveries(self.store, self.cfg, [row])
        self.assertEqual(shown['result'], '已结束')
        self.assertEqual(activity_actions(shown)[0]['state'], 'confirmation requested by tool')
        self.store.append('test/tools.jsonl', {**pending, 'state': '成功', 'autonomy_run_id': start})
        shown, = activity_deliveries(self.store, self.cfg, [row])
        self.assertEqual(activity_actions(shown)[0]['state'], 'succeeded')
        self.assertEqual(row['tools'][0]['state'], '待确认')

    def test_foreground_checkpoint_keeps_the_request_when_two_goals_have_effects(self):
        from veil.tools.tools_agent import FilesystemTools

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 8},
                      provider={**self.cfg.provider, 'max_input_tokens': 60000})
        files = FilesystemTools(self.root, cfg, self.store)
        chat = Chat(cfg, self.store, self.budget, self.model, output=self.hub.output, **file_tool_options(files))
        steps = []
        for title, path in [('Atlas A', 'a.txt'), ('Birch B', 'b.txt')]:
            steps.extend([(title, 'quest_update', dict(action='create', title=title, goal=title)),
                          (path, 'scribble', dict(path='lab/' + path, content=title))])
        self.model.side_effect = [(_tool_message(*steps), 60, 8, 0), (_text_message('Done'), 30, 3, 0),
                                  (_text_message('Hello'), 20, 3, 0)]
        request = 'Prepare two independent drafts.'
        chat.send(request)
        self.assertEqual([(files.lab / path).read_text(encoding='utf-8') for path in ('a.txt', 'b.txt')],
                         ['Atlas A', 'Birch B'])
        receipts = self.store.read('test/tools.jsonl')
        self.assertEqual([(r['tool'], Path(r['path']).name) for r in receipts if r['state'] == '成功'],
                         [('quest_update', 'Atlas A'), ('scribble', 'a.txt'), ('quest_update', 'Birch B'), ('scribble', 'b.txt')])
        chat.investigation.capture_work()
        chat.send('Hello')
        context = next(m['content'] for m in self.model.call_args.args[0]
                       if 'Program-recorded work checkpoint' in str(m['content']))
        self.assertIn('goal: ' + request + ' [your earlier request]', context)
        self.assertIn('a.txt', context)
        self.assertIn('b.txt', context)
        self.assertNotIn('Birch B [long task]', context)

    def test_focused_goal_is_not_interrupted_by_pausing_a_different_goal(self):
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 5})
        chat = Chat(cfg, self.store, self.budget, self.model)
        self.activity.set(True)
        runner = AutonomyController(chat, self.hub)
        for title in ('Pack', 'Study'):
            chat.long_tasks.invoke('quest_update', dict(action='create', title=title, goal=title))
        visible = {}

        def model(messages, **kwargs):
            if self.model.call_count == 1:
                content = next(m['content'] for m in messages if 'Long tasks (' in str(m.get('content')))
                directory, _ = json.JSONDecoder().raw_decode(content.split('quest_check current/detail): ', 1)[1])
                visible.update({row['title']: row['task_id'] for row in directory})
                return _tool_message(('select', 'quest_update', dict(action='focus', task_id=visible['Study']))), 20, 5, 0
            if self.model.call_count == 2:
                self.assertIn(visible['Study'], messages[-1]['content'])
                chat.long_tasks.edit_from_desktop(visible['Pack'], dict(state='paused'))
                return _tool_message(('save', 'quest_update', dict(action='update', task_id=visible['Study'],
                                                                    progress_update='Read chapter one'))), 20, 5, 0
            return _text_message('Done'), 20, 5, 0

        self.model.side_effect = model
        runner.run()
        self.assertEqual(chat.long_tasks.read(visible['Pack'])['status'], 'paused')
        self.assertEqual(chat.long_tasks.read(visible['Study'])['progress'][-1]['text'], 'Read chapter one')

    def test_pausing_work_does_not_interrupt_unrelated_thought(self):
        self._thought_during_edit(paused=False)

    def test_editing_paused_title_does_not_interrupt_unrelated_thought(self):
        self._thought_during_edit(paused=True)

    def _thought_during_edit(self, *, paused):
        from veil.life.life_desktop import desktop_records, edit_desktop_record

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 4})
        self.chat = Chat(cfg, self.store, self.budget, self.model)
        self.controller = AutonomyController(self.chat, self.hub)
        tasks = self.chat.long_tasks
        tasks.invoke('quest_update', dict(action='create', title='Work', goal='Pack'))
        if paused:
            tasks.edit_from_desktop(tasks.read()['task_id'], {'state': 'paused'})
        self.activity.set(True)

        def rename(messages, **kwargs):
            if self.model.call_count > 1:
                return _text_message('Done'), 20, 5, 0
            self.assertIn('thought', {t['function']['name'] for t in kwargs['tools']})
            row = next(r for r in desktop_records(self.chat)['records'] if r.get('source') == 'long_task_update')
            change = {'title': 'Renamed'} if paused else {'state': 'paused'}
            status, _ = edit_desktop_record(self.chat, dict(id=row['id'], expected_revision=row['revision'], **change))
            self.assertEqual(status, 200)
            return _tool_message(('idea', 'thought', dict(action='create', text='Watch the moon'))), 20, 5, 0

        self.model.side_effect = rename
        self.controller.run()
        self.assertEqual(tasks.read()['status'], 'paused')
        self.assertIn('Watch the moon', self.chat.thoughts.invoke(dict(action='list'))[0], self.controller.rows[-1])

    def test_stale_update_returns_feedback_and_allows_reselection(self):
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 4})
        chat = Chat(cfg, self.store, self.budget, self.model)
        self.activity.set(True)
        self.model.side_effect = [
            (_tool_message(('old', 'quest_update', dict(action='update', task_id='stale', next_step='Read'))), 20, 5, 0),
            (_tool_message(('list', 'quest_check', dict(action='current'))), 20, 5, 0),
            (_text_message('Done'), 20, 5, 0)]
        runner = AutonomyController(chat, self.hub)
        runner.run()
        self.assertIn('does not exist', self.model.call_args_list[1].args[0][-1]['content'])
        self.assertEqual([row['state'] for row in runner.rows[-1]['tools']], ['被拒绝', '成功'])

    def test_pausing_a_during_an_explicit_update_of_b_keeps_b_running(self):
        from veil.life.life_desktop import desktop_records, edit_desktop_record
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 4})
        chat = Chat(cfg, self.store, self.budget, self.model)
        runner = AutonomyController(chat, self.hub)
        self.activity.set(True)
        for title in ('First', 'Second'):
            chat.long_tasks.invoke('quest_update', dict(action='create', title=title, goal=title))

        def model(messages, **kwargs):
            if self.model.call_count > 1:
                return _text_message('Done'), 20, 5, 0
            marker = 'Long tasks (quest_check current/detail): '
            body = next(m['content'] for m in messages if marker in str(m['content']))
            directory, _ = json.JSONDecoder().raw_decode(body.split(marker, 1)[1])
            target = next(row['task_id'] for row in directory if row['title'] == 'Second')
            first = next(row for row in desktop_records(chat)['records'] if row['title'] == 'First')
            status, _ = edit_desktop_record(chat, dict(id=first['id'], state='paused', expected_revision=first['revision']))
            self.assertEqual(status, 200)
            return _tool_message(('update', 'quest_update', dict(action='update', task_id=target,
                                                                 progress_update='Saved B'))), 20, 5, 0

        self.model.side_effect = model
        runner.run()
        records = {row['title']: row for row in chat.long_tasks.read_all().values()}
        self.assertEqual(records['First']['status'], 'paused')
        self.assertEqual(records['Second']['progress'][-1]['text'], 'Saved B')
        receipt = next(row for row in self.store.read(f'{cfg.id}/tools.jsonl') if row.get('state') == '进行中')
        self.assertEqual(receipt['task_id'], records['Second']['task_id'])

    def test_user_pause_during_model_request_stops_the_returned_tool_call(self):
        from veil.life.life_desktop import desktop_records, edit_desktop_record
        from veil.tools.tools_agent import FilesystemTools

        create = {'action': 'create', 'title': 'Finish the fixture', 'goal': 'Write HTML'}
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 4})
        for existing in ('active', 'blocked', 'paused', None):
            with self.subTest(existing=existing):
                root = self.root / str(existing)
                store = Store(root / 'data')
                files = FilesystemTools(root, cfg, store)

                def model(messages, **kwargs):
                    names = {tool['function']['name'] for tool in kwargs['tools']}
                    if chat.model.call_count == 1 and existing != 'active':
                        self.assertIn('quest_update', names)
                        if not existing:
                            return _tool_message(('create', 'quest_update', create)), 20, 5, 0
                        marker = 'Current long-task state: '
                        body = next(m['content'] for m in messages if marker in str(m.get('content')))
                        task, _ = json.JSONDecoder().raw_decode(body.split(marker, 1)[1])
                        update = dict(action='update', task_id=task['task_id'], status='active')
                        return _tool_message(('resume', 'quest_update', update)), 20, 5, 0
                    self.assertIn(create['title'], str(messages))
                    self.assertIn('scribble', names)
                    row = next(r for r in desktop_records(chat)['records'] if r.get('source') == 'long_task_update')
                    self.assertEqual(row['state'], 'active')
                    status, _ = edit_desktop_record(chat, dict(id=row['id'], state='paused', expected_revision=row['revision']))
                    self.assertEqual(status, 200)
                    return _tool_message(('write', 'scribble', {'path': 'lab/progress.html', 'content': 'draft'})), 20, 5, 0

                chat = Chat(cfg, store, Budget(store), Mock(side_effect=model), **file_tool_options(files))
                self.addCleanup(chat.mcp_services.close)
                activity = ActivityState(store.root / cfg.id / 'resident-state.json')
                activity.set(True)
                controller = AutonomyController(chat, Hub('Test', activity))
                if existing:
                    chat.long_tasks.invoke('quest_update', {**create, 'status': existing})
                    goal = chat.long_tasks.read()
                    goal['updated_at'] = (datetime.now().astimezone() - timedelta(days=4)).isoformat()
                    chat.long_tasks._save(goal, {})
                    view = json.loads(chat.long_tasks.invoke('quest_check', {})[0])
                    self.assertEqual((view['status'], view['updated_at']), (existing, goal['updated_at']))
                    self.assertIn(create['title'], controller._context().memory_query)
                controller.run()
                self.assertEqual(chat.long_tasks.read()['status'], 'paused')
                self.assertFalse((files.lab / 'progress.html').exists())
                self.assertEqual(controller.rows[-1]['result'], '被打断')
                self.assertEqual(chat.model.call_count, 1 if existing == 'active' else 2)

    def test_long_previous_wake_tool_list_does_not_block_the_next_wake(self):
        tools = [{'tool': 'read_notes', 'path': 'lab/' + 'x' * 150 + str(i), 'state': '成功'} for i in range(120)]
        self.store.append('test/autonomy.jsonl', {
            'started_at': '2099-01-01T00:00:00+00:00', 'finished_at': '2099-01-01T00:01:00+00:00',
            'decision': 'd', 'reason': 'r', 'tools': tools, 'lab_files_changed': [], 'result': '完成',
            'result_reason': 'ok', 'current_focus': 'f', 'next_step': 'n', 'cost_cny': '0'})
        context = AutonomyController(self.chat, self.hub)._context().text
        self.assertIn('activity_id', context)
        self.assertNotIn('lab/' + 'x' * 150, context)
        card, = json.loads(activity_history(self.store, self.cfg, 1))['items']
        self.assertEqual(card['activity_id'], 'autonomy:2099-01-01T00:00:00+00:00')
        self.assertLessEqual(len(context.encode('utf-8')), 32 * 1024)

    def test_large_receipt_cannot_erase_confirmed_write_when_recovering(self):
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 4, 'max_output_tokens': 50})
        cfg.models.save({"builtin_overrides": {"fake": {"max_input_tokens": 6500}}})
        write = ('write', 'scribble', {'operation': 'append', 'path': 'lab/progress.md', 'content': 'confirmed'})
        calls = _tool_message(('read', 'read_notes', {'path': 'lab/source.md'}), write)
        model = Mock(side_effect=[(calls, 100, 20, 0), RuntimeError('fixture lost reply')])
        target = self.root / 'confirmed-progress.md'
        def invoke(name, args, approval, *, should_stop=None):
            if name == 'read_notes':
                return 'x' * 6000, '成功', 'lab/source.md'
            with target.open('a', encoding='utf-8') as stream:
                stream.write('confirmed\n')
            return 'receipt' * 1800, '成功', 'lab/progress.md'
        tools = _fake_tools('read_notes', 'scribble')
        tools.invoke.side_effect = invoke
        chat = Chat(cfg, self.store, self.budget, model, tools=_directory(tools), output=lambda _: None)
        controller = AutonomyController(chat, self.hub)
        run_id = self.budget.clock()
        chat.bg = BackgroundContext(run_id=run_id)
        controller.active_path.parent.mkdir(parents=True, exist_ok=True)
        controller.active_path.write_text(json.dumps({'started_at': run_id}), encoding='utf-8')
        with self.assertRaises(RequestFailed):
            chat.send('synthetic read and append', autonomy=True)
        row = self.store.read('test/tools.jsonl')[-1]
        self.assertEqual((row['state'], row['result_state'], row['fact_status']), ('成功', '已截断', 'succeeded'))
        cfg.models.save({"builtin_overrides": {"fake": {"max_input_tokens": 12000}}})
        store = Store(self.store.root)
        restarted = Chat(cfg, store, Budget(store), model, tools=_directory(tools), output=lambda _: None)
        recovered = AutonomyController(restarted, self.hub)
        self.assertEqual(recovered.status()['activity_history'][-1]['result'], '被打断')
        self.assertIn('lab/progress.md', recovered._context().text)
        self.assertEqual(recovered.rows[-1]['lab_files_changed'], ['lab/progress.md'])
        receipt = recovered.rows[-1]['tools'][-1]
        self.assertEqual((receipt['state'], receipt['result_state']), ('成功', '已截断'))
        model.side_effect = [(_tool_message(write), 100, 20, 0), (_text_message('Done.'), 120, 10, 0)]
        self.activity.set(True)
        recovered.run()
        self.assertEqual(model.call_count, 4, recovered.rows[-1])
        self.assertIn('already succeeded', next(m['content'] for m in model.call_args.args[0] if m['role'] == 'tool'))
        self.assertEqual(self.store.read('test/tools.jsonl')[-1]['state'], '已存在')
        self.assertEqual(target.read_text(encoding='utf-8'), 'confirmed\n')
        self.assertEqual(tools.invoke.call_count, 2)

    def test_an_interrupted_wake_keeps_its_own_tool_snapshot(self):
        self.activity.set(True)
        own = {'tool': 'scribble', 'state': '成功', 'path': 'lab/a.txt', 'lab_outputs': ['lab/a.txt']}
        other = {'tool': 'read_file', 'state': '成功', 'path': 'other.txt'}

        def send(*args, **kwargs):
            # The turn ran one tool on its own TurnState, then a concurrent chat turn replaced
            # chat.turn before this wake failed.
            from veil.chat.turn import TurnState
            wake_turn = TurnState(autonomy=True)
            wake_turn.tool_summaries = [own]
            self.chat.bg.turn = wake_turn
            chat_turn = TurnState(autonomy=False)
            chat_turn.tool_summaries = [other]
            self.chat.turn = chat_turn
            raise RequestFailed('synthetic provider failure')

        self.chat.send = send
        self.controller.run()
        record = self.controller.rows[-1]
        self.assertEqual([own], record['tools'])
        self.assertEqual(['lab/a.txt'], record['lab_files_changed'])

    def test_failed_wake_without_snapshot_does_not_claim_another_turns_tools(self):
        self.activity.set(True)
        other = {'tool': 'scribble', 'state': '成功', 'path': 'other.txt'}

        def send(*args, **kwargs):
            self.chat.turn.tool_summaries = [other]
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

        chat = Chat(cfg, self.store, self.budget, model, tools=_directory())
        root = self.root / 'stickers'
        chat.sticker_library = StickerLibrary(root)
        original = chat.sticker_library.add_bytes('own', 'draft', TINY_PNG,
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
        self.hub.input_coordinator.set_composing(True)
        self.chat.output = self.hub.output
        self.chat.sticker_library = StickerLibrary(self.root / 'stickers')
        self.chat.sticker_library.add_bytes('dogs', 'hello', TINY_PNG, create_pack=True)
        self.hub.media.root = self.root / 'media'
        self.hub.media.root.mkdir()
        file_bytes = b'synthetic notes'
        self.chat.attachment_reader = lambda name: {**inspect_attachment(name, file_bytes), 'data': file_bytes}
        self.chat.attachment_saver = self.hub.media.save_attachment
        expected = ['first line', 'second line', '[表情包：dogs/hello]', 'sticker caption', 'attached']

        def send_while_composing(*args, **kwargs):
            self.chat.turn.autonomy = True
            self.chat.turn.record_memory_receipt(self.chat.bg.run_id, {'fictional-memory': 'search'})
            for n, payload in enumerate(({'text': 'first line\nsecond line', 'done': True},
                                         {'sticker': 'dogs/hello', 'text': 'sticker caption'},
                                         {'file': 'notes.txt', 'text': 'attached'})):
                for _ in range(2):
                    result, state, _tool = bubbles.send_message(self.chat,
                        json.dumps(payload), self.chat.bg.run_id, f'call-{n}')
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
            self.chat.turn.memory_kinds.clear()
            self.hub.input_coordinator.set_composing(False)
            self.hub.next_calendar_poll = float('inf')
            with patch.object(self.hub.input_coordinator, 'take', side_effect=(None, EOFError)):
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
        self.hub.input_coordinator.set_composing(True)
        self.chat.turn.autonomy = True
        self.chat.bg = BackgroundContext(run_id='wake-before-batch', composing_active=self.hub.is_user_composing)
        self.assertEqual(bubbles.send_message(self.chat, '{"text": "held"}', 'wake', 'tool')[1], '已暂缓')
        self.chat.turn.autonomy = False

        self.hub.input_coordinator.enqueue(ChatInput('first', None))
        self.hub.input_coordinator.enqueue(ChatInput('second', None))
        self.hub.input_coordinator.set_composing(False)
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
        self.hub.input_coordinator.set_composing(True)
        self.chat.turn.autonomy = True
        self.chat.bg = BackgroundContext(run_id='wake-1', composing_active=self.hub.is_user_composing)
        self.assertEqual(bubbles.send_message(self.chat, '{"text": "queued"}', 'reply', 'tool')[1], '已暂缓')
        self.assertTrue(self.hub.stop_turn('all'))
        self.hub.input_coordinator.set_composing(False)
        self.hub._flush_autonomy_messages()
        self.assertEqual(self.store.read(self.chat.path), [])

    def test_queued_bubble_survives_request_failed(self):
        self.activity.set(True)
        self.hub.is_user_composing = lambda: True
        self.chat.output = self.hub.output

        def fail_after_defer(*args, **kwargs):
            self.chat.turn.autonomy = True
            bubbles.send_message(self.chat,
                json.dumps({'text': '差点没说出的念头'}),
                self.chat.bg.run_id,
                'call-defer-fail',
            )
            raise RequestFailed('synthetic provider failure')

        self.chat.send = fail_after_defer
        self.controller.run()
        self.chat.outbox.flush()
        self.assertEqual([r['content'] for r in self.store.read(self.chat.path)], ['差点没说出的念头'])


    def test_autonomous_wake_confirms_memory_delivery_instead_of_rolling_back(self):
        memory = Mock()
        memory.context.return_value = []
        memory.bind_recall_request.side_effect = lambda req_id: req_id
        chat = Chat(self.cfg, self.store, self.budget, self.model, memory=memory)
        note = chat.life_records.write({
            'kind': 'note', 'title': 'Collect parcel', 'date': datetime.now().astimezone().date().isoformat(),
        }, 'user')
        self.model.return_value = ('Autonomous summary.', 100, 20, 0)
        controller = AutonomyController(chat, self.hub)
        self.activity.set(True)
        controller.run()
        self.assertIn('Collect parcel [today]', str(self.model.call_args.args[0]))
        self.assertIn('Collect parcel (today)', memory.context.call_args.args[0])
        self.assertEqual(memory.confirm_delivery.call_count, 1)
        self.assertEqual(memory.rollback_recall.call_count, 0)

        chat.life_records.write({'id': note['id'], 'state': 'completed'}, 'user')
        controller.run()
        self.assertEqual(memory.context.call_count, 2)
        self.assertNotIn('Collect parcel [today]', str(self.model.call_args.args[0]))
        self.assertNotIn('Collect parcel (today)', memory.context.call_args.args[0])

    def test_failed_wake_before_send_does_not_leak_previous_turn_stop_reason_or_model(self):
        self.activity.set(True)
        self.chat.turn.tool_stop_reason = 'stale_stop_from_previous_turn'
        self.chat.turn.actual_model = {'model': 'stale-model-x', 'label': 'StaleModel'}
        with patch.object(self.controller, '_context', side_effect=RequestFailed('prep failed')):
            self.controller.run()
        record = self.controller.rows[-1]
        self.assertEqual(record['result'], '失败')
        self.assertNotIn('stale_stop_from_previous_turn', record['result_reason'])
        self.assertEqual(record['model'], '')


if __name__ == '__main__':
    unittest.main()
