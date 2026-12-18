"""QQ owner friend requests must be visible without duplicating owner chats."""

import json

from tests.qq_fixture import QQFixture, eventually
from veil.chat.mcp_turn import invoke_mcp


class QQFriendRequestTest(QQFixture):
    def test_owner_friend_request_reaches_inbox_but_owner_chat_does_not(self):
        self.endpoint.emit(1200, 1, 'An owner chat, not an inbox item.')
        self.endpoint.events.put(
            {
                'post_type': 'request',
                'request_type': 'friend',
                'self_id': 1001,
                'user_id': 1200,
                'flag': 'owner-request',
                'comment': 'I would like to add you.',
                'time': 122,
            }
        )
        eventually(
            lambda: any(
                row['kind'] == 'friend_request'
                for row in self.hub.qq.history.browse(owner='1200')
            )
        )
        result, status, _ = self.chat.mcp_services.invoke(
            'mcp__qq__browse', {'view': 'unread'}, None, host_task=False
        )
        self.assertEqual(status, '成功', result)
        rows = json.loads(result)
        self.assertEqual([(row['peer'], row['text']) for row in rows], [('1200', 'I would like to add you.')])
        result, status, _ = invoke_mcp(
            self.chat, 'mcp__qq__friend', {'action': 'accept', 'ref': rows[0]['ref']}, 'wake', 'accept-owner', True
        )
        self.assertEqual(status, '成功', result)
        self.assertIn(('set_friend_add_request', {'flag': 'owner-request', 'approve': True}), self.endpoint.calls)
        eventually(lambda: len(self.requests) == 1)
        self.assertIn('An owner chat, not an inbox item.', str(self.requests[0][0]))
        self.assertNotIn('I would like to add you.', str(self.requests[0][0]))
