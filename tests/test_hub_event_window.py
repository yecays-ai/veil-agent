"""Ticket 206: the page's live event list is bounded; ids stay unique and ordered; cursors keep working."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from veil.core.veil_agent import ActivityState, Store
from veil.server import web_agent
from veil.server.chat_timeline import restore_chat_timeline
from veil.server.web_agent import Hub


class HubEventWindowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / 'data')
        self.hub = Hub('Test', ActivityState(self.store.root / 'resident-state.json'))

    def fill(self, count):
        return [self.hub.push('assistant', f'fictional {i}') for i in range(count)]

    def test_connected_page_keeps_receiving_without_loss_or_duplicates(self):
        cursor, seen = 0, []
        for i in range(web_agent.MAX_LIVE_EVENTS * 2):
            self.hub.push('user', f'fictional {i}')
            if i % 97 == 0:
                fresh = self.hub.events_after(cursor)
                seen += [e['id'] for e in fresh]
                cursor = fresh[-1]['id'] if fresh else cursor
        seen += [e['id'] for e in self.hub.events_after(cursor)]
        self.assertEqual(seen, list(range(1, web_agent.MAX_LIVE_EVENTS * 2 + 1)))
        window = self.hub.events_after(0)
        self.assertLessEqual(len(window), web_agent.MAX_LIVE_EVENTS + web_agent.EVENT_TRIM_SLACK)
        self.assertEqual(window, self.hub.events_after(5))
        self.assertEqual([e['id'] for e in window], seen[-len(window):])
        self.assertEqual(self.hub.events_after(seen[-1]), [])

    def test_pending_approval_survives_trimming(self):
        approval = self.hub.push('approval', 'allow this fictional action?')
        self.hub.pending = approval
        self.fill(web_agent.MAX_LIVE_EVENTS + web_agent.EVENT_TRIM_SLACK + 5)
        ids = [e['id'] for e in self.hub.events_after(0)]
        self.assertEqual(ids[0], approval)
        snapshot = self.hub.snapshot(approval, compact=True)
        self.assertTrue(snapshot['event_gap'])
        self.assertEqual(ids, [e['id'] for e in snapshot['events']])
        self.assertFalse(self.hub.snapshot(ids[1] - 1, compact=True)['event_gap'])
        self.assertFalse(self.hub.snapshot(0, compact=True)['event_gap'])
        self.assertEqual(ids, sorted(ids))
        self.assertLessEqual(len(ids), web_agent.MAX_LIVE_EVENTS + web_agent.EVENT_TRIM_SLACK + 1)
        self.hub.pending = None
        self.fill(web_agent.EVENT_TRIM_SLACK + 5)
        self.assertNotIn(approval, [e['id'] for e in self.hub.events])

    def fake_chat(self, *messages):
        return SimpleNamespace(store=self.store, cfg=SimpleNamespace(id='test'), history_events=[
            {'role': 'user', 'message_id': key, 'request_id': request, 'content': key,
             'time': '2026-12-10T22:00:00+00:00'} for key, request in messages])

    def processing(self, *rows):
        for row in rows:
            self.store.append('test/message-processing.jsonl', row)

    def errors(self):
        return [event for event in self.hub.events if event['kind'] == 'error']

    def test_only_latest_user_failure_returns_to_chat(self):
        self.processing(dict(batch_id='b1', request_id='r1', state='failed', reason='第一轮接口失败。'),
                        dict(batch_id='b2', request_id='r2', state='failed', reason='第二轮接口失败。'))
        restore_chat_timeline(self.hub, self.fake_chat(('b1', 'r1'), ('b2', 'r2')))
        self.assertEqual([(event['request_id'], event['text']) for event in self.errors()],
                         [('r2', '第二轮接口失败。')])

    def test_restores_ordinary_tool_receipts_without_steered_ids(self):
        chat = self.fake_chat(('b1', 'r1'))
        for cid, rid, state, extra in (
            ('c1', 'r1', '进行中', {}), ('c1', 'r1', '成功', {}),
            ('c2', 'r2', '成功', {'chat_message_ids': ['b1'], 'autonomy_run_id': 'steered'}),
            ('c3', 'r1', '成功', {'autonomy_run_id': 'private'}),
            ('c4', 'unrelated', '成功', {}),
        ):
            self.store.append('test/tools.jsonl', dict(call_id=cid, request_id=rid,
                tool='fixture_tool', path=cid, state=state, time='2026-12-10T22:00:01+00:00', **extra))
        restore_chat_timeline(self.hub, chat)
        traces = [e for e in self.hub.events if e['kind'] == 'trace']
        self.assertEqual([(e['request_id'], e['trace']) for e in traces], [('r1', 'tool'), ('r2', 'tool')])
        self.assertTrue(all(e['history'] for e in traces))

    def test_failure_already_followed_by_a_reply_is_not_restored(self):
        self.processing(dict(batch_id='b1', request_id='r1', state='failed', reason='旧失败。'),
                        dict(batch_id='b2', request_id='r2', state='replied'))
        restore_chat_timeline(self.hub, self.fake_chat(('b1', 'r1'), ('b2', 'r2')))
        self.assertEqual(self.errors(), [])

    def test_latest_pending_batch_is_reported_once_as_interrupted(self):
        self.processing(dict(batch_id='b1', request_id='r1', state='replied'),
                        dict(batch_id='b2', state='pending'))
        restore_chat_timeline(self.hub, self.fake_chat(('b1', 'r1'), ('b2', None)))
        self.assertEqual([(event['request_id'], event['text']) for event in self.errors()],
                         [('b2', '上一轮回复在生成中被中断，没有完成。')])

    def test_restored_pending_batch_distinguishes_already_delivered_bubbles(self):
        chat = self.fake_chat()
        chat.history_events = [
            {'role': 'user', 'message_id': 'm1', 'request_id': 'r1', 'time': '2026-12-10T22:00:00+00:00', 'content': 'question'},
            {'role': 'assistant', 'message_id': 'm2', 'request_id': 'r1', 'time': '2026-12-10T22:00:00+00:00', 'content': 'partial answer'},
        ]
        self.processing(dict(batch_id='m1', state='pending'))
        restore_chat_timeline(self.hub, chat)
        self.assertEqual(self.errors()[0]['request_id'], 'r1')
        self.assertIn('已发出的消息保留', self.errors()[0]['text'])

    def test_scheduled_success_and_recovery_do_not_hide_or_add_chat_errors(self):
        self.processing(dict(batch_id='b1', request_id='r1', state='failed', reason='聊天接口失败'),
                        dict(batch_id='reply_later:1', state='replied'),
                        dict(batch_id='reply_later:2', state='failed', reason='进程中断，未完成投递'))
        restore_chat_timeline(self.hub, self.fake_chat(('b1', 'r1')))
        self.assertEqual([(event['request_id'], event['text']) for event in self.errors()],
                         [('r1', '聊天接口失败')])


if __name__ == '__main__':
    unittest.main()
