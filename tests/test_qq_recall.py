"""QQ withdrawal updates the shared timeline only after an owned remote receipt."""

import json
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web
from tests.qq_fixture import QQFixture, eventually
from tests.test_free_reply import _tool_message
from veil.chat.interactions import RecallRejected
from veil.chat.mcp_turn import invoke_mcp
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
            self.chat.recall_message(first_id, role='assistant')
        self.restart_product()
        with self.assertRaisesRegex(RecallRejected, 'already attempted'):
            self.chat.recall_message(first_id, role='assistant')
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
            self.chat.recall_message('incoming-fixture', role='user')
        path = self.store.root / 'test/qq-account.json'
        config = json.loads(path.read_text(encoding='utf-8'))
        config['owner'] = '1201'
        path.write_text(json.dumps(config), encoding='utf-8')
        self.restart_product()
        with self.assertRaisesRegex(RecallRejected, 'does not belong'):
            self.chat.recall_message(row['message_id'], role='assistant')
        self.assertFalse(self.withdrawals())

    def test_confirmed_remote_withdrawal_is_not_repeated_if_timeline_update_fails(self):
        row = self.new_reply()
        with patch.object(self.store, 'update_record', side_effect=OSError('local disk error')):
            with self.assertRaises(OSError):
                self.chat.recall_message(row['message_id'], role='assistant')
        self.restart_product()
        self.chat.recall_message(row['message_id'], role='assistant')
        self.assertEqual(self.withdrawals(), [{'message_id': REMOTE}])
        self.assertTrue(any(m.get('recalled') for m in self.store.read(self.chat.path)))

    def test_private_message_tool_withdraws_only_own_reference_for_that_friend(self):
        value, state, _ = invoke_mcp(
            self.chat,
            'mcp__qq__private_message',
            {'peer': '2002', 'text': 'This was my own message.'},
            'fixture',
            'send',
            True,
        )
        self.assertEqual(state, '成功', value)
        ref = json.loads(value)['reference']
        value, state, _ = invoke_mcp(
            self.chat, 'mcp__qq__private_message', {'peer': '3003', 'withdraw': ref}, 'fixture', 'wrong-peer', True
        )
        self.assertNotEqual(state, '成功', value)
        self.assertFalse(self.withdrawals())
        self.endpoint.emit(2002, 981, 'Sent by my friend, not me.')
        inbound = event_key('1001', '2002', 'message', 981)
        eventually(lambda: self.qq.history.by_key(inbound))
        value, state, _ = invoke_mcp(
            self.chat,
            'mcp__qq__private_message',
            {'peer': '2002', 'withdraw': inbound},
            'fixture',
            'incoming',
            True,
        )
        self.assertNotEqual(state, '成功', value)
        self.assertFalse(self.withdrawals())
        value, state, _ = invoke_mcp(
            self.chat, 'mcp__qq__private_message', {'peer': '2002', 'withdraw': ref}, 'fixture', 'withdraw', True
        )
        self.assertEqual(state, '成功', value)
        self.assertEqual(self.withdrawals(), [{'message_id': REMOTE}])
        self.assertFalse(any(m.get('source') == 'qq' for m in self.store.read(self.chat.path)))
        value, state, _ = invoke_mcp(
            self.chat, 'mcp__qq__browse', {'view': 'source', 'ref': ref}, 'fixture', 'browse', True
        )
        self.assertEqual(state, '成功', value)
        visible = json.loads(value)
        self.assertEqual(visible['state'], 'recalled')
        self.assertNotIn('This was my own message.', visible['text'])

    def test_owner_private_tool_withdrawal_updates_main_timeline_too(self):
        value, state, _ = invoke_mcp(
            self.chat,
            'mcp__qq__private_message',
            {'peer': 'owner', 'text': 'A message to my owner.'},
            'fixture',
            'send',
            True,
        )
        self.assertEqual(state, '成功', value)
        ref = json.loads(value)['reference']
        value, state, _ = invoke_mcp(
            self.chat,
            'mcp__qq__private_message',
            {'peer': 'owner', 'withdraw': ref},
            'fixture',
            'withdraw',
            True,
        )
        self.assertEqual(state, '成功', value)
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
