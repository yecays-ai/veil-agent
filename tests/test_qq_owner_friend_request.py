"""QQ owner friend requests must be visible without duplicating owner chats."""

import json

from tests.qq_fixture import QQFixture, eventually
from veil.chat.mcp_turn import invoke_mcp


class QQFriendRequestTest(QQFixture):
    def test_owner_friend_request_reaches_inbox_but_owner_chat_does_not(self):
        self.endpoint.emit(1200, 1, 'An owner chat, not an inbox item.')
        arrivals = [(1200, 'owner-request', 'I would like to add you.'),
                    (2002, 'friend-request', 'A friend request.')]
        for peer, flag, text in arrivals:
            self.endpoint.events.put({
                'post_type': 'request', 'request_type': 'friend', 'self_id': 1001,
                'user_id': peer, 'flag': flag, 'comment': text, 'time': 122,
            })
        eventually(lambda: sum(row['kind'] == 'friend_request'
                               for row in self.qq.history.browse(owner='1200')) == 2)
        result, status, _ = self.chat.mcp_services.invoke(
            'mcp__qq__browse', {'view': 'unread'}, None, host_task=False
        )
        self.assertEqual(status, '成功', result)
        rows = json.loads(result)
        by_peer = {row['peer']: row for row in rows}
        self.assertCountEqual([row['peer'] for row in rows], [str(peer) for peer, _, _ in arrivals])
        for peer, flag, text in arrivals:
            row = by_peer[str(peer)]
            self.assertEqual(row['text'], text)
            result, status, _ = invoke_mcp(
                self.chat, 'mcp__qq__friend', {'action': 'accept', 'ref': row['ref']}, 'wake', flag, True
            )
            self.assertEqual(status, '成功', result)
            self.assertIn(('set_friend_add_request', {'flag': flag, 'approve': True}), self.endpoint.calls)
        result, status, _ = invoke_mcp(self.chat, 'mcp__qq__friend',
                                      {'action': 'signature', 'value': 'Fictional signature.'},
                                      'wake', 'signature', True)
        self.assertEqual(status, '成功', result)
        self.assertIn(('set_self_longnick', {'longNick': 'Fictional signature.'}), self.endpoint.calls)
        eventually(lambda: len(self.requests) == 1)
        self.assertIn('An owner chat, not an inbox item.', str(self.requests[0][0]))
        self.assertNotIn('I would like to add you.', str(self.requests[0][0]))
