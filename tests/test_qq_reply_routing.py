"""Exercise continuing QQ turns against the real local Hub and an isolated protocol server."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

from tests.qq_fixture import QQFixture, eventually
from tests.test_free_reply import _tool_message
from veil.chat.delivery import reply_later_due, request_reply, resume_problem, resume_receipt


class QQReplyRoutingTest(QQFixture):
    def sent(self):
        return [params for op, params in self.endpoint.calls if op == 'send_private_msg']

    def delay(self, text='/fictional'):
        self.script = lambda *_: _tool_message(('later', 'reply_later', {'minutes': 5, 'note': 'circle back'}))
        if text == '/fictional':
            self.endpoint.emit(1200, 130, 'Reply later on this conversation.')
        else:
            self.hub.submit(text, 'old-local-fixture')
        path = self.store.root / 'test/reply-later.json'
        eventually(path.exists)
        return path, json.loads(path.read_text(encoding='utf-8'))

    def rebind(self, *, account=1001, owner=1201):
        path = self.store.root / 'test/qq-account.json'
        config = json.loads(path.read_text(encoding='utf-8'))
        config.update(account=str(account), owner=str(owner))
        path.write_text(json.dumps(config), encoding='utf-8')
        self.endpoint.account = account
        self.restart_product()

    def test_due_and_immediate_paths_do_not_send_old_reply_to_new_owner(self):
        path, saved = self.delay()
        due = saved['pending'][0]
        self.assertEqual(due['reply_route'], ['qq', '1001', '1200'])
        self.rebind()
        self.script = None
        request_reply(self.chat, {}, self.hub.output)
        reply_later_due(self.chat, due, self.hub.output)
        self.assertFalse(self.sent())
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(any('原绑定账号已变更' in e.get('text', '') for e in self.hub.events))
        self.endpoint.emit(1201, 131, 'This is a new message for the new binding.')
        eventually(self.sent)
        self.assertEqual([p['user_id'] for p in self.sent()], [1201])

    def test_legacy_local_deferred_route_never_falls_through_to_new_qq_source(self):
        path, saved = self.delay('This message came from local.')
        saved['pending'][0].pop('reply_route')
        saved['pending'][0]['reply_source'] = None
        path.write_text(json.dumps(saved), encoding='utf-8')
        self.script = lambda *_: _tool_message(('silent', 'stay_silent', {}))
        self.endpoint.emit(1200, 132, 'Unrelated QQ note.')
        eventually(lambda: any(u.get('source') == 'qq' for u in self.store.read(self.chat.path)))
        eventually(lambda: self.chat.silent_chosen and not self.hub.busy)
        self.script = lambda *_: SimpleNamespace(content='Local reply.', tool_calls=[])
        request_reply(self.chat, {}, self.hub.output)
        self.assertFalse(self.sent())
        self.assertTrue(any(e.get('text') == 'Local reply.' for e in self.hub.events))

    def test_voice_refuses_before_synthesis_and_may_retry_with_text(self):
        self.chat.voice = Mock()
        self.chat.voice.synthesize.side_effect = AssertionError('voice on QQ must not synthesize')
        turns = []

        def script(messages, _):
            turns.append(len(turns))
            if len(turns) == 1:
                return _tool_message(('voice', 'send_message', {'voice': True, 'text': 'Fictional voice'}))
            self.assertIn('QQ voice is unavailable', str(messages))
            return SimpleNamespace(content='Fictional text reply.', tool_calls=[])

        self.script = script
        self.endpoint.emit(1200, 133, 'Say it aloud.')
        eventually(self.sent)
        self.chat.voice.synthesize.assert_not_called()
        self.assertEqual([p['message'][0]['data']['text'] for p in self.sent()], ['Fictional text reply.'])

    def test_unknown_qq_receipt_not_repeated_by_request_reply_after_restart(self):
        self.endpoint.delivery = 'unknown'
        self.endpoint.emit(1200, 135, 'This delivery will be uncertain.')
        eventually(self.sent)
        eventually(lambda: any('QQ 回执' in str(e.get('text', '')) for e in self.hub.events))
        self.restart_product()
        requests = len(self.requests)
        request_reply(self.chat, {}, self.hub.output)
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(len(self.requests), requests)
        self.assertTrue(any('没有重发' in e.get('text', '') for e in self.hub.events))
        self.endpoint.delivery = 'ok'
        self.endpoint.emit(1200, 136, 'This is new, not a retry.')
        eventually(lambda: len(self.sent()) == 2)

    def test_same_retry_preserves_original_route_for_no_user_persist_and_rebind(self):
        _, saved = self.delay()
        due = saved['pending'][0]
        origin = due['reply_origin']
        task = self.chat.paused_tasks.save_paused_task(
            self.chat,
            role='peter',
            autonomy=False,
            request_id=origin,
            goal='rest of delayed reply',
            input_text='Continue previous reply',
            completed_results=[],
            failure_reason='fixture temporary outage',
            reply_route=due['reply_route'],
            reply_origin=origin,
        )
        self.rebind(account=1002, owner=1200)
        self.script = None
        positions = len(self.requests)
        saved = self.chat.paused_tasks.paused_task(task['id'])
        self.assertEqual(saved['reply_route'], ['qq', '1001', '1200'])
        self.chat.paused_tasks.resume(self.chat, saved, self.hub.output, None, resume_problem, resume_receipt)
        self.assertEqual(positions, len(self.requests))
        self.assertFalse(self.sent())
