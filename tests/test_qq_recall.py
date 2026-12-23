"""QQ withdrawal updates the shared timeline only after an owned remote receipt."""

from veil.chat import interactions as chat_interactions
import json
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web
from tests.qq_fixture import QQFixture, eventually
from tests.test_free_reply import _tool_message
from veil.chat.interactions import RecallRejected
from veil.chat.tool_dispatch import invoke_mcp
from veil.core.agent_types import RequestFailed, now
from veil.integrations.qq_history import event_key


REMOTE = -1234567


class QQWithdrawalTest(QQFixture):
    def setUp(self):
        super().setUp()
        self.endpoint.responses['send_private_msg'] = lambda _: {'message_id': REMOTE}
        self.endpoint.responses['delete_msg'] = lambda _: None  # delete_msg has no response data on success.

    def new_reply(self):
        self.endpoint.emit(1200, 980, 'This is a fictional QQ delivery.')

        def find():
            return next(
                (
                    row
                    for row in self.store.read(self.chat.path)
                    if row.get('role') == 'assistant' and row.get('qq_message_id') == str(REMOTE)
                ),
                None,
            )

        row = eventually(find)
        eventually(lambda: not self.hub.busy)
        return row

    def withdrawals(self):
        return [args for op, args in self.endpoint.calls if op == 'delete_msg']

    def test_existing_recall_tool_uses_signed_id_then_updates_the_main_timeline(self):
        row = self.new_reply()
        steps = []

        def script(messages, tools):
            if not steps:
                self.assertIn('recall_message', [tool['function']['name'] for tool in tools])
                steps.append('recall')
                return _tool_message(('withdraw', 'recall_message', {'message_id': row['message_id']}))
            self.assertIn('Message withdrawn.', str(messages))
            steps.append('done')
            return SimpleNamespace(content='I corrected that locally.', tool_calls=[])

        self.script = script
        self.hub.submit('Reconsider that reply.', 'desktop-for-withdraw', source='desktop')
        eventually(lambda: 'done' in steps)
        self.assertEqual(self.withdrawals(), [{'message_id': REMOTE}])
        recalled = next(m for m in self.store.read(self.chat.path) if m['message_id'] == row['message_id'])
        self.assertTrue(recalled['recalled'])
        self.assertEqual(recalled['content'], '[Message recalled]')
        self.assertTrue(any(event['kind'] == 'message_recalled' for event in self.hub.events))

    def test_unknown_remote_withdrawal_keeps_timeline_and_is_not_replayed_after_restart(self):
        row = self.new_reply()
        first_id = row['message_id']
        self.endpoint.responses['delete_msg'] = lambda _: web.json_response({'status': 'async', 'retcode': 1})
        with self.assertRaisesRegex(RecallRejected, '未确认'):
            chat_interactions.recall_message(self.chat, first_id, role='assistant')
        self.restart_product()
        with self.assertRaisesRegex(RecallRejected, 'already attempted'):
            chat_interactions.recall_message(self.chat, first_id, role='assistant')
        self.assertEqual(self.withdrawals(), [{'message_id': REMOTE}])
        self.assertFalse(any(m.get('recalled') for m in self.store.read(self.chat.path)))

    def test_old_owner_binding_and_incoming_messages_cannot_be_withdrawn(self):
        row = self.new_reply()
        self.store.append(
            self.chat.path,
            {
                'role': 'user',
                'content': 'Fixture incoming',
                'source': 'qq',
                'message_id': 'incoming-fixture',
                'request_id': 'incoming-fixture',
                'time': now(),
            },
        )
        self.chat.history, self.chat.rounds = self.chat.recent()
        with self.assertRaisesRegex(RecallRejected, '请在原 QQ 会话'):
            chat_interactions.recall_message(self.chat, 'incoming-fixture', role='user')
        path = self.store.root / 'test/qq-account.json'
        config = json.loads(path.read_text(encoding='utf-8'))
        config['owner'] = '1201'
        path.write_text(json.dumps(config), encoding='utf-8')
        self.restart_product()
        with self.assertRaisesRegex(RecallRejected, 'does not belong'):
            chat_interactions.recall_message(self.chat, row['message_id'], role='assistant')
        self.assertFalse(self.withdrawals())
        # Expired or missing recall keeps the row; ledger errors are never masked as RecallRejected.
        from veil.core.agent_types import UserError
        self.store.append(self.chat.path, {'role': 'assistant', 'content': 'fictional', 'message_id': 'a_old',
                                           'request_id': 'r1', 'time': '2026-10-31T10:00:00+08:00'})
        self.chat.history, self.chat.rounds = self.chat.recent()
        with self.assertRaisesRegex(RecallRejected, '两分钟'):
            chat_interactions.recall_message(self.chat, 'a_old', role='assistant')
        with self.assertRaises(RecallRejected):
            chat_interactions.recall_message(self.chat, 'missing', role='assistant')
        self.assertFalse(self.store.read(self.chat.path)[-1].get('recalled'))
        with patch.object(self.chat.store, 'read_incremental', side_effect=UserError('本机账本损坏')):
            with self.assertRaisesRegex(UserError, '账本损坏') as caught:
                chat_interactions.check_recallable(self.chat, 'a_old', 'assistant')
        self.assertNotIsInstance(caught.exception, RecallRejected)

    def test_confirmed_remote_withdrawal_is_not_repeated_if_timeline_update_fails(self):
        row = self.new_reply()
        with patch.object(self.store, 'update_record', side_effect=OSError('local disk error')):
            with self.assertRaises(OSError):
                chat_interactions.recall_message(self.chat, row['message_id'], role='assistant')
        self.restart_product()
        chat_interactions.recall_message(self.chat, row['message_id'], role='assistant')
        self.assertEqual(self.withdrawals(), [{'message_id': REMOTE}])
        self.assertTrue(any(m.get('recalled') for m in self.store.read(self.chat.path)))

    def qq_tool(self, tool, label, args, *, accepted=True):
        value, state, _ = invoke_mcp(self.chat, 'mcp__qq__' + tool, args, 'fixture', label, True)
        self.assertEqual(state == '成功', accepted, value)
        return json.loads(value) if accepted else None

    def test_private_message_tool_withdraws_only_own_reference_for_that_friend(self):
        tool = 'private_message'
        ref = self.qq_tool(tool, 'send', {'peer': '2002', 'text': 'This was my own message.'})['reference']
        self.qq_tool(tool, 'wrong-peer', {'peer': '3003', 'withdraw': ref}, accepted=False)
        self.assertFalse(self.withdrawals())
        self.endpoint.emit(2002, 981, 'Sent by my friend, not me.')
        inbound = event_key('1001', '2002', 'message', 981)
        eventually(lambda: self.qq.history.by_key(inbound))
        self.qq_tool(tool, 'incoming', {'peer': '2002', 'withdraw': inbound}, accepted=False)
        self.assertFalse(self.withdrawals())
        self.qq_tool(tool, 'withdraw', {'peer': '2002', 'withdraw': ref})
        self.assertEqual(self.withdrawals(), [{'message_id': REMOTE}])
        self.assertFalse(any(m.get('source') == 'qq' for m in self.store.read(self.chat.path)))
        visible = self.qq_tool('browse', 'browse', {'view': 'source', 'ref': ref})
        self.assertEqual(visible['state'], 'recalled')
        self.assertNotIn('This was my own message.', visible['text'])

    def test_owner_private_tool_withdrawal_updates_main_timeline_too(self):
        tool = 'private_message'
        ref = self.qq_tool(tool, 'send', {'peer': 'owner', 'text': 'A message to my owner.'})['reference']
        self.qq_tool(tool, 'withdraw', {'peer': 'owner', 'withdraw': ref})
        recalled = next(m for m in self.store.read(self.chat.path) if m['message_id'] == ref)
        self.assertTrue(recalled['recalled'])
        self.assertEqual(self.withdrawals(), [{'message_id': REMOTE}])

    def test_withdrawn_owner_delivery_cannot_be_projected_from_an_old_pending_snapshot(self):
        bridge = self.qq
        event = {
            'message_id': 'not-yet-projected',
            'request_id': 'fixture',
            'role': 'assistant',
            'content': 'Fixture queued projection.',
        }
        ref = event_key('1001', '1200', 'send_private_msg', 'reply:' + event['message_id'])
        staged = self.store.root / 'test/qq-pending' / f'{ref}.json'
        with patch.object(bridge, 'project', side_effect=OSError('timeline temporarily busy')):
            with self.assertRaisesRegex(RequestFailed, 'timeline temporarily busy'):
                bridge.deliver_reply(event)
            pending = bridge.history.by_key(ref)
            self.assertEqual(pending['state'], 'pending')
            self.assertTrue(staged.is_file())
            bridge.withdraw_private('1200', ref)
        bridge.project(pending)
        self.assertFalse(staged.exists())
        self.assertFalse(any(m.get('message_id') == event['message_id'] for m in self.store.read(self.chat.path)))
        self.assertEqual(self.withdrawals(), [{'message_id': REMOTE}])
