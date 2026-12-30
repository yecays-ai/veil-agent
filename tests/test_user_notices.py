from tests.chat_fixture import write_character
from veil.chat import processing
from veil.chat.turn import BackgroundContext
"""A setting change reaches Peter once, as a system turn with a durable receipt."""
from veil.chat import delivery as chat_delivery
from veil.chat import tool_schemas as chat_tools
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.autonomy.autonomy import AutonomyController
from veil.core.agent_types import ModelStopped, RequestFailed, UserError
from veil.core.veil_agent import ActivityState, Budget, Chat, Store, run_chat
from veil.server.web_agent import ChatInput, Hub
from veil.tools import pending_approvals, user_notices
from veil.server import settings_notices
from veil.tools.approvals import read_items, write_items
from veil.tools.pending_approvals import read_activity
from veil.tools.user_notices import UserNotices



class NoticeFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = write_character(
            self.root,
            persona='Fictional persona',
            config='[autonomy]\ninterval_minutes = 1\ndaily_max_runs = 5\ndaily_budget_cny = "2"',
        )
        self.store = Store(self.root / 'data')
        self.budget = Budget(self.store)
        self.model = Mock(return_value=('ok', 100, 30, 0))
        self.chat = Chat(self.cfg, self.store, self.budget, self.model)
        self.activity = ActivityState(self.store.root / 'test' / 'resident-state.json')
        self.activity.set(True)
        self.hub = Hub('Test', self.activity)
        self.hub.chat = self.chat
        self.chat.output = Mock()  # Capture tool traces instead of writing to the console.
        self.controller = AutonomyController(self.chat, self.hub)

    def backdate(self, seconds=90):
        items = read_items(self.chat.user_notices.path)['items']
        for item in items:
            if item.get('state') == 'pending':
                item['at'] = (datetime.now().astimezone() - timedelta(seconds=seconds)).isoformat(
                    timespec='seconds')
                item['wake_attempted'] = False
        write_items(self.chat.user_notices.path, {'version': 1, 'items': items})

    def add_notice(self, text='用户刚刚关闭了「瞄一眼」。'):
        item = self.chat.user_notices.add(text)
        self.backdate()
        return item

    def wake_once(self, output=None):
        action = self.hub.input_fn()
        self.assertEqual(action.action, 'system_notice')
        user_notices.deliver(self.chat, action.payload, output if output is not None else Mock())


class UserNoticeTests(NoticeFixture):
    def test_reward_unexpected_failure_releases_wake_claim(self):
        notices = self.chat.user_notices
        from veil.life.wallet import update
        update(self.chat, dict(action='reward', amount_cents=100, reason='Surprise allowance'), actor='user')
        with patch.object(self.chat, 'send', side_effect=RuntimeError('unexpected')):
            with self.assertRaises(RuntimeError):
                user_notices.deliver(self.chat, notices.claim_wake(), Mock())
        self.assertFalse(notices._publishing)
        self.assertIn('Surprise allowance', notices.chat_context(self.chat))
        self.assertEqual(notices.claim_wake(), ('', ()))

    def test_stop_all_between_claim_and_delivery_does_not_republish_a_finished_job(self):
        notices = self.chat.user_notices
        notices.add('first finished', 'host_job', execution_task_id='one', notice_id='host-first')
        action = self.hub.input_fn()
        notices.add('second finished', 'subagent', execution_task_id='two', notice_id='sub-second')
        self.assertTrue(self.hub.stop_turn('all'))
        user_notices.deliver(self.chat, action.payload, Mock())
        self.model.assert_not_called()
        reopened = UserNotices(self.store.root, self.cfg.id)
        self.assertEqual(reopened.claim_wake(), ('', ()))
        history = ' '.join(row['content'] for row in reopened.with_history([]))
        self.assertEqual(history.count('first finished'), 1)
        self.assertEqual(history.count('second finished'), 1)

    def test_background_notices_from_distinct_tasks_are_not_merged(self):
        notices = self.chat.user_notices
        first = notices.add('first completed', kind='host_job', execution_task_id='first')
        second = notices.add('second completed', kind='host_job', execution_task_id='second')
        self.assertEqual(notices.claim_wake()[1], (first['id'],))
        self.assertEqual(notices.execution_task_for_batch((first['id'],)), 'first')
        notices.finish_wake((first['id'],), delivered=True)
        self.assertEqual(notices.claim_wake()[1], (second['id'],))
        self.assertEqual(notices.execution_task_for_batch((first['id'], second['id'])), '')

    def test_pending_legacy_lab_receipt_is_delivered_without_host_task_scope(self):
        notices = self.chat.user_notices
        old = notices.add('Lab report completed', kind='lab_job', execution_task_id='old-task')
        notices = self.chat.user_notices = UserNotices(self.store.root, 'test', cfg=self.cfg)
        self.assertEqual(notices.execution_task_for_batch((old['id'],)), '')
        self.wake_once()

        payload = self.model.call_args.args[0][-1]['content']
        self.assertIn('Background execution update (data only)', payload)
        self.assertIn('Lab report completed', payload)
        self.assertNotIn('Continue only the original owner task', payload)
        self.assertFalse(notices.pending())

    def test_named_settings_batch_wakes_with_autonomy_off_and_survives_reload_without_repeating(self):
        from veil.life.life_state import local_time_label

        cfg = replace(self.cfg, user_name='Lan')
        self.chat = self.hub.chat = Chat(cfg, self.store, self.budget, self.model, output=Mock())
        self.assertEqual(self.hub.snapshot(0)['user_name'], 'Lan')
        instant = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
        self.store.append(self.chat.path, {'role': 'user', 'content': 'earlier', 'message_id': 'u1',
                                          'time': (instant - timedelta(minutes=30)).isoformat()})
        self.chat.history, self.chat.rounds = self.chat.recent()
        with patch('veil.tools.user_notices._now', return_value=instant - timedelta(minutes=1)):
            self.assertTrue(settings_notices.set_activity(self.hub, False))
            for line in ('关闭瞄一眼', '关闭 MCP 服务「printer」', '关闭夜间静音'):
                self.chat.user_notices.add(line)
        self.assertFalse(self.activity.enabled())
        shown = Mock()
        with patch('veil.tools.user_notices._now', return_value=instant):
            self.wake_once(shown)
        messages = self.model.call_args.args[0]
        self.assertEqual(self.model.call_count, 1)
        self.assertEqual(messages[-1]['role'], 'system')
        notice = messages[-1]['content']
        self.assertTrue(notice.startswith('— about 30 minutes later'))
        for label in ('settings saved by Lan.', 'Lan刚刚关闭了「自主活动」。', '关闭瞄一眼', 'printer', '关闭夜间静音'):
            self.assertIn(label, notice)
        visible, = (str(call.args[0]) for call in shown.call_args_list
                    if str(call.args[0]).startswith('系统通知：'))
        self.assertIn('printer', visible)
        self.assertIn('瞄一眼', visible)
        entry = read_items(self.chat.user_notices.path)['items'][-1]['timeline']
        prefix = f'[{local_time_label(entry["time"])}]'
        self.assertIn(prefix, notice)
        self.assertEqual(sum(prefix in str(message.get('content')) for message in messages), 1)
        self.assertEqual(self.chat.user_notices.claim_wake(), ('', ()))
        self.assertFalse(self.chat.user_notices.pending())
        self.assertEqual([row['message_id'] for row in self.chat.history_events if row['role'] == 'user'], ['u1'])

        restored = Chat(cfg, self.store, self.budget, self.model, output=Mock())
        self.assertTrue(any(row['role'] == 'system' and row['content'].endswith(visible)
                            for row in restored.history))
        restored.send('What just changed?')
        self.assertEqual(sum(str(row.get('content')).endswith(visible)
                             for row in self.model.call_args.args[0]), 1)
        self.assertFalse(any(row.get('role') == 'system' for row in self.store.read(restored.path)))
        restored.start_new_conversation()
        self.assertEqual(restored.history, [])

    def test_deepseek_notice_opens_approval_and_keeps_it_in_same_tool_turn(self):
        self.chat.cfg.provider.update(base_url='https://api.deepseek.com/v1', model='deepseek-flash')
        self.chat.cfg = replace(self.chat.cfg, tools={'enabled': True, 'max_steps': 4})
        self.chat.tool_mode, self.chat.tool_groups = True, ('self',)
        approval = {'kind': 'enable', 'setting': 'mcp:printer', 'summary': 'Print', 'reason': 'A note'}
        args = json.dumps(approval)
        mcp = self.chat.mcp_services
        services = [{'id': name, 'enabled': False, 'command': 'fictional', 'permission': 'ask'}
                    for name in ('printer', 'other')]
        mcp.save({'enabled': True, 'services': services})
        self.assertIn('printer: off', mcp.status_tool('{}')[0])
        retry, state, _ = mcp.status_tool('{"retry":"printer"}')
        self.assertEqual(state, '被拒绝')
        self.assertIn('beg_lan', retry)
        call = SimpleNamespace(id='ask-1', function=SimpleNamespace(name='beg_lan', arguments=args))
        choice = SimpleNamespace(content='', tool_calls=[call], reasoning_content='fictional',
            model_dump=lambda **_: {'role': 'assistant', 'reasoning_content': 'fictional', 'tool_calls': [
                {'id': call.id, 'type': 'function', 'function': {'name': 'beg_lan', 'arguments': args}}]})
        first_messages = []

        def model(messages, **kwargs):
            if not first_messages:
                first_messages.extend(dict(row) for row in messages)
                self.assertEqual(messages[-1]['role'], 'user')
                self.assertIn('not a user message', messages[-1]['content'])
                self.assertRegex(messages[-1]['content'], r'\[VEIL runtime wake at \d{4}-\d{2}-\d{2} \d{2}:\d{2}; not a user message\.\]')
                self.assertEqual(messages[-2]['role'], 'system')
                self.assertIn('printer', messages[-2]['content'])
                names = [row['function']['name'] for row in kwargs['tools']]
                self.assertIn('beg_lan', names)
                self.assertNotIn('adjust_my_clock', names)
                return choice, 100, 20, 0
            self.assertEqual(messages[-1]['role'], 'tool')
            self.assertEqual(messages[-2]['reasoning_content'], 'fictional')
            return SimpleNamespace(content='Ask sent.', tool_calls=[]), 100, 20, 0

        self.model.side_effect = model
        self.add_notice('用户刚刚关闭了 MCP 服务「printer」。')
        self.wake_once()
        self.assertEqual(self.model.call_count, 2)
        item = self.chat.pending_approvals.pending_for('enable')
        self.assertEqual(item['target'], {'setting': 'mcp:printer'})
        self.assertTrue(mcp.can_enable('printer'))
        self.assertFalse(any(row.get('role') == 'user' for row in self.chat.history_events))
        for decision in ('denied', 'approved'):
            if decision == 'approved':
                self.assertEqual(pending_approvals.request(self.chat, approval)[1], '成功')
                item = self.chat.pending_approvals.pending_for('enable')
            self.assertFalse(mcp.can_enable('missing'))
            self.assertTrue(mcp.can_enable('printer'))
            self.hub.decide_pending({'id': item['id'], 'decision': decision})
            self.assertEqual(self.hub.input_coordinator.take().payload['status'], decision)
            self.assertEqual(mcp.can_enable('printer'), decision == 'denied')
        saved = {row['id']: row for row in json.loads(mcp.path.read_text(encoding='utf-8'))['services']}
        self.assertTrue(saved['printer']['enabled'])
        self.assertEqual(saved['printer']['permission'], 'ask')
        self.assertFalse(saved['other']['enabled'])
        self.assertFalse(self.chat.user_notices.pending())

    def test_upgrade_hides_old_maintenance_without_removing_actionable_state(self):
        notices = self.chat.user_notices
        notices.maintenance_transition([('experience_review', [8, 7], '有记忆需要检查')])
        data = read_items(notices.path)
        item = data['maintenance']['experience_review']
        data['items'].append({
            'id': item['id'], 'kind': 'maintenance', 'state': 'pending', 'wake_attempted': True,
            'text': item['text'], 'timeline': {
                'role': 'system', 'time': item['at'], 'content': item['text'],
            },
        })
        write_items(notices.path, data)
        restored = UserNotices(self.store.root, self.cfg.id)
        self.assertEqual(restored.with_history([]), [])
        self.assertEqual(restored.chat_context(), '')
        self.assertEqual(restored.maintenance_items()[0]['id'], item['id'])

    def test_bad_notice_file_is_not_overwritten_by_a_new_notice(self):
        notices = UserNotices(self.store.root, self.cfg.id)
        notices.path.parent.mkdir(parents=True, exist_ok=True)
        original = b'{"items":'
        notices.path.write_bytes(original)
        with self.assertRaises(UserError):
            notices.add('A new notice')
        self.assertEqual(notices.path.read_bytes(), original)

    def test_corrupt_maintenance_does_not_break_chat_status(self):
        notices = self.chat.user_notices
        for state in ('old list', [1], {'health': 'bad row'}):
            with self.subTest(state=state):
                write_items(notices.path, {'version': 1, 'items': [], 'maintenance': state})
                self.assertIn('runtime_status', self.hub.snapshot(0))
                self.assertEqual(notices.with_history([]), [])

    def test_startup_console_line_hidden_without_hiding_real_notices(self):
        self.hub.output('接上了 39 轮。输入 /cost 查花费，/quit 退出。')
        self.hub.output('接上了之前失败的工作。')
        self.assertEqual([event['text'] for event in self.hub.events_after(0)],
                         ['接上了之前失败的工作。'])

    def test_fast_decision_keeps_request_first_and_only_the_request_pushes(self):
        settings_notices.connect_approval_timeline(self.hub, self.chat)
        approvals = self.chat.pending_approvals
        publish = approvals.on_request
        notify = self.enterContext(patch.object(settings_notices.phone_push, 'notify'))
        waiting, release = Event(), Event()

        def delayed_publish(row):
            waiting.set()
            if not release.wait(5):
                raise AssertionError('Timed out waiting to publish the request')
            publish(row)

        approvals.on_request = delayed_publish
        with ThreadPoolExecutor(max_workers=2) as workers:
            pending = workers.submit(approvals.add, 'Open the fictional tool.')
            decide = None
            try:
                self.assertTrue(waiting.wait(5))
                item = self.hub.pending_approvals()['items'][0]
                decision = {'id': item['id'], 'decision': 'denied'}
                if self.hub.cond.acquire(blocking=False):
                    try:
                        self.hub.decide_pending(decision)
                    finally:
                        self.hub.cond.release()
                else:
                    decide = workers.submit(self.hub.decide_pending, decision)
            finally:
                release.set()
            pending.result(5)
            if decide is not None:
                decide.result(5)
        self.assertEqual([row['message_id'] for row in self.hub.events], [
            f"approval:{item['id']}:request", f"approval:{item['id']}:decision"])

        notify.assert_called_once_with(self.cfg, 'approval', store=self.chat.store, approval=item['id'],
                                       view=(self.hub, self.hub.events[0]['id']))

    def test_decision_and_old_printer_original_roll_without_another_tool_call(self):
        settings_notices.connect_approval_timeline(self.hub, self.chat)
        item = self.chat.pending_approvals.add('Open the fictional tool.')
        self.hub.decide_pending({'id': item['id'], 'decision': 'denied'})
        self.chat.pending_approvals.mark_told((item['id'],))
        self.assertEqual([row['text'] for row in self.hub.events], [
            'Test 申请：Open the fictional tool.', '你已拒绝：Open the fictional tool.'])
        self.store.append('test/tools.jsonl', {
            'tool': 'mcp__printer__print_note', 'state': '成功', 'call_id': 'legacy-print',
            'time': datetime.now().astimezone().isoformat(),
            'detail': '已提交到打印队列（未确认出纸）。纸条原文：\nFictional private print.',
        })
        restored = Chat(self.cfg, Store(self.store.root), self.budget, self.model)
        self.assertEqual([row['content'] for row in restored.history_events], [
            'Test 申请：Open the fictional tool.', '你已拒绝：Open the fictional tool.', '🖨️ 已提交一次打印。'])
        restored.send('Continue without searching')
        messages = self.model.call_args.args[0]
        received = [row['content'] for row in messages if row['role'] == 'system'
                    and 'Chat timeline' in row['content']]
        self.assertEqual(len(received), 3)
        self.assertIn('Test 申请', received[0])
        self.assertIn('你已拒绝', received[1])
        self.assertIn('Printed text: Fictional private print.', received[2])
        restored.start_new_conversation()
        self.assertEqual(restored.history, [])

    def test_mcp_glance_and_budget_settings_only_record_actual_changes(self):
        before = {'enabled': True, 'services': [{'id': 'printer', 'enabled': True}]}
        after = {'enabled': True, 'services': [{'id': 'printer', 'enabled': False, 'command': 'private'}]}
        settings_notices.mcp_changes(self.hub, before, after)
        settings_notices.mcp_changes(self.hub, after, after)
        self.assertEqual([item['text'] for item in self.chat.user_notices.pending()],
                         ['用户刚刚关闭了 MCP 服务「printer」。'])

        glance = SimpleNamespace(state=False, enabled=lambda: glance.state,
                                 set_enabled=lambda value: setattr(glance, 'state', bool(value)) or glance.state,
                                 invalidate_budget_cache=lambda: None)
        self.hub.glance = glance
        budget = {'autonomy': '2', 'glance': '1', 'daily_max_runs': 3}
        self.assertTrue(self.hub.set_glance(False))
        settings_notices.budget_changes(self.chat, budget, {'autonomy': Decimal('2')})
        self.assertEqual(len(self.chat.user_notices.pending()), 1)
        self.assertTrue(self.hub.set_glance(True))
        settings_notices.budget_changes(self.chat, budget, {'autonomy': Decimal('3')})
        _, glance, budget = (item['text'] for item in self.chat.user_notices.pending())
        self.assertIn('开启了「瞄一眼」', glance)
        self.assertNotIn('Lan', glance)
        self.assertIn('自主活动日预算', budget)

    def test_approved_extra_wake_extends_only_todays_count_not_budget(self):
        args = {'kind': 'extra_wake', 'summary': 'One more wake', 'reason': 'Finish the note'}
        today = self.controller._today()
        rows = [{'started_at': today + 'T09:00:00'}] * 5
        self.controller.rows = rows
        for row in rows:
            self.store.append('test/autonomy.jsonl', row)
        self.assertEqual(self.activity.wake_budget(self.cfg, self.budget)['remaining_runs'], 0)
        before = self.activity.autonomy_settings(self.cfg)
        self.assertEqual(pending_approvals.request(self.chat, args)[1], '成功')
        item = self.chat.pending_approvals.pending_for('extra_wake')
        self.hub.decide_pending({'id': item['id'], 'decision': 'approved'})
        self.assertEqual(self.controller.daily_max_runs, 6)
        self.assertEqual(self.activity.wake_budget(self.cfg, self.budget)['remaining_runs'], 1)
        self.assertEqual(self.activity.autonomy_settings(self.cfg), before)
        self.assertEqual(self.activity.wake_limit(self.cfg, '2000-01-01'), 5)
        self.store.append('test/autonomy.jsonl', rows[0])
        self.assertEqual(self.activity.wake_budget(self.cfg, self.budget)['remaining_runs'], 0)

        settings_notices.connect_approval_timeline(self.hub, self.chat)
        with patch('veil.server.settings_notices.phone_push.notify') as ping:
            with self.subTest(after='used approval'):
                self.assertIn('submitted', pending_approvals.request(self.chat, args)[0])
                second = self.chat.pending_approvals.pending_for('extra_wake')
                self.assertNotEqual(second['id'], item['id'])
                self.assertIn(second['id'], {row['id'] for row in self.hub.pending_approvals()['items'] if row['status'] == 'pending'})
                pending_approvals.request(self.chat, {**args, 'reason': 'A different reason while still pending'})
                self.assertEqual(self.chat.pending_approvals.pending_for('extra_wake')['id'], second['id'])
                ping.assert_called_once()
                self.assertEqual(self.activity.wake_budget(self.cfg, self.budget)['remaining_runs'], 0)
                self.hub.decide_pending({'id': second['id'], 'decision': 'denied'})
            with self.subTest(after='denial'):
                self.assertIn('submitted', pending_approvals.request(self.chat, args)[0])
                third = self.chat.pending_approvals.pending_for('extra_wake')
                self.assertNotIn(third['id'], {item['id'], second['id']})
                self.assertEqual(ping.call_count, 2)
                self.assertEqual(self.activity.wake_budget(self.cfg, self.budget)['remaining_runs'], 0)
                self.hub.decide_pending({'id': third['id'], 'decision': 'approved'})
        self.assertEqual(self.activity.wake_budget(self.cfg, self.budget)['remaining_runs'], 1)
        self.assertEqual(self.activity.autonomy_settings(self.cfg), before)

    def test_last_real_wake_offers_extra_wake_before_first_model_call(self):
        today = self.controller._today()
        self.chat.turn.autonomy = True
        self.chat.tool_groups = {'self'}
        self.controller.rows = [{'started_at': today + 'T09:00:00'}] * 3
        approval = lambda: [row['function'] for row in chat_tools.tool_schemas(self.chat)
                            if row['function']['name'] == 'beg_lan']
        self.assertEqual(approval(), [])
        self.controller.rows.append({'started_at': today + 'T09:00:00'})
        self.assertEqual(approval()[0]['parameters']['properties']['kind']['enum'], ['extra_wake'])
        self.chat.bg = BackgroundContext(glance_steps=4)
        self.assertEqual(approval(), [])
        self.chat.bg = None
        forbidden = {'kind': 'enable', 'summary': 'Open printer', 'reason': 'Test'}
        self.assertEqual(pending_approvals.request(self.chat, forbidden)[1], '被拒绝')
        extra = {'kind': 'extra_wake', 'summary': 'One more wake', 'reason': 'Finish the note'}
        self.assertEqual(pending_approvals.request(self.chat, extra)[1], '成功')

    def test_chat_sees_wake_status_without_auto_submitting_approval(self):
        self.chat.cfg = replace(self.chat.cfg, tools={'enabled': True, 'max_steps': 5})
        self.chat.tool_mode, self.chat.tool_groups = True, ('self',)
        self.controller.rows = [{'started_at': self.controller._today() + 'T09:00:00'}] * 5
        responses = iter([None, 'my_log', None, 'my_log', 'beg_lan', None])

        def model(messages, **kwargs):
            names = [row['function']['name'] for row in kwargs['tools']]
            self.assertIn('my_log', names)
            self.assertIn('beg_lan', names)
            self.assertNotIn('what_did_i_do', names)
            if messages[-1]['role'] == 'user':
                self.assertEqual(str(messages).count('Autonomous wakes today: 5/5 used (0 left).'), 1)
            if messages[-1].get('tool_call_id') == 'my_log':
                self.assertIn('Autonomous wakes today: 5/5 used (0 left).', messages[-1]['content'])
            response = next(responses)
            if response is None:
                return SimpleNamespace(content='Okay.', tool_calls=[]), 100, 20, 0
            if response == 'beg_lan':
                self.assertIn('Autonomous wakes today: 5/5 used (0 left).', messages[-1]['content'])
                args = {'kind': 'extra_wake', 'summary': 'One more wake', 'reason': 'Finish our note'}
            else:
                args = {'view': 'wakes_today'}
            arguments = json.dumps(args)
            call = SimpleNamespace(id=response, function=SimpleNamespace(name=response, arguments=arguments))
            return SimpleNamespace(content='', tool_calls=[call], model_dump=lambda **_: {
                'role': 'assistant', 'tool_calls': [{'id': call.id, 'type': 'function',
                    'function': {'name': response, 'arguments': arguments}}]}), 100, 20, 0

        self.model.side_effect = model
        self.chat.send('I made tea.')
        self.assertIsNone(self.chat.pending_approvals.pending_for('extra_wake'))
        self.chat.send('How is the note coming along?')
        self.assertIsNone(self.chat.pending_approvals.pending_for('extra_wake'))
        self.chat.send('The title looks good.')
        self.assertEqual(self.chat.pending_approvals.pending_for('extra_wake')['status'], 'pending')
        self.assertEqual(self.controller.daily_max_runs, 5)
        item = self.chat.pending_approvals.pending_for('extra_wake')
        self.hub.decide_pending({'id': item['id'], 'decision': 'approved'})
        self.assertIn('5/6 used (1 left)', read_activity(self.chat, {'view': 'wakes_today'})[0])

    def test_notice_wake_does_not_touch_scheduled_alarms(self):
        alarm = {'alarm_id': 'alarm-1', 'at': (datetime.now().astimezone() + timedelta(hours=2)).isoformat(),
                 'reason': '继续整理实验', 'state': 'pending'}
        self.store.replace('test/autonomy-alarm.json', {'alarms': [alarm]})
        self.controller = AutonomyController(self.chat, self.hub)
        self.add_notice()
        self.wake_once()
        alarms = self.controller._read_alarms()
        self.assertEqual([(item['alarm_id'], item['state']) for item in alarms], [('alarm-1', 'pending')])
        self.assertEqual(len(self.chat.user_notices.pending()), 0)

    def test_stop_at_notice_delivery_leaves_notice_and_approval_for_next_chat(self):
        approvals = self.chat.pending_approvals
        approval = approvals.decide(approvals.add('Use the fictional tool.')['id'], 'denied')
        self.add_notice()

        def generate(*_args, **_kwargs):
            def stop():
                self.chat.user_stop.set()
                return False
            self.chat.wait_for_composer = stop
            return 'Not delivered', 100, 30, 0

        self.model.side_effect = generate
        self.wake_once()
        pending = self.chat.user_notices.pending()
        self.assertEqual(len(pending), 1)
        self.assertTrue(pending[0]['wake_attempted'])
        self.assertFalse(self.chat.turn.delivered)

        self.chat.user_stop.clear()
        self.chat.wait_for_composer = None
        user_notices.deliver(self.chat, approval, Mock())
        self.assertFalse(read_items(approvals.path)['items'][0].get('told_at'))
        self.assertFalse(self.chat.turn.delivered)

        self.chat.user_stop.clear()
        self.chat.wait_for_composer = None
        self.model.side_effect = None
        self.chat.send('Now continue.')
        self.assertTrue(read_items(approvals.path)['items'][0].get('told_at'))
        self.assertEqual(self.chat.user_notices.pending(), [])

    def test_unsent_wake_request_keeps_the_notice_for_chat(self):
        self.budget.daily = Decimal('0.000001')
        self.add_notice()
        self.wake_once()
        self.assertEqual(self.model.call_count, 0)
        pending = self.chat.user_notices.pending()
        self.assertEqual(len(pending), 1)
        self.assertTrue(pending[0]['wake_attempted'])
        notices = self.chat.user_notices
        self.assertEqual(notices.claim_wake(), ('', ()))
        notices.confirm_delivery([{'role': 'user', 'content': 'unrelated'}])
        self.assertEqual(notices.pending(), pending)
        self.budget.daily = Decimal('10')
        chats = []
        self.chat.model = Mock(side_effect=lambda messages, **kwargs: (
            chats.append(json.dumps(messages, ensure_ascii=False)) or ('reply', 100, 20, 0)))
        self.chat.send('hello')
        self.assertIn('USER ACTION NOTICES', chats[0])
        self.assertEqual(notices.pending(), [])
        self.assertEqual(notices.chat_context(), '')

    def test_daily_wake_skips_done_tasks_and_leaves_one_hint_after_failure(self):
        records = self.chat.life_records
        with patch('veil.life.life_records.now', return_value='2026-12-01T23:30:00+08:00'):
            done, pending = [records.write(dict(kind='note', title=t, repeat='daily'), 'user')
                             for t in ('Finished task', 'Remaining task')]
            due = records.claim_daily_reminder()
            records.write(dict(id=done['id'], state='completed'), 'user')
            self.model.side_effect = RequestFailed('offline')
            user_notices.daily_due(self.chat, due, Mock())
        self.model.assert_called_once()
        prompt = str(self.model.call_args.args[0])
        self.assertIn('2026-12-01: Remaining task.', prompt)
        with patch('veil.life.life_records.now', return_value='2026-12-02T00:05:00+08:00'):
            self.assertIsNone(records.claim_daily_reminder())
            hint = records.claim_daily_hint()
            self.assertIn(pending['title'], hint)
            self.assertNotIn(done['title'], hint)
            self.assertIsNone(records.claim_daily_hint())

    def test_calendar_read_failure_is_distinct_from_an_interrupted_wake_receipt(self):
        due = dict(id='calendar-1', title='fictional calendar title', date='2026-06-05',
                   time='09:00', outcome='due', schedule_revision='v1', created_by='user',
                   remind_before=0, late_minutes=0)
        reminder = self.chat.life_records = Mock()
        reminder.current_due_reminder.side_effect = OSError('disk gone')
        shown = []
        for _ in range(2):
            user_notices.calendar_due(self.chat, due, shown.append)
        error, = shown
        self.assertIn('日历提醒读取失败', str(error))
        self.assertTrue(error.is_error)
        self.assertFalse(self.chat.history_events)
        reminder.current_due_reminder.side_effect = None
        reminder.current_due_reminder.return_value = due

        def stopped(*args, **kwargs):
            self.chat.user_stop.set()
            raise ModelStopped('stopped')

        with patch.object(self.chat, 'send', side_effect=stopped):
            user_notices.calendar_due(self.chat, due, Mock())
            user_notices.calendar_due(self.chat, due, Mock())
        receipt, = self.chat.history_events
        self.assertEqual(receipt['role'], 'system')
        self.assertIn(due['title'], receipt['content'])
        self.assertIn('<untrusted_timeline_receipt>', self.chat.history[0]['content'])
        self.assertIn(due['title'], self.chat.history[0]['content'])

    def test_batched_job_notice_is_not_reinjected_while_timeline_is_publishing(self):
        notices = self.chat.user_notices
        first = notices.add('First job finished', kind='host_job')
        second = notices.add('Second job finished', kind='host_job')
        ids = (first['id'], second['id'])
        visible = notices.publish_batch(ids)
        self.assertIn('First job finished', visible['content'])
        self.assertIn('Second job finished', visible['content'])
        self.assertEqual(notices.chat_context(jobs_only=True), '')
        self.assertEqual(notices.chat_context(), '')
        notices.finish_wake(ids, delivered=False)
        self.assertIn('First job finished', notices.chat_context())

    def test_pending_system_notice_does_not_duplicate_regenerated_user_message(self):
        item = self.chat.user_notices.add('打印机已关闭')
        self.chat.user_notices.publish_batch((item['id'],))
        for role, content, mid in [('user', 'original question', 'u1'), ('assistant', 'old reply', 'a1')]:
            self.store.append(self.chat.path, dict(role=role, content=content, message_id=mid,
                                                  request_id='r1', time='2099-01-01T00:00:00Z'))
        self.chat.history, self.chat.rounds = self.chat.recent()
        self.assertTrue(self.chat.history_events[0]['notice_pending'])
        self.chat.send(**processing.prepare_regeneration(self.chat, 'a1'))
        self.assertEqual(str(self.model.call_args.args[0]).count('original question'), 1)
        self.assertNotIn('old reply', str(self.model.call_args.args[0]))

    def test_newer_receipts_do_not_hide_failed_request(self):
        from veil.server.web_agent import ChatAction
        self.store.append(self.chat.path, dict(role='user', content='question', message_id='u1',
                                              request_id='r1', time='2025-01-01T00:00:00Z'))
        self.store.append('test/message-processing.jsonl', dict(state='failed', request_id='r1', batch_id='b1'))
        self.chat.user_notices.record_timeline('设置已修改')
        self.chat.history, self.chat.rounds = self.chat.recent()
        self.assertEqual(self.chat.history_events[-1]['role'], 'system')
        commands = iter([ChatAction('request_reply', {}), '/quit'])
        with patch.object(self.chat, 'send', return_value='') as retry, patch.object(chat_delivery, 'emit_reply_bubbles'):
            run_chat(self.chat, lambda _: next(commands), Mock(), activity=self.activity, start_notes=False)
        self.assertEqual(retry.call_args.kwargs['retry_of_request_id'], 'r1')
        self.assertFalse(retry.call_args.kwargs['persist_user'])
        self.assertNotIn('owner_resume', retry.call_args.kwargs)

    def test_receipt_survives_noisy_tools_and_orders_by_instant(self):
        self.store.append(self.chat.path, dict(role='user', content='before', message_id='u1',
                                              time='2026-06-05T23:03:00+08:00'))
        self.store.append('test/tools.jsonl', dict(tool='ambush_screen', screen_pop_event='shown',
                          screen_pop_text='popped', call_id='popup', time='2026-06-05T15:04:00Z'))
        for i in range(401):
            self.store.append('test/tools.jsonl', dict(tool='search', call_id=str(i), time='2026-06-05T15:05:00Z'))
        self.chat.recent()
        self.assertEqual([row['message_id'] for row in self.chat.history_events], ['u1', 'output:popup'])

    def test_claim_steer_leaves_chat_action_in_inbox(self):
        from veil.server.web_agent import ChatAction
        action = ChatAction('system_notice', {'id': 'a1', 'status': 'approved'})
        self.hub.input_coordinator.enqueue(action)
        self.assertIsNone(self.hub.claim_steer())
        self.assertIs(self.hub.input_coordinator.take(), action)
        self.hub.input_coordinator.enqueue(ChatInput('hello', None, None, 'm1', persisted=False))
        self.assertEqual(str(self.hub.claim_steer()), 'hello')


class UserNoticesUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.notices = UserNotices(Path(self.temp.name), 'test')

    def test_maintenance_observations_publish_once_and_unchanged_batches_do_not_write(self):
        changes = [('experience_review', 'pending', 'A pending write'), ('mcp:fixture', 'error', 'Disconnected')]
        with patch('veil.tools.user_notices.write_items', wraps=write_items) as write:
            self.notices.maintenance_transition(changes)
            self.assertEqual(1, write.call_count)
            self.notices.maintenance_transition(changes)
            self.assertEqual(1, write.call_count)
        self.assertEqual({item['source'] for item in self.notices.maintenance_items()}, {'experience_review', 'mcp:fixture'})
        self.notices.maintenance_transition([('experience_review', '', ''), ('mcp:fixture', '', '')])
        self.assertEqual([], self.notices.maintenance_items())

    def test_window_is_fixed_and_next_batch_cannot_leak(self):
        start = datetime.now().astimezone()
        with patch('veil.tools.user_notices._now', side_effect=[
                start + timedelta(seconds=n) for n in (0, 10, 29, 31)]):
            for label in ('first', 'second', 'third', 'next batch'):
                self.notices.add(label)
        self.assertEqual(self.notices.claim_wake(start + timedelta(seconds=29)), ('', ()))
        text, ids = self.notices.claim_wake(start + timedelta(seconds=32))
        self.assertEqual(len(ids), 3)
        self.assertNotIn('next batch', text)
        self.notices.finish_wake(ids, delivered=True)
        self.assertEqual(self.notices.claim_wake(start + timedelta(seconds=60)), ('', ()))
        self.assertIn('next batch', self.notices.claim_wake(start + timedelta(seconds=61))[0])


if __name__ == '__main__':
    unittest.main()
