from veil.chat.turn import BackgroundContext

"""Exercise shell-confirmed text -> persisted glance -> repeated/reopened chat requests."""
import json
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, call

import test_chat

from veil.autonomy.glance import GlanceController
from veil.brain.recent_experiences import recent_experience_context
from veil.core.agent_types import now
from veil.core.veil_agent import ActivityState, Chat, Store
from veil.server.web_agent import Hub


class GlanceContinuityTests(unittest.TestCase):
    setUp = test_chat.ChatTests.setUp

    def shell(self, started_at, text='Caught you browsing the fictional AI forum!'):
        hub = Hub('Test', ActivityState(self.store.root / 'test/resident-state.json'))
        hub.chat = self.chat
        pop_id = 'a' * 32
        hub.screen_pop.requests[pop_id] = {
            'command': {'id': pop_id, 'text': text, 'count': 1, 'style': 'danmaku'},
            'context': ('fictional-request', 'fictional-call', 'glance:' + started_at),
            'total': None, 'created': time.monotonic(), 'failure': None, 'completed': set(),
        }
        return hub, pop_id

    def glance_row(self, started_at):
        return {
            'started_at': started_at, 'foreground': {
                'application': 'Chrome', 'title': 'Fictional AI Forum',
                'raw_uia': 'PRIVATE RAW WINDOW CONTENT'},
            'decision': 'I noticed a discussion about AI companions and made a joke.',
            'tools': [{'tool': 'ambush_screen', 'path': 'danmaku', 'state': '成功'}],
            'result': '完成', 'result_reason': 'Displayed one joke.',
        }

    def test_large_glance_keeps_actions_without_shortening_the_saved_note(self):
        activity = dict(self.glance_row(now()), note='记录' * 6000)
        self.store.replace('test/glance-last.json', {'activity': activity})
        context = recent_experience_context(self.store, self.cfg, for_autonomy=True)
        self.assertIn('ambush_screen', context)
        self.assertIn('记录', context)
        self.assertLessEqual(len(context.encode()), 18000)
        self.assertEqual(self.store.read('test/glance-last.json')[-1]['activity'], activity)

    def shown_glance(self):
        started_at = now()
        self.store.replace('test/glance-last.json', {'activity': {'started_at': started_at}})
        hub, pop_id = self.shell(started_at)
        self.assertTrue(hub.record_screen_pop_event({
            'id': pop_id, 'event': 'shown', 'style': 'danmaku', 'total': 1}))
        self.assertTrue(hub.record_screen_pop_event({
            'id': pop_id, 'event': 'finished', 'item': 1}))
        visible = [event for event in hub.events if event['kind'] == 'system']
        self.assertEqual(len(visible), 1)
        self.assertIn('瞄一眼 · 弹幕已显示：Caught you', visible[0]['text'])
        self.assertTrue(visible[0]['time'])
        self.store.replace('test/glance-last.json', {'activity': self.glance_row(started_at)})
        return started_at

    def model_context(self):
        return '\n'.join(str(message.get('content', ''))
                         for message in self.model.call_args.args[0])

    def test_reply_to_danmaku_has_exact_text_window_time_across_turns_and_restart(self):
        stamp = self.shown_glance()
        for text in ('Why did you say that?', 'What was the window?', 'Continue after restart'):
            # Real persisted Store is reopened; this is not an in-memory handoff.
            reopened = Chat(self.cfg, Store(self.store.root), self.budget, self.model)
            reopened.send(text)
            context = self.model_context()
            for fact in (stamp, 'Caught you browsing the fictional AI forum!',
                         'Fictional AI Forum', 'AI companions', 'danmaku dismissed/finished'):
                self.assertIn(fact, context)
            self.assertEqual(context.count('Caught you browsing'), 1)
            self.assertIn('Display state:', context)
            self.assertIn('whether they were read is unknown', context)
            self.assertNotIn('No message text is stored here', context)
        self.assertNotIn('Caught you', json.dumps(self.store.read('test/chat.jsonl')))
        self.assertFalse((self.store.root / 'test/recent-experiences.json').exists())
        self.assertNotIn('PRIVATE RAW WINDOW CONTENT', context)
        tool_rows = self.store.read('test/tools.jsonl')
        self.assertEqual([row['screen_pop_text'] for row in tool_rows if row.get('screen_pop_text')],
                         ['Caught you browsing the fictional AI forum!'])
        self.assertNotIn('PRIVATE RAW WINDOW CONTENT', json.dumps(tool_rows))

    def test_confirmed_danmaku_popup_and_saved_messages_each_notify_once(self):
        from unittest.mock import patch

        from veil.autonomy import phone_push
        from veil.core.agent_types import SavedBubble

        stamp = now()
        hub, pop_id = self.shell(stamp)
        self.chat.bg = BackgroundContext(run_id='glance:' + stamp, on_message=hub.output)
        shown = {'id': pop_id, 'event': 'shown', 'style': 'danmaku', 'total': 1}
        second_pop_id = 'b' * 32
        first = hub.screen_pop.requests[pop_id]
        hub.screen_pop.requests[second_pop_id] = {
            **first, 'command': {**first['command'], 'id': second_pop_id, 'style': 'popup'},
            'context': (first['context'][0], 'another-call', first['context'][2]), 'completed': set(),
        }
        with patch.object(phone_push, 'notify') as notify:
            notify.assert_not_called()
            self.assertTrue(hub.record_screen_pop_event(shown))
            self.assertEqual([event['kind'] for event in hub.events], ['system'])
            notify.assert_called_once_with(self.cfg, 'danmaku', store=self.chat.store, view=(hub, hub.events[0]['id']))
            self.assertTrue(hub.record_screen_pop_event(shown))
            self.assertTrue(hub.record_screen_pop_event({'id': pop_id, 'event': 'finished', 'item': 1}))
            notify.assert_called_once()
            self.chat.bg.on_message(SavedBubble('Test', {'content': 'visible bubble', 'message_id': 'saved'}))
            hub.output(SavedBubble('Test', {'content': 'next ordinary bubble', 'message_id': 'saved-next'}))
            self.assertTrue(hub.record_screen_pop_event({**shown, 'id': second_pop_id, 'style': 'popup'}))
            assistant_events = [event for event in hub.events if event['kind'] == 'assistant']
            self.assertEqual([event['message_id'] for event in assistant_events], ['saved', 'saved-next'])
            self.assertEqual(notify.call_args_list, [
                call(self.cfg, 'danmaku', store=self.chat.store, view=(hub, hub.events[0]['id'])),
                *(call(self.cfg, 'chat', store=self.chat.store, view=(hub, event['id']))
                  for event in assistant_events),
                call(self.cfg, 'popup', store=self.chat.store, view=(hub, hub.events[-1]['id'])),
            ])

    def test_next_glance_replaces_old_at_start_even_if_new_observation_fails(self):
        self.shown_glance()
        cfg = replace(self.cfg, glance={'enabled': True})
        chat = Chat(cfg, self.store, self.budget, self.model)
        hub = Hub('Test', ActivityState(self.store.root / 'test/resident-state.json'))
        glance = GlanceController(chat, hub, clock=object())

        def failed_observation():
            # Old window observation must already be gone before any new observation/model call,
            # while the last shown screen message (text & time) stays retained across failed/blocked glances.
            context = recent_experience_context(self.store, cfg)
            self.assertNotIn('Caught you browsing the fictional AI forum!', context)
            self.assertNotIn('Fictional AI Forum', context)
            self.assertNotIn('AI companions', context)
            return None, None, 'Observation unavailable.'

        glance._observe = failed_observation
        glance.run()
        chat.send('What just happened?')
        context = self.model_context()
        self.assertIn('Caught you browsing the fictional AI forum!', context)
        self.assertNotIn('Fictional AI Forum', context)
        self.assertIn('Observation unavailable.', context)
        self.assertEqual(self.model.call_count, 1)

    def test_glance_does_not_send_observation_after_yield(self):
        cfg = replace(self.cfg, glance={'enabled': True})
        chat = Chat(cfg, self.store, self.budget, self.model)
        hub = Hub('Test', ActivityState(self.store.root / 'test/resident-state.json'))
        glance = GlanceController(chat, hub, clock=object())
        glance._observe = Mock(return_value=(
            {'application': 'Chrome', 'title': 'Fictional forum'},
            SimpleNamespace(image_data_uri='data:image/png;base64,aaaa'), None))
        glance.should_yield = Mock(return_value=True)
        glance.run()
        self.model.assert_not_called()
        record = self.store.read('test/glance-last.json')[-1]['activity']
        self.assertEqual((record['result'], record['visual_status'], record['cost_cny']), ('被打断', 'not_sent', '0'))
        self.assertFalse(hub.autonomy_busy)

    def test_glance_uses_its_configured_steps_instead_of_chat_steps(self):
        from tests.chat_fixture import _text_message, _tool_message
        cfg = replace(self.cfg, glance={'enabled': True, 'max_steps': 5}, tools={'enabled': True, 'max_steps': 2})
        chat = Chat(cfg, self.store, self.budget, self.model)
        hub = Hub('Test', ActivityState(self.store.root / 'test/resident-state.json'))
        glance = GlanceController(chat, hub, clock=object())
        glance._observe = Mock(return_value=({}, 'Fictional window', None))
        glance._desktop_is_open = lambda: True
        self.model.side_effect = [
            *[(_tool_message((str(i), 'thought', dict(action='create', text=f'Idea {i}'))), 20, 5, 0) for i in range(5)],
            (_text_message('Done'), 20, 5, 0)]
        glance.run()
        self.assertIn('Glance tool limit: 5', str(self.model.call_args_list[0].args[0]))
        self.assertIn('Fictional window', str(self.model.call_args_list[0].args[0]))
        self.assertEqual(len(chat.thoughts.offer(set())), 5)
        self.assertFalse(self.model.call_args.kwargs.get('tools'))

    def test_glance_can_check_its_request_without_granting_it(self):
        from tests.chat_fixture import _text_message, _tool_message
        cfg = replace(self.cfg, glance={'enabled': True, 'max_steps': 4}, tools={'enabled': True, 'max_steps': 2})
        chat = Chat(cfg, self.store, self.budget, self.model)
        hub = Hub('Test', ActivityState(self.store.root / 'test/resident-state.json'))
        glance = GlanceController(chat, hub, clock=object())
        glance._observe = Mock(return_value=({}, 'Fictional window', None))
        glance._desktop_is_open = lambda: True
        request = dict(kind='budget', activity='glance', amount_cny=1, summary='Look later', reason='Check in')
        self.model.side_effect = [
            (_tool_message(('ask', 'request_approval', request)), 20, 5, 0),
            (_tool_message(('receipts', 'my_log', dict(view='current'))), 20, 5, 0),
            (_text_message('Done'), 20, 5, 0)]
        glance.run()
        self.assertEqual(chat.pending_approvals.pending_for('budget', 'glance')['status'], 'pending')
        self.assertIn('request_approval', self.model.call_args.args[0][-1]['content'])
        self.assertEqual(chat.budget.current_grant(), 0)

    def test_stop_during_glance_does_not_report_completion(self):
        chat = Chat(replace(self.cfg, glance={'enabled': True}), self.store, self.budget, self.model)
        hub = Hub('Test', ActivityState(self.store.root / 'test/resident-state.json'))
        glance = GlanceController(chat, hub, clock=object())
        glance._observe = Mock(return_value=({}, 'Fictional window', None))
        glance._desktop_is_open = lambda: True

        def stop(*args, **kwargs):
            chat.bg.stopped = True
            return 'Finished', 100, 20, 0

        self.model.side_effect = stop
        glance.run()
        self.model.assert_called_once()
        self.assertEqual(glance.status()['glance_activity'][0]['result'], '被打断')

    def test_quiet_glance_needs_no_private_summary(self):
        chat = Chat(replace(self.cfg, glance={'enabled': True}), self.store, self.budget, self.model)
        activity = ActivityState(self.store.root / 'test/resident-state.json')
        activity.set(True)
        glance = GlanceController(chat, Hub('Test', activity), clock=object())
        glance._observe = Mock(return_value=({}, 'Quiet window', None))
        glance._desktop_is_open = lambda: True
        self.model.return_value = ('', 100, 0, 0)
        glance.run()
        self.assertEqual(glance.status()['glance_activity'][0]['result'], '完成')

    def test_glance_model_account_is_saved_but_live_uia_is_not(self):
        cfg = replace(self.cfg, glance={'enabled': True})
        chat = Chat(cfg, self.store, self.budget, self.model)
        activity = ActivityState(self.store.root / 'test/resident-state.json')
        activity.set(True)
        hub = Hub('Test', activity)
        glance = GlanceController(chat, hub, clock=object())
        glance._observe = Mock(return_value=(
            {'application': 'Chrome', 'title': 'Fictional AI Forum'},
            'y' * 9000 + ' PRIVATE RAW WINDOW CONTENT', None))
        glance._desktop_is_open = lambda: True
        self.model.return_value = ('I saw a fictional forum discussing AI companions.', 100, 20, 0)
        glance.run()
        last = glance.status()['glance_activity'][0]
        with chat.background_turn('glance:' + last['started_at'], glance_steps=1):
            request, amount = self.budget.reserve(self.cfg)
            self.budget.mark_dispatched(request)
        self.assertEqual(glance.status()['glance_activity'][0]['pending_cny'], str(amount))
        self.budget.settle(request, self.cfg, 100, 20, 0)
        latest = GlanceController(chat, hub, clock=object()).status()['glance_activity'][0]
        self.assertEqual(latest['pending_cny'], '0')
        self.assertEqual(latest['cost_cny'], str(self.budget.category_totals('test', category='glance')[0]))
        self.assertIn('PRIVATE RAW WINDOW CONTENT', self.model_context())
        self.assertIn('You may leave a private continuity note', self.model_context())
        self.chat.send('What was I reading?')
        context = self.model_context()
        self.assertIn('I saw a fictional forum discussing AI companions.', context)
        self.assertIn('Fictional AI Forum', context)
        self.assertNotIn('PRIVATE RAW WINDOW CONTENT', context)

    def test_trajectory_distinguishes_confirmed_delivery_from_glance_failure(self):
        cfg = replace(self.cfg, glance={'enabled': True})
        chat = Chat(cfg, self.store, self.budget, self.model)
        hub = Hub('Test', ActivityState(self.store.root / 'test/resident-state.json'))
        hub.chat = chat
        glance = GlanceController(chat, hub, clock=object())
        hub.glance = glance
        stamp = now()
        for state in ('成功', '结果未知', '被拒绝'):
            with self.subTest(state=state):
                row = {**self.glance_row(stamp), 'result': '失败', 'decision': '',
                       'result_reason': '停止派发。（builtin:fake:image_unsupported）',
                       'tools': [{'tool': 'ambush_your_screen', 'state': state}]}
                self.store.replace(glance.last_path, {'activity': row})
                shown = hub.snapshot(0)['glance_activity'][0]
                self.assertEqual(shown['result'], '失败')
                self.assertEqual('屏幕消息已显示' in shown['result_reason'], state == '成功')
                self.assertIn('这条模型线路未启用图片输入，后续请求没有发出', shown['result_reason'])
                self.assertNotIn('image_unsupported', shown['result_reason'])
                stored = json.loads((self.store.root / glance.last_path).read_text(encoding='utf-8'))
                self.assertEqual(stored['activity'], row)
        row = {**row, 'result': '搁置', 'tools': [], 'result_reason': '预算暂时不足'}
        self.store.replace(glance.last_path, {'activity': row})
        self.assertEqual(hub.snapshot(0)['glance_activity'][0]['result'], '搁置')

    def test_custom_old_glance_tool_recovers_only_its_own_confirmed_receipt(self):
        from veil.brain.recent_experiences import glance_activity_outcome
        stamp = now()
        row = {**self.glance_row(stamp), 'result': '失败', 'tools': [{'tool': 'custom_pop', 'state': '成功'}]}
        receipt = {'tool': 'custom_pop', 'canonical_name': 'screen_pop', 'state': '成功',
                   'request_id': 'old', 'call_id': 'pop', 'autonomy_run_id': 'glance:' + stamp}
        self.store.append('test/tools.jsonl', {**receipt, 'autonomy_run_id': 'unrelated'})
        self.assertEqual(glance_activity_outcome(row, self.cfg, self.store)['result'], '失败')
        self.store.append('test/tools.jsonl', {**receipt, 'state': '结果未确认'})
        self.assertEqual(glance_activity_outcome(row, self.cfg, self.store)['result'], '失败')
        self.store.append('test/tools.jsonl', receipt)
        result = glance_activity_outcome(row, self.cfg, self.store)
        self.assertEqual(result['result'], '失败')
        self.assertIn('屏幕消息已显示', result['result_reason'])

    def test_unconfirmed_cancelled_and_stale_display_callbacks_cannot_invent_text(self):
        stamp = now()
        self.store.replace('test/glance-last.json', {'activity': {'started_at': stamp}})
        hub, pop_id = self.shell(stamp, 'Not displayed')
        # Invalid acknowledgement and cancelled requests are never remembered as shown.
        self.assertFalse(hub.record_screen_pop_event({
            'id': pop_id, 'event': 'shown', 'style': 'popup', 'total': 1}))
        hub.screen_pop.requests[pop_id]['failure'] = 'unavailable'
        self.assertFalse(hub.record_screen_pop_event({
            'id': pop_id, 'event': 'shown', 'style': 'danmaku', 'total': 1}))
        self.assertNotIn('Not displayed', recent_experience_context(self.store, self.cfg))
        self.store.replace('test/glance-last.json', {'activity': {'started_at': '2099-01-01T00:00:00+08:00'}})
        hub.screen_pop.requests[pop_id]['failure'] = None
        hub.record_screen_pop_event({
            'id': pop_id, 'event': 'shown', 'style': 'danmaku', 'total': 1})
        self.assertNotIn('Not displayed', recent_experience_context(self.store, self.cfg))

    def test_last_glance_has_no_clock_expiry_and_does_not_cross_roles(self):
        stamp = '2020-01-01T05:35:44+08:00'
        self.store.replace('test/glance-last.json', {'activity': {'started_at': stamp}})
        self.store.replace('test/glance-last.json', {'activity': self.glance_row(stamp)})
        self.store.append('test/tools.jsonl', {'tool': 'ambush_screen', 'call_id': 'old-call',
                          'screen_pop_text': 'Old exact joke', 'screen_pop_style': 'danmaku',
                          'time': stamp, 'autonomy_run_id': 'glance:' + stamp, 'screen_pop_event': 'shown'})
        self.assertNotIn('Old exact joke', recent_experience_context(self.store, self.cfg))
        from veil.interaction import visible_tool_timeline
        rows = self.store.read('test/tools.jsonl')
        self.assertIn('Old exact joke', visible_tool_timeline(rows, '')[0]['content'])
        self.assertEqual(visible_tool_timeline(rows, '2021-01-01T00:00:00+08:00'), [])
        self.assertIsNone(recent_experience_context(self.store, SimpleNamespace(id='other-role')))
        self.assertLess(len(recent_experience_context(self.store, self.cfg).encode('utf-8')), 18000)

    def test_unreadable_snapshot_does_not_stop_chat(self):
        path = self.store.root / f'{self.cfg.id}/recent-experiences.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{broken json\n', encoding='utf-8')
        self.chat.send('Hello again')
        self.assertEqual(self.model.call_count, 1)


if __name__ == '__main__':
    unittest.main()
