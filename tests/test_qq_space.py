"""Exercise authenticated QQ Space tool calls with the real autonomous model-tool loop."""

import base64
import json
import re
import time
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web
from tests.qq_fixture import PNG, QQFixture
from tests.test_free_reply import _tool_message
from veil.autonomy.autonomy import AutonomyController
from veil.chat.mcp_turn import invoke_mcp
from veil.chat.attachment_utils import MAX_PHOTO_BYTES
from veil.tools.tools_agent import FilesystemTools


POST = '0123456789abcdef01234567'
IMAGE = 'https://example.invalid/fixture.png'


class QQSpaceTest(QQFixture):
    def setUp(self):
        super().setUp()
        self.endpoint.responses.update(
            {
                'get_qzone_feeds': lambda _: {
                    'feeds': [
                        {
                            'uin': 2002,
                            'nickname': 'Fictional Friend',
                            'tid': POST,
                            'time': 123,
                            'content': 'There is a bird on this postcard.',
                            'content_complete': False,
                            'images': None,
                        }
                    ],
                    'has_more': True,
                    'next_cursor': 'opaque-cursor',
                },
                'get_qzone_feed_detail': lambda _: {
                    'feed': {
                        'uin': 2002,
                        'cell_common': {'feed_id': 'provider-internal'},
                        'cell_media': {'media_items': [{'image': {'default_url': {'url': IMAGE}}}]},
                    },
                    'attach_info': 'unused-comment-cursor',
                },
                'get_qzone_msg_detail': lambda _: {
                    'tid': POST,
                    'uin': 2002,
                    'comments': [{'comment_id': '0', 'uin': 3003, 'content': 'I want to print this one.'}],
                },
            }
        )

    def call_space(self, name, args):
        value, state, _ = invoke_mcp(self.chat, 'mcp__qq__' + name, args, 'fixture-space', str(args), True)
        self.assertEqual(state, '成功', value)
        return value

    def test_snowluma_null_timeline_requires_the_same_accounts_empty_home_page(self):
        broken = {'status': 'failed', 'retcode': 100, 'data': None,
                  'wording': '无法获取空间说说列表（响应结构异常）: {"auth_flag":0,"code":0,"msglist":null,"num":10'}
        self.endpoint.responses['get_qzone_msg_list'] = lambda _: web.json_response(broken)
        self.endpoint.responses['get_qzone_home_feeds'] = lambda _: {'feeds': [], 'has_more': False}
        args = {'action': 'timeline'}
        posts = json.loads(self.call_space('space', args))
        self.assertEqual(posts, {'posts': [], 'next_cursor': None, 'next_offset': None})
        self.assertEqual([args for op, args in self.endpoint.calls if op == 'get_qzone_home_feeds'],
                         [{'target_uin': 1001}])
        posts = json.loads(self.call_space('space', {'action': 'timeline', 'peer': 'owner'}))
        self.assertEqual(posts, {'posts': [], 'next_cursor': None, 'next_offset': None})
        self.assertEqual([args for op, args in self.endpoint.calls if op == 'get_qzone_home_feeds'][-1],
                         {'target_uin': 1200})
        self.endpoint.responses['get_qzone_home_feeds'] = lambda _: {'feeds': [{'tid': POST}], 'has_more': False}
        value, state, _ = invoke_mcp(self.chat, 'mcp__qq__space', args, 'fixture-space', 'non-empty-home', True)
        self.assertNotEqual(state, '成功', value)

    def test_complete_detail_with_one_photo_does_not_scan_timelines_for_a_second(self):
        post, = json.loads(self.call_space('space', {'action': 'feeds'}))['posts']
        value, state, _ = invoke_mcp(self.chat, 'mcp__qq__picture', {'ref': post['ref'], 'index': 1},
                                     'fixture-space', 'missing-photo', True)
        self.assertNotEqual(state, '成功', value)
        self.assertIn('does not have that picture', value)
        calls = [op for op, _ in self.endpoint.calls]
        self.assertEqual(calls.count('get_qzone_feed_detail'), 1)
        self.assertNotIn('get_qzone_msg_list', calls)

    def test_slow_publish_accepts_one_receipt_and_can_be_deleted_by_reference(self):
        def slow_publish(_):
            time.sleep(11)
            return {'tid': POST, 'time': 123}

        self.endpoint.responses.update({
            'send_qzone_msg': slow_publish,
            'delete_qzone_msg': lambda _: None,
        })
        published = json.loads(self.call_space('space', {'action': 'publish', 'text': 'A test post.'}))
        self.assertEqual(published['receipt'], 'accepted')
        query = {'action': 'delete', 'ref': published['post_ref']}
        deleted = json.loads(self.call_space('space', query))
        self.assertEqual(deleted['receipt'], 'accepted')
        self.assertEqual(self.qq.history.by_key(query['ref'])['state'], 'deleted')
        again = json.loads(self.call_space('space', query))
        self.assertEqual(again['receipt'], 'already_deleted')
        calls = [(op, args) for op, args in self.endpoint.calls if op != 'get_login_info']
        self.assertEqual(calls, [('send_qzone_msg', {'content': 'A test post.', 'ugc_right': 4}),
                                 ('delete_qzone_msg', {'tid': POST})])

    def test_unconfirmed_comment_is_not_sent_twice(self):
        post, = json.loads(self.call_space('space', {'action': 'feeds'}))['posts']
        self.endpoint.responses['comment_qzone'] = lambda _: web.json_response({'status': 'async', 'retcode': 1})
        args = {'action': 'comment', 'ref': post['ref'], 'text': 'One comment.'}
        value, state, _ = invoke_mcp(self.chat, 'mcp__qq__space', args, 'fixture-space', 'no-final-receipt', True)
        self.assertEqual(state, '结果未知', value)
        self.assertIn('no confirmed result', value)
        self.assertEqual(sum(op == 'comment_qzone' for op, _ in self.endpoint.calls), 1)

    def test_friend_ref_cannot_delete_a_post_from_peters_account(self):
        friend, = json.loads(self.call_space('space', {'action': 'feeds'}))['posts']
        args = {'action': 'delete', 'ref': friend['ref']}
        value, state, _ = invoke_mcp(self.chat, 'mcp__qq__space', args, 'fixture-space', 'friend-delete', True)
        self.assertNotEqual(state, '成功')
        self.assertIn('only your own', value)
        self.assertFalse(any(op == 'delete_qzone_msg' for op, _ in self.endpoint.calls))

    def test_own_timeline_snowluma_http_photo_reads_over_https_without_detail_lookup(self):
        path = 'photogzmaz.photo.store.qq.com/fixture.jpg?token=simulated'
        self.endpoint.responses['get_qzone_msg_list'] = lambda _: {'msglist': [
            {'tid': POST, 'images': ['http://' + path]},
            {'tid': 'unsafe', 'images': ['http://photogzmaz.photo.store.qq.com.evil.invalid/photo']},
        ]}
        result = json.loads(self.call_space('space', {'action': 'timeline'}))
        self.assertEqual([x['pictures'] for x in result['posts']], [1, 0])
        with patch('veil.integrations.qq_social.download_image', return_value=PNG) as download:
            photo = self.call_space('picture', {'ref': result['posts'][0]['ref']})
        download.assert_called_once_with('https://' + path, max_bytes=MAX_PHOTO_BYTES)
        self.assertEqual(photo.image_data_uris, ['data:image/png;base64,' + base64.b64encode(PNG).decode()])
        self.assertFalse(any(op == 'get_qzone_feed_detail' for op, _ in self.endpoint.calls))

    def test_autonomous_tool_can_read_feed_picture_then_comment_and_publish(self):
        names = []
        refs = []
        files = FilesystemTools(self.root, self.chat.cfg, self.store)
        (files.lab / 'postcard.png').write_bytes(PNG)
        self.chat.attachment_reader = files.read_lab_attachment

        def script(messages, tools):
            step = len(names)
            if step == 0:
                name, args = 'expand_capability', {'groups': ['mcp_qq']}
            elif step == 1:
                name, args = 'mcp__qq__space', {'action': 'feeds'}
            elif step == 2:
                self.assertIn('There is a bird on this postcard.', str(messages))
                self.assertIn('opaque-cursor', str(messages))
                self.assertIn('pictures_may_be_missing', str(messages))
                refs.append(re.findall(r'qq-[0-9a-f]{32}', str(messages))[-1])
                name, args = 'mcp__qq__picture', {'ref': refs[0], 'index': 0}
            elif step == 3:
                image_parts = [
                    part
                    for msg in messages
                    for part in (msg['content'] if isinstance(msg.get('content'), list) else [])
                    if part.get('type') == 'image_url'
                ]
                self.assertEqual(len(image_parts), 1)
                self.assertEqual(base64.b64decode(image_parts[0]['image_url']['url'].split(',', 1)[1]), PNG)
                name, args = 'mcp__qq__space', {'action': 'comment', 'ref': refs[0], 'text': 'Lovely postcard.'}
            elif step == 4:
                name, args = 'mcp__qq__space', {'action': 'detail', 'ref': refs[0]}
            elif step == 5:
                self.assertIn('I want to print this one.', str(messages))
                name, args = (
                    'mcp__qq__space',
                    {'action': 'comment', 'ref': refs[0], 'reply': '0', 'text': 'It would look good in print.'},
                )
            elif step == 6:
                name, args = (
                    'mcp__qq__space',
                    {'action': 'publish', 'text': 'A postcard of my own.', 'picture': 'lab/postcard.png'},
                )
            else:
                names.append('done')
                return SimpleNamespace(content='决定：已经交流过，不必发其他消息。', tool_calls=[])
            self.assertIn(name, [tool['function']['name'] for tool in tools])
            names.append(name)
            return _tool_message((str(step), name, args))

        self.script = script
        self.hub.activity.set(True)
        controller = AutonomyController(self.chat, self.hub)
        with patch('veil.integrations.qq_social.download_image', return_value=PNG) as download:
            controller.run()
        self.assertIn('done', names, str(controller.rows[-1]))
        download.assert_called_once_with(IMAGE, max_bytes=MAX_PHOTO_BYTES)
        calls = [(op, params) for op, params in self.endpoint.calls if op != 'get_login_info']
        self.assertIn(('get_qzone_feed_detail', {'tid': POST}), calls)
        self.assertEqual(sum(op == 'get_qzone_msg_detail' for op, _ in calls), 1)
        comments = [params for op, params in calls if op == 'comment_qzone']
        self.assertEqual(
            comments,
            [
                {'target_uin': 2002, 'tid': POST, 'content': 'Lovely postcard.'},
                {
                    'target_uin': 2002,
                    'tid': POST,
                    'comment_id': '0',
                    'comment_uin': 3003,
                    'content': 'It would look good in print.',
                },
            ],
        )
        self.assertIn(
            (
                'send_qzone_msg',
                {
                    'content': 'A postcard of my own.',
                    'ugc_right': 4,
                    'images': ['base64://' + base64.b64encode(PNG).decode()],
                },
            ),
            calls,
        )
        self.assertFalse(any(op == 'send_private_msg' for op, _ in calls))
        self.assertFalse(any(r.get('role') == 'user' for r in self.store.read(self.chat.path)))

    def test_incomplete_feed_reports_no_guessed_time_and_returns_native_link(self):
        def feeds(stamp):
            return {'feeds': [{'uin': 2002, 'tid': POST, 'time': stamp, 'content': 'One post.'}]}

        self.endpoint.responses['get_qzone_feeds'] = lambda _: feeds(None)
        post = json.loads(self.call_space('space', {'action': 'feeds'}))['posts'][0]
        self.assertEqual(post['url'], f'https://user.qzone.qq.com/2002/mood/{POST}')
        self.assertIsNone(post['time'])
        self.call_space('space', {'action': 'like', 'ref': post['ref']})
        self.assertIn(('like_qzone', {'target_uin': 2002, 'tid': POST}), self.endpoint.calls)
        self.endpoint.responses['get_qzone_feeds'] = lambda _: feeds(345)
        updated = json.loads(self.call_space('space', {'action': 'feeds'}))['posts'][0]
        self.assertEqual(updated['ref'], post['ref'])
        self.assertEqual(updated['time'], 345)
        self.call_space('space', {'action': 'unlike', 'ref': updated['ref']})
        self.assertIn(('unlike_qzone', {'target_uin': 2002, 'tid': POST, 'abstime': 345}), self.endpoint.calls)

    def test_old_provider_timeline_fallback_reuses_exact_post_and_preserves_known_pictures(self):
        self.endpoint.responses.update(
            {
                'get_qzone_feed_detail': lambda _: web.Response(status=404),
                'get_qzone_msg_list': lambda _: {
                    'msglist': [
                        {
                            'tid': 'unrelated',
                            'uin': 2002,
                            'images': [{'url': 'https://example.invalid/wrong.png'}],
                        },
                        {'tid': POST, 'uin': 2002, 'content': 'Full story', 'images': [{'url': IMAGE}]},
                    ]
                },
            }
        )
        page = json.loads(self.call_space('space', {'action': 'feeds', 'cursor': 'old-page'}))
        ref = page['posts'][0]['ref']
        self.assertEqual(page['posts'][0]['pictures'], 0)
        with patch('veil.integrations.qq_social.download_image', return_value=PNG) as download:
            photo = self.call_space('picture', {'ref': ref})
        download.assert_called_once_with(IMAGE, max_bytes=MAX_PHOTO_BYTES)
        self.assertEqual(base64.b64decode(photo.image_data_uris[0].split(',', 1)[1]), PNG)
        self.assertIn(('get_qzone_feeds', {'cursor': 'old-page'}), self.endpoint.calls)
        self.assertIn(('get_qzone_msg_list', {'target_uin': 2002, 'pos': 0, 'num': 10}), self.endpoint.calls)
        again = json.loads(self.call_space('space', {'action': 'feeds'}))
        self.assertEqual(again['posts'][0]['pictures'], 1)
        self.assertEqual(again['posts'][0]['ref'], ref)

    def test_old_provider_timeline_fallback_pages_to_the_matching_tid(self):
        def timeline(params):
            self.assertEqual(params['target_uin'], 2002)
            offset = params['pos']
            if offset == 10:
                return {'total': 12, 'msglist': [
                    {'tid': POST, 'uin': 2002, 'images': [{'url': IMAGE}]},
                ]}
            self.assertEqual(offset, 0)
            return {'total': 12, 'msglist': [
                {'tid': f'unrelated-{idx}', 'uin': 2002,
                 'images': [{'url': 'https://example.invalid/wrong.png'}]}
                for idx in range(10)
            ]}
        self.endpoint.responses.update({
            'get_qzone_feed_detail': lambda _: web.Response(status=404),
            'get_qzone_msg_list': timeline,
        })
        ref = json.loads(self.call_space('space', {'action': 'feeds'}))['posts'][0]['ref']
        with patch('veil.integrations.qq_social.download_image', return_value=PNG) as download:
            self.call_space('picture', {'ref': ref})
        download.assert_called_once_with(IMAGE, max_bytes=MAX_PHOTO_BYTES)
        positions = [args['pos'] for op, args in self.endpoint.calls if op == 'get_qzone_msg_list']
        self.assertEqual(positions, [0, 10])

    def test_old_provider_timeline_fallback_stops_at_its_page_budget(self):
        self.endpoint.responses.update({
            'get_qzone_feed_detail': lambda _: web.Response(status=404),
            'get_qzone_msg_list': lambda args: {'total': 500, 'msglist': [
                {'tid': f"other-{args['pos'] + idx}", 'uin': 2002} for idx in range(10)
            ]},
        })
        ref = json.loads(self.call_space('space', {'action': 'feeds'}))['posts'][0]['ref']
        with patch('veil.integrations.qq_social.download_image') as download:
            result, state, _ = invoke_mcp(self.chat, 'mcp__qq__picture', {'ref': ref}, 'fixture', 'pages', True)
        self.assertEqual(state, '出错', result)
        download.assert_not_called()
        positions = [args['pos'] for op, args in self.endpoint.calls if op == 'get_qzone_msg_list']
        self.assertEqual(positions, [0, 10, 20])

    def test_internal_feed_id_does_not_create_an_interactive_post_reference(self):
        self.endpoint.responses['get_qzone_feeds'] = lambda _: {
            'feeds': [
                {
                    'uin': 2002,
                    'cell_common': {'feed_id': POST},
                    'content': 'Old provider summary.',
                }
            ]
        }
        post = json.loads(self.call_space('space', {'action': 'feeds'}))['posts'][0]
        self.assertEqual(post['text'], 'Old provider summary.')
        self.assertIsNone(post['ref'])

    def test_denied_or_mismatched_complete_post_does_not_read_another_post(self):
        ref = json.loads(self.call_space('space', {'action': 'feeds'}))['posts'][0]['ref']
        for index, detail in enumerate(
            (lambda _: web.Response(status=403), lambda _: {'feed': {'uin': 2003, 'tid': POST}})
        ):
            self.endpoint.responses['get_qzone_feed_detail'] = detail
            with patch('veil.integrations.qq_social.download_image') as download:
                _, state, _ = invoke_mcp(self.chat, 'mcp__qq__picture', {'ref': ref}, 'fixture', str(index), True)
            self.assertEqual(state, '出错')
            download.assert_not_called()
        self.assertFalse(any(op == 'get_qzone_msg_list' for op, _ in self.endpoint.calls))
