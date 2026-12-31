"""Exercise continuing QQ turns against the real local Hub and an isolated protocol server."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

from tests.chat_fixture import _tool_message
from tests.qq_fixture import QQFixture, eventually
from veil.chat.reply_cadence import reply_later_due, request_reply
from veil.core.agent_types import RequestFailed
from veil.integrations.qq_history import event_key


class QQReplyRoutingTest(QQFixture):
    def sent(self):
        return [params for op, params in self.endpoint.calls if op == 'send_private_msg']

    def delay(self, text='/fictional'):
        self.script = lambda *_: _tool_message(('later', 'reply_later', {'minutes': 5, 'note': 'circle back'}), ('wait', 'stay_silent', {}))
        if text == '/fictional':
            self.endpoint.emit(1200, 130, 'Reply later on this conversation.')
        else:
            self.hub.submit(text, 'old-local-fixture')
        path = self.store.root / 'test/reply-later.json'
        eventually(lambda: path.exists() and not self.hub.busy)
        return path, json.loads(path.read_text(encoding='utf-8'))

    def rebind(self, *, account=1001, owner=1201):
        path = self.store.root / 'test/qq-account.json'
        config = json.loads(path.read_text(encoding='utf-8'))
        config.update(account=str(account), owner=str(owner))
        path.write_text(json.dumps(config), encoding='utf-8')
        self.endpoint.account = account
        self.restart_product()

    def test_rebind_skips_old_backlog_and_never_runs_its_queued_command(self):
        self.hub.request_stop()
        self.worker.join(10)
        self.assertFalse(self.worker.is_alive())
        old_history = self.qq.history
        for remote in range(900, 920):
            key = event_key('1001', '1200', 'message', remote)
            old_history.add(key, '1200', 'message', remote, 1800000000, '', [], 'pending')
        command = event_key('1001', '1200', 'message', 920)
        old_history.add(command, '1200', 'message', 920, 1800000000, '', [], 'admitted')
        self.chat.persist_incoming('/quit', command, source='qq')
        self.rebind()
        eventually(lambda: any(r.get('message_id') == command and r.get('reason') == 'qq_binding_changed'
                               for r in self.store.read('test/incoming-submissions.jsonl')))
        self.endpoint.emit(1201, 921, 'This reaches the new owner chat.')
        eventually(self.sent)
        self.assertEqual([p['user_id'] for p in self.sent()], [1201])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(self.qq.history.pending('1200')), 20)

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

    def test_due_reply_after_qq_off_uses_no_model_or_protocol(self):
        _, saved = self.delay()
        due = saved['pending'][0]
        self.chat.mcp_services.save(
            {'enabled': True, 'services': [{'id': 'qq', 'builtin': True, 'enabled': False}]}
        )
        events_before = len(self.endpoint.calls)
        self.script = None
        reply_later_due(self.chat, due, self.hub.output)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(self.endpoint.calls), events_before)
        self.assertTrue(any('QQ 已关闭，未运行' in e.get('text', '') for e in self.hub.events))

    def test_legacy_local_deferred_route_never_falls_through_to_new_qq_source(self):
        path, saved = self.delay('This message came from local.')
        saved['pending'][0].pop('reply_route')
        saved['pending'][0]['reply_source'] = None
        path.write_text(json.dumps(saved), encoding='utf-8')
        self.script = lambda *_: _tool_message(('silent', 'stay_silent', {}))
        self.endpoint.emit(1200, 132, 'Unrelated QQ note.')
        eventually(lambda: any(u.get('source') == 'qq' for u in self.store.read(self.chat.path)))
        eventually(lambda: self.chat.turn.ending == 'silent' and not self.hub.busy)
        self.script = lambda *_: SimpleNamespace(content='Local reply.', tool_calls=[])
        request_reply(self.chat, {}, self.hub.output)
        self.assertFalse(self.sent())
        self.assertTrue(any(e.get('text') == 'Local reply.' for e in self.hub.events))

    def test_modern_local_deferred_route_never_falls_through_to_new_qq_source(self):
        for source in ('desktop', 'phone'):
            self.script = lambda *_: _tool_message(('later', 'reply_later', {'minutes': 5, 'note': 'circle back'}), ('wait', 'stay_silent', {}))
            self.hub.submit('local question', 'local-' + source, source=source)
            eventually(lambda: not self.hub.busy and self.chat.turn.ending == 'silent')
            self.script = lambda *_: _tool_message(('silent', 'stay_silent', {}))
            note = 'Unrelated QQ note after ' + source
            self.endpoint.emit(1200, 150 if source == 'desktop' else 151, note)
            eventually(lambda: any(u.get('source') == 'qq' and u.get('content') == note for u in self.store.read(self.chat.path)))
            eventually(lambda: self.chat.turn.ending == 'silent' and not self.hub.busy)
            self.script = lambda *_: SimpleNamespace(content='Local reply.', tool_calls=[])
            request_reply(self.chat, {}, self.hub.output)
            self.assertFalse(self.sent())
            self.assertTrue(any(e.get('text') == 'Local reply.' for e in self.hub.events))

    def test_care_reply_is_sent_and_projected_once_on_qq(self):
        import re
        from datetime import datetime

        from tests.test_life_metrics import night
        from veil.autonomy.autonomy import AutonomyController
        from veil.life import life_care, life_metrics
        from veil.phone_activity import activity

        root = self.store.root / self.chat.cfg.id
        controller = AutonomyController(self.chat, self.hub)
        controller.set_quiet_enabled(False)
        self.hub.activity.set(True)
        stamp = datetime.now().astimezone()
        key = activity(root, 'pair', device='fixture')['key']
        activity(root, 'metrics_settings', device='fixture',
                 body={'action': 'metrics_settings', 'enabled': ['sleep'], 'care': True})
        life_care.manage(root, dict(action='create', nights=1, goal_minutes=420, time='00:00'), stamp)
        activity(root, 'report', device='fixture', key=key, body={'metrics': [night(stamp, 360)]})

        def reply(messages, tools):
            ref = re.search(r'care_ref=([a-f0-9]+)', str(messages))[1]
            return _tool_message(('care', 'bubble_up', dict(text='Six hours.', care_refs=[ref], done=True)))

        self.script = reply
        self.endpoint.emit(1200, 134, 'How did I sleep?')
        eventually(self.sent)
        eventually(lambda: not self.hub.busy)
        rows = [r for r in self.store.read(self.chat.path) if r.get('care_refs')]
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['source'], 'qq')
        def settled():
            with life_metrics.database(root) as db:
                rule = life_metrics.get(db, 'care')
            return rule if rule.get('last') else None

        rule = eventually(settled)
        self.assertEqual(rule['last']['message_id'], rows[0]['message_id'])
        self.assertEqual(rule['last']['at'], rows[0]['time'])
        self.assertEqual(len(self.requests), 1)
        self.assertFalse(rule.get('due_items'))
        self.assertFalse(any(e['kind'] == 'error' for e in self.hub.events), self.hub.events)

    def test_voice_refuses_before_synthesis_and_may_retry_with_text(self):
        self.chat.voice = Mock()
        self.chat.voice.synthesize.side_effect = AssertionError('voice on QQ must not synthesize')
        turns = []

        def script(messages, _):
            turns.append(len(turns))
            if len(turns) == 1:
                return _tool_message(('voice', 'bubble_up', {'voice': True, 'text': 'Fictional voice'}))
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
        self.assertFalse(any(row['role'] == 'assistant' for row in self.store.read(self.chat.path)))
        self.restart_product()
        requests = len(self.requests)
        request_reply(self.chat, {}, self.hub.output)
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(len(self.requests), requests)
        self.assertTrue(any('没有重发' in e.get('text', '') for e in self.hub.events))
        self.assertIsNone(self.chat.paused_tasks.claim_due_paused_task(self.chat))
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(len(self.requests), requests)
        self.endpoint.delivery = 'ok'
        self.endpoint.emit(1200, 136, 'This is new, not a retry.')
        eventually(lambda: len(self.sent()) == 2)

    def test_failed_due_reply_is_never_retried_after_rebind(self):
        _, saved = self.delay()
        due = saved['pending'][0]

        def fail(*_):
            error = RequestFailed('fixture temporary outage')
            error.all_candidates_unavailable = True
            raise error

        self.script = fail
        reply_later_due(self.chat, due, self.hub.output)
        self.assertIsNone(self.chat.paused_tasks.paused_task())
        self.rebind(account=1002, owner=1200)
        self.assertIsNone(self.chat.paused_tasks.claim_due_paused_task(self.chat))
        self.assertFalse(self.sent())
