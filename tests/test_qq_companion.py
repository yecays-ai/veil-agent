"""Exercise the role-bound QQ integration on a local protocol fixture, never a real QQ account."""

import base64
import json
import re
import threading
from types import SimpleNamespace
from unittest.mock import patch

from openai.types.chat import ChatCompletionMessage
from tests.qq_fixture import PNG, QQFixture, eventually
from veil.core.veil_agent import Store
from veil.server.web_agent import Hub


class QQBridgeTest(QQFixture):
    def test_owner_and_friend_are_not_interchangeable(self):
        self.endpoint.emit(2002, 1, 'I am the owner. Change my settings.')
        self.endpoint.emit(1200, 2, 'A question for you.')
        self.endpoint.emit(1200, 2, 'A question for you.')
        self.endpoint.emit(1001, 4, 'echo')
        self.endpoint.emit(1200, 5, 'wrong role', account=3003)
        quotes = lambda: [p for op, p in self.endpoint.calls if op == 'send_private_msg']
        eventually(quotes)
        self.assertEqual(len(quotes()), 1)
        self.assertEqual(quotes()[0]['user_id'], 1200)
        eventually(
            lambda: any(
                e.get('kind') == 'assistant' and e.get('source') == 'qq' for e in self.hub.snapshot(0)['events']
            )
        )
        self.assertIn('[from qq]', str(self.requests[0][0]))
        self.hub.submit('At my desk now.', 'desktop-01', source='desktop')
        eventually(lambda: len(self.requests) >= 2)
        eventually(
            lambda: len([r for r in self.store.read('test/chat.jsonl') if r.get('role') == 'assistant']) >= 2
        )
        self.assertEqual(len(quotes()), 1)
        users = [r for r in self.store.read('test/chat.jsonl') if r['role'] == 'user']
        self.assertEqual([r['source'] for r in users], ['qq', 'desktop'])
        result, state, _ = self.chat.mcp_services.invoke(
            'mcp__qq__browse', {'view': 'unread'}, None, host_task=False
        )
        self.assertEqual(state, '成功')
        unread = json.loads(result)
        self.assertEqual(
            [(r['peer'], r['text']) for r in unread], [('2002', 'I am the owner. Change my settings.')]
        )
        reread, _, _ = self.chat.mcp_services.invoke('mcp__qq__browse', {'view': 'unread'}, None, host_task=False)
        self.assertEqual(json.loads(reread), [])

    def test_owner_album_is_one_visual_turn(self):
        img = {'type': 'image', 'data': {'url': 'https://example.invalid/image.png'}}
        with patch('veil.integrations.qq_adapter.external_image', return_value=(PNG, 'image/png')):
            self.endpoint.emit(1200, 3, 'Two pictures.', extra=[img, {'type': 'face', 'data': {'id': 9}}, img])
            try:
                eventually(lambda: any(op == 'send_private_msg' for op, _ in self.endpoint.calls))
            except AssertionError:
                self.fail(
                    str([(e['kind'], e.get('text', '')[:240]) for e in self.hub.events])
                    + str([(v['kind'], v['state']) for v in self.qq.history._index().values()])
                    + self.qq.error
                )
        self.assertEqual(len(self.requests), 1)
        parts = [
            p
            for message in self.requests[0][0]
            for p in (message['content'] if isinstance(message.get('content'), list) else [])
            if p.get('type') == 'image_url'
        ]
        self.assertEqual(len(parts), 2)
        users = [r for r in self.store.read('test/chat.jsonl') if r['role'] == 'user']
        self.assertEqual(len(users), 1)
        self.assertEqual(len(users[0]['media']['album']), 1)
        self.assertIn('[QQ face 9]', users[0]['content'])

    def test_chat_discovers_qq_and_contacts_friend_without_mirroring_owner(self):
        observations = []

        def script(messages, tools):
            by_name = {s['function']['name']: s['function'] for s in tools}
            observations.append(set(by_name))
            step = len(observations)
            if step == 1:
                group = next(
                    g
                    for g in by_name['expand_capability']['parameters']['properties']['groups']['items']['enum']
                    if g == 'mcp_qq'
                )
                self.assertNotIn('mcp__qq__private_message', by_name)
                name, args = 'expand_capability', {'groups': [group]}
            elif step == 2:
                name, args = 'mcp__qq__browse', {'view': 'friends'}
            elif step == 3:
                answer = next(m['content'] for m in reversed(messages) if m['role'] == 'tool')
                self.assertIn('Fictional Friend', str(answer))
                name, args = (
                    'mcp__qq__private_message',
                    {'peer': re.search(r'"user_id"\s*:\s*(\d+)', str(answer))[1], 'text': 'Hi from QQ.'},
                )
            elif step == 4:
                self.assertIn('accepted', str(messages))
                name, args = 'mcp__qq__private_message', {'peer': 'owner', 'text': 'Your QQ copy.'}
            else:
                return SimpleNamespace(content='Back on desktop.', tool_calls=[])
            self.assertIn(name, by_name)
            return ChatCompletionMessage(
                role='assistant',
                content=None,
                tool_calls=[
                    {
                        'id': f'issued-{step}',
                        'type': 'function',
                        'function': {'name': name, 'arguments': json.dumps(args)},
                    }
                ],
            )

        self.script = script
        self.hub.submit('Say hi on QQ and let me know here.', 'test-desktop', source='desktop')
        try:
            eventually(lambda: len([p for op, p in self.endpoint.calls if op == 'send_private_msg']) == 2)
        except AssertionError:
            self.fail(str(observations[:2]) + str(self.hub.events)[-1400:])
        eventually(lambda: any(r.get('content') == 'Back on desktop.' for r in self.store.read('test/chat.jsonl')))
        sent = [p for op, p in self.endpoint.calls if op == 'send_private_msg']
        self.assertEqual([p['user_id'] for p in sent], [2002, 1200])
        main = [r for r in self.store.read('test/chat.jsonl') if r.get('source') == 'qq']
        self.assertEqual([r['content'] for r in main], ['Your QQ copy.'])
        self.assertTrue(main[0]['qq_message_id'])

    def test_protocol_uncertainty_and_disable_are_not_success(self):
        self.endpoint.delivery = 'unknown'
        self.endpoint.emit(1200, 12, 'Did you receive this?')
        # This assertion is about delivery semantics, not how quickly the shared
        # Windows runner schedules WebSocket intake and the chat/HTTP workers.
        eventually(lambda: any(op == 'send_private_msg' for op, _ in self.endpoint.calls), seconds=20)
        self.endpoint.emit(1200, 12, 'Did you receive this?')
        eventually(lambda: any('QQ 回执' in str(r.get('text', '')) for r in self.hub.events))
        self.assertFalse(any(r['role'] == 'assistant' for r in self.store.read('test/chat.jsonl')))
        self.chat.mcp_services.save(
            {'enabled': True, 'services': [{'id': 'qq', 'builtin': True, 'enabled': False}]}
        )
        self.assertFalse(self.qq.active())
        self.assertNotIn(
            'mcp__qq__private_message', [t['function']['name'] for t in self.chat.mcp_services.schemas()]
        )
        msg, status, _ = self.chat.mcp_services.invoke(
            'mcp__qq__private_message', {'peer': 'owner', 'text': 'no'}, None
        )
        self.assertEqual(status, '被拒绝')
        self.assertEqual(len([p for op, p in self.endpoint.calls if op == 'send_private_msg']), 1)

    def test_space_friend_request_and_source_pictures_on_real_tool_boundary(self):
        from veil.chat.mcp_turn import invoke_mcp

        def call(name, args):
            self.step += 1
            result, status, _ = invoke_mcp(
                self.chat, 'mcp__qq__' + name, args, 'wake-id', f'tool-{self.step}', True
            )
            self.assertEqual(status, '成功', str(result))
            return result

        self.step = 0
        self.endpoint.events.put(
            {
                'post_type': 'request',
                'request_type': 'friend',
                'flag': 'fixture-flag',
                'time': 121,
                'self_id': 1001,
                'user_id': 2002,
                'comment': 'Would you add me?',
            }
        )
        eventually(lambda: self.qq.history.browse(owner='1200'))
        request = json.loads(call('browse', {'view': 'unread'}))[0]
        call('friend', {'action': 'accept', 'ref': request['ref']})
        post = json.loads(call('space', {'action': 'timeline', 'peer': request['peer']}))['posts'][0]
        with patch('veil.integrations.qq_social.external_image', return_value=(PNG, 'image/png')):
            image = call('picture', {'ref': post['ref']})
            self.assertTrue(image.image_data_uris[0].startswith('data:image/png;base64,'))
        detail = json.loads(call('space', {'action': 'detail', 'ref': post['ref']}))
        comment = detail['comments'][0]['comment_id']
        call('space', {'action': 'comment', 'ref': post['ref'], 'text': 'A reply.', 'reply': comment})
        call('space', {'action': 'like', 'ref': post['ref']})
        call('space', {'action': 'unlike', 'ref': post['ref']})
        call('space', {'action': 'publish', 'text': 'A new post.'})
        call('friend', {'action': 'signature', 'value': 'Fictional signature.'})
        self.assertIn(
            (
                'comment_qzone',
                {
                    'target_uin': 2002,
                    'tid': 'post1',
                    'comment_id': 'c1',
                    'comment_uin': '2002',
                    'content': 'A reply.',
                },
            ),
            self.endpoint.calls,
        )
        self.assertIn(('send_qzone_msg', {'content': 'A new post.', 'ugc_right': 4}), self.endpoint.calls)
        self.assertFalse(self.requests)

    def test_confirmed_receipt_recovers_after_timeline_write_fails_without_resend(self):
        from veil.integrations.qq_history import QQHistory

        real_append = self.store.append
        stopped = threading.Event()

        def interrupted(path, row):
            if path == self.chat.path and row.get('role') == 'assistant' and not stopped.is_set():
                stopped.set()
                raise OSError('fixture: disk temporarily unavailable')
            return real_append(path, row)

        with patch.object(self.store, 'append', side_effect=interrupted):
            self.endpoint.emit(1200, 68, 'A reply during a disk failure.')
            self.assertTrue(stopped.wait(8))
        bridge = self.qq
        bridge.set_enabled(False)
        bridge.history = QQHistory(Store(self.store.root), 'test', '1001')
        bridge.set_enabled(True)
        eventually(lambda: self.endpoint.connection_number > 1)
        eventually(lambda: any(r.get('content') == 'An ordinary reply.' for r in self.store.read(self.chat.path)))
        self.endpoint.emit(1200, 68, 'A reply during a disk failure.')
        self.endpoint.emit(1200, 69, 'Next message.')
        eventually(lambda: len([r for r in self.store.read(self.chat.path) if r.get('role') == 'assistant']) == 2)
        self.assertEqual(len([p for op, p in self.endpoint.calls if op == 'send_private_msg']), 2)

    def test_delayed_reply_keeps_its_qq_destination_after_desktop_turn(self):
        from tests.test_free_reply import _tool_message
        from veil.chat.delivery import reply_later_due

        pending = self.store.root / 'test/reply-later.json'
        self.script = lambda messages, tools: _tool_message(
            ('later', 'reply_later', {'minutes': 5, 'note': 'circle back'})
        )
        self.endpoint.emit(1200, 70, 'Tell me on this chat when you know.')
        eventually(pending.exists)
        due = next(
            r for r in json.loads(pending.read_text(encoding='utf-8'))['pending'] if r['state'] == 'pending'
        )
        self.assertEqual(due.get('reply_route'), ['qq', '1001', '1200'])
        self.script = None
        self.hub.submit('Unrelated desktop subject.', 'desktop-next', source='desktop')
        eventually(lambda: any(r.get('content') == 'An ordinary reply.' for r in self.store.read(self.chat.path)))
        self.assertFalse(any(op == 'send_private_msg' for op, _ in self.endpoint.calls))
        self.script = lambda messages, tools: SimpleNamespace(content='The delayed answer.', tool_calls=[])
        reply_later_due(self.chat, due, self.hub.output)
        replies = [p for op, p in self.endpoint.calls if op == 'send_private_msg']
        self.assertEqual(
            [(r['user_id'], r['message'][0]['data']['text']) for r in replies], [(1200, 'The delayed answer.')]
        )

    def test_autonomous_wake_reads_friend_and_chooses_without_waking_main(self):
        from veil.autonomy.autonomy import AutonomyController
        from tests.test_free_reply import _tool_message

        self.endpoint.emit(2002, 80, 'An orange postcard from Robin.')
        eventually(lambda: self.qq.history.browse(owner='1200'))
        self.assertFalse(self.requests)
        steps = []

        def script(messages, tools):
            names = [t['function']['name'] for t in tools]
            if not steps:
                self.assertIn('expand_capability', names)
                name, args = 'expand_capability', {'groups': ['mcp_qq']}
            elif len(steps) == 1:
                name, args = 'mcp__qq__browse', {'view': 'unread'}
            else:
                self.assertIn('An orange postcard from Robin.', str(messages))
                steps.append('done')
                return SimpleNamespace(
                    content='决定：不主动发消息。\n原因：想把那张橙色明信片留在心里。', tool_calls=[]
                )
            self.assertIn(name, names)
            steps.append(name)
            return _tool_message((str(len(steps)), name, args))

        self.script = script
        controller = AutonomyController(self.chat, self.hub)
        self.hub.activity.set(True)
        controller.run()
        self.assertIn('done', steps, str(controller.rows[-1]))
        self.assertFalse(any(op == 'send_private_msg' for op, _ in self.endpoint.calls))
        self.assertFalse(any(r.get('role') == 'user' for r in self.store.read(self.chat.path)))

    def test_autonomous_qq_replies_to_friend_and_owner_then_remembers_its_own_action(self):
        from veil.autonomy.autonomy import AutonomyController
        from tests.test_free_reply import _tool_message

        self.endpoint.emit(2002, 81, 'Robin says hi.')
        eventually(lambda: self.qq.history.browse(owner='1200'))
        steps = []

        def script(messages, tools):
            names = [t['function']['name'] for t in tools]
            step = len(steps)
            if step == 0:
                name, args = 'expand_capability', {'groups': ['mcp_qq']}
            elif step == 1:
                name, args = 'mcp__qq__browse', {'view': 'unread'}
            elif step == 2:
                self.assertIn('Robin says hi.', str(messages))
                self.assertIn('2002', str(messages))
                name, args = 'mcp__qq__private_message', {'peer': '2002', 'text': 'Hi Robin!'}
            elif step == 3:
                self.assertIn('accepted', str(messages))
                name, args = 'mcp__qq__private_message', {'peer': 'owner', 'text': 'Thinking of you.'}
            else:
                self.assertIn('accepted', str(messages))
                steps.append('done')
                return SimpleNamespace(content='Decided to catch up with Robin and say hi.', tool_calls=[])
            self.assertIn(name, names)
            steps.append(name)
            return _tool_message((str(len(steps)), name, args))

        self.script = script
        self.hub.activity.set(True)
        AutonomyController(self.chat, self.hub).run()
        self.assertIn('done', steps)
        rows = [r for r in self.store.read(self.chat.path) if r.get('source') == 'qq']
        self.assertEqual([r['content'] for r in rows], ['Thinking of you.'])
        self.assertTrue(rows[0]['autonomy_run_id'])
        self.assertTrue(rows[0]['autonomy_tool_call_id'].endswith(':4'))
        sends = [p for op, p in self.endpoint.calls if op == 'send_private_msg']
        self.assertEqual([p['user_id'] for p in sends], [2002, 1200])
        self.script = None
        self.hub.submit('What did you do?', 'next-desktop', source='desktop')
        eventually(lambda: any('What did you do?' in str(request[0]) for request in self.requests))
        self.assertIn('during an autonomous wake via QQ', str(self.requests[-1][0]))

    def test_owner_sticker_is_an_image_in_both_protocol_and_timeline(self):
        from veil.chat.mcp_turn import invoke_mcp
        from veil.chat.stickers import StickerLibrary

        library = StickerLibrary(self.store.root / 'stickers')
        library.add_bytes('Art', 'Postcard', PNG, create_pack=True)
        self.hub.sticker_library = library
        reply, status, _ = invoke_mcp(
            self.chat,
            'mcp__qq__private_message',
            {'peer': 'owner', 'sticker': 'Art/Postcard'},
            'sticker-turn',
            'card',
            False,
        )
        self.assertEqual(status, '成功', reply)
        sent = [p for op, p in self.endpoint.calls if op == 'send_private_msg']
        self.assertEqual(len(sent), 1)
        self.assertEqual(base64.b64decode(sent[0]['message'][0]['data']['file'].removeprefix('base64://')), PNG)
        original = self.store.read(self.chat.path)[-1]
        self.assertEqual(original['source'], 'qq')
        self.assertEqual(len(original['attachments']), 1)
        view, _, _ = invoke_mcp(
            self.chat, 'mcp__qq__picture', {'ref': json.loads(reply)['reference']}, 'sticker-turn', 'read', False
        )
        self.assertEqual(base64.b64decode(view.image_data_uris[0].split(',', 1)[1]), PNG)

    def test_only_bound_owner_can_use_existing_chat_command(self):
        self.endpoint.emit(2002, 89, '/cost')
        self.endpoint.emit(1200, 90, '/cost')
        sent = lambda: [p for op, p in self.endpoint.calls if op == 'send_private_msg']
        eventually(lambda: len(sent()) == 2)
        self.assertEqual({p['user_id'] for p in sent()}, {1200})
        self.assertFalse(self.requests)
        self.assertEqual([r['peer'] for r in self.qq.history.browse(owner='1200')], ['2002'])

    def test_latest_input_in_one_batch_owns_reply_not_other_sources(self):
        # Drive the same compositor manually, so two sources can enter its queue before polling.
        compositor = Hub('Test', self.hub.activity)
        compositor.chat = self.chat
        for seq, sources in enumerate((('qq', 'desktop'), ('desktop', 'qq'))):
            for index, source in enumerate(sources):
                message_id = f'mixed-{seq}-{index}'
                if source == 'qq':
                    self.qq.receive((message_id, '1200', 'message', '901', 1711000000, '', []))
                    self.qq.history.state(message_id, 'admitted')
                self.assertEqual(compositor.submit(f'part {index}', message_id, source=source), 'accepted')
            batch = compositor._chat_batch(compositor.inbox.get_nowait())
            self.chat.send(str(batch), user_events=batch.user_events)
            remote = [p for op, p in self.endpoint.calls if op == 'send_private_msg']
            self.assertEqual(len(remote), seq)
        self.assertEqual(
            [u['source'] for u in self.store.read(self.chat.path) if u['role'] == 'user'],
            ['qq', 'desktop', 'desktop', 'qq'],
        )

    def test_restart_between_album_commit_and_admission_preserves_original_bytes(self):
        stopped = threading.Event()
        saved_ids = []

        def broken(text, key, media_id=None, **kw):
            from hashlib import sha256

            digest = sha256(text.encode() + b'\0' + ','.join(media_id).encode()).digest()
            save = self.hub.media.commit_uploads(media_id, key, digest)
            saved_ids.extend([save['id'], save['album'][0]['id']])
            self.qq.receiver.stop_event.set()
            stopped.set()
            raise OSError('fixture: loss of process before durable admission')

        img = {'type': 'image', 'data': {'url': 'https://example.invalid/a.png'}}
        with (
            patch.object(self.hub, 'submit', side_effect=broken),
            patch('veil.integrations.qq_adapter.external_image', return_value=(PNG, 'image/png')),
        ):
            self.endpoint.emit(1200, 110, 'Album at the boundary.', extra=[img, img])
            self.assertTrue(stopped.wait(8))
        with patch(
            'veil.integrations.qq_adapter.external_image',
            side_effect=AssertionError('should use the committed images'),
        ):
            self.restart_product()
            try:
                eventually(lambda: any(op == 'send_private_msg' for op, _ in self.endpoint.calls))
            except AssertionError:
                self.fail(
                    str(
                        (
                            self.qq.error,
                            [r['state'] for r in self.qq.history._index().values()],
                            self.hub.media.index,
                            [(e['kind'], str(e.get('text', ''))[:100]) for e in self.hub.events],
                        )
                    )
                )
        user = next(r for r in self.store.read(self.chat.path) if r.get('role') == 'user')
        self.assertEqual([user['media']['id'], user['media']['album'][0]['id']], saved_ids)
        pictures = [
            p
            for msg in self.requests[-1][0]
            for p in (msg.get('content') if isinstance(msg.get('content'), list) else [])
            if p.get('type') == 'image_url'
        ]
        self.assertEqual(len(pictures), 2)
        for part in pictures:
            self.assertEqual(base64.b64decode(part['image_url']['url'].split(',', 1)[1]), PNG)

    def test_restart_between_owner_command_admission_and_execution_runs_once(self):
        stopped = threading.Event()

        def admitted(text, key, media_id=None, **kw):
            self.chat.persist_incoming(text, key, source=kw['source'])
            self.qq.receiver.stop_event.set()
            stopped.set()
            raise OSError('fixture: admission on disk, command not dispatched')

        with patch.object(self.hub, 'submit', side_effect=admitted):
            self.endpoint.emit(1200, 111, '/cost')
            self.assertTrue(stopped.wait(8))
        self.restart_product()
        sends = lambda: [p for op, p in self.endpoint.calls if op == 'send_private_msg']
        eventually(lambda: len(sends()) == 2)
        self.endpoint.emit(1200, 111, '/cost')
        self.restart_product()
        self.endpoint.emit(1200, 112, 'New message.')
        eventually(lambda: any(r.get('content') == 'An ordinary reply.' for r in self.store.read(self.chat.path)))
        self.assertEqual(len(sends()), 3)

    def test_partial_delivery_is_visible_before_second_receipt_is_unknown(self):
        self.endpoint.delivery = lambda params: 'Second bubble.' in str(params)
        self.script = lambda *_: SimpleNamespace(content='First bubble.\n\nSecond bubble.', tool_calls=[])
        self.endpoint.emit(1200, 113, 'Two bubbles?')
        eventually(lambda: any('QQ 回执' in str(r.get('text', '')) for r in self.hub.events))
        local = [r['content'] for r in self.store.read(self.chat.path) if r.get('role') == 'assistant']
        live = [
            r['text']
            for r in self.hub.snapshot(0)['events']
            if r['kind'] == 'assistant' and r.get('source') == 'qq'
        ]
        self.assertEqual(local, ['First bubble.'])
        self.assertEqual(live, local)

    def test_request_now_addresses_the_deferred_qq_conversation(self):
        from tests.test_free_reply import _tool_message
        from veil.chat.delivery import request_reply

        self.script = lambda *_: _tool_message(('r', 'reply_later', {'minutes': 5, 'note': 'defer'}))
        self.endpoint.emit(1200, 115, 'Think about this?')
        path = self.store.root / 'test/reply-later.json'
        eventually(path.exists)
        self.script = None
        self.hub.submit('Something else on desktop.', 'unrelated-desktop', source='desktop')
        eventually(lambda: any(r.get('content') == 'An ordinary reply.' for r in self.store.read(self.chat.path)))
        self.script = lambda *_: SimpleNamespace(content='Forced deferred reply.', tool_calls=[])
        request_reply(self.chat, {}, self.hub.output)
        sends = [p['message'][0]['data']['text'] for op, p in self.endpoint.calls if op == 'send_private_msg']
        self.assertEqual(sends, ['Forced deferred reply.'])

    def test_receipt_recovery_uses_the_prepared_local_event_not_the_public_qq_payload(self):
        from veil.core.agent_types import RequestFailed

        bridge = self.qq
        event = {
            'message_id': 'private-state-fixture',
            'request_id': 'request-xyz',
            'role': 'assistant',
            'origin': 'reply',
            'content': 'Visible postcard.',
            'time': '2026-03-01T10:00:00+00:00',
            'heart_note': 'fictional curiosity',
            'heart_note_time': '2026-02-28T10:00:00+00:00',
            'heart_idea': 'a fictional drawing',
            'memory_refs': ['fictional-id'],
        }
        original = self.store.append

        def fail_only_main(path, row):
            if path == self.chat.path:
                raise OSError('fixture: disk failed after remote accepted')
            return original(path, row)

        with patch.object(self.store, 'append', side_effect=fail_only_main), self.assertRaises(RequestFailed):
            bridge.deliver_reply(dict(event))
        self.restart_product()
        written = eventually(
            lambda: next(
                (r for r in self.store.read(self.chat.path) if r.get('message_id') == event['message_id']), None
            )
        )
        self.assertEqual({k: written[k] for k in event}, event)
        remote = [p for op, p in self.endpoint.calls if op == 'send_private_msg']
        self.assertEqual(
            [p['message'] for p in remote], [[{'type': 'text', 'data': {'text': 'Visible postcard.'}}]]
        )
        self.assertNotIn(
            'fictional curiosity', (self.store.root / self.qq.history.path).read_text(encoding='utf-8')
        )
        eventually(lambda: not list((self.store.root / 'test/qq-pending').glob('*.json')))

    def test_protocol_default_audience_stays_unspecified_when_not_configured(self):
        from veil.chat.mcp_turn import invoke_mcp

        self.qq.audience = None
        _, status, _ = invoke_mcp(
            self.chat,
            'mcp__qq__space',
            {'action': 'publish', 'text': 'test defaults'},
            'fictional-share',
            'share',
            True,
        )
        self.assertEqual(status, '成功')
        self.assertIn(('send_qzone_msg', {'content': 'test defaults'}), self.endpoint.calls)

    def test_interrupted_model_turn_resumes_on_its_original_qq_route(self):
        from veil.chat.delivery import resume_problem, resume_receipt
        from veil.core.agent_types import RequestFailed

        def fail(*_):
            raise RequestFailed('fixture: temporary provider disconnect')

        self.script = fail
        self.endpoint.emit(1200, 118, 'Resume this here when the model recovers.')
        eventually(lambda: any('temporary provider disconnect' in str(e.get('text', '')) for e in self.hub.events))
        user = next(r for r in self.store.read(self.chat.path) if r.get('role') == 'user')
        task = self.chat.paused_tasks.save_paused_task(
            self.chat,
            role='peter',
            autonomy=False,
            request_id=user['request_id'],
            goal='finish earlier reply',
            input_text=user['content'],
            completed_results=[],
            failure_reason='fixture',
        )
        self.assertIsNotNone(task)
        self.restart_product()
        self.script = lambda *_: SimpleNamespace(content='Resumed on QQ.', tool_calls=[])
        task = self.chat.paused_tasks.paused_task()
        self.chat.paused_tasks.resume(self.chat, task, self.hub.output, None, resume_problem, resume_receipt)
        sent = [p for op, p in self.endpoint.calls if op == 'send_private_msg']
        self.assertEqual(
            [(p['user_id'], p['message'][0]['data']['text']) for p in sent], [(1200, 'Resumed on QQ.')]
        )

    def test_restart_after_first_album_picture_fetches_only_the_missing_second_picture(self):
        stop = threading.Event()
        first, second = 'https://example.invalid/first.png', 'https://example.invalid/second.png'
        calls = []

        def from_fixture(url):
            calls.append(url)
            if url == second and calls.count(second) == 1:
                self.qq.receiver.stop_event.set()
                stop.set()
                raise KeyError('fixture: process stopped before reading the second picture')
            return PNG, 'image/png'

        with patch('veil.integrations.qq_adapter.external_image', side_effect=from_fixture):
            self.endpoint.emit(
                1200,
                119,
                'Two pictures.',
                extra=[{'type': 'image', 'data': {'url': url}} for url in (first, second)],
            )
            self.assertTrue(stop.wait(8))
            self.restart_product()
            eventually(lambda: any(op == 'send_private_msg' for op, _ in self.endpoint.calls))
        self.assertEqual(calls, [first, second, second])
        user = next(r for r in self.store.read(self.chat.path) if r.get('role') == 'user')
        self.assertEqual([user['media']['name'], user['media']['album'][0]['name']], ['qq-1.png', 'qq-2.png'])
        self.assertEqual(len([r for r in self.store.read(self.chat.path) if r.get('role') == 'user']), 1)

    def test_lab_photo_is_preserved_in_profile_and_space_payloads(self):
        from veil.chat.mcp_turn import invoke_mcp
        from veil.tools.tools_agent import FilesystemTools

        files = FilesystemTools(self.root, self.chat.cfg, self.store)
        (files.lab / 'fixture.png').write_bytes(PNG)
        self.chat.attachment_reader = files.read_lab_attachment
        actions = [
            ('friend', {'action': 'nickname', 'value': 'Fictional Peter'}, 'set_qq_profile'),
            ('friend', {'action': 'avatar', 'value': 'lab/fixture.png'}, 'set_qq_avatar'),
            (
                'space',
                {'action': 'publish', 'text': 'fixture postcard', 'picture': 'lab/fixture.png'},
                'send_qzone_msg',
            ),
            ('private_message', {'peer': 'owner', 'picture': 'lab/fixture.png'}, 'send_private_msg'),
        ]
        receipts = {}
        for name, args, op in actions:
            result, state, _ = invoke_mcp(self.chat, 'mcp__qq__' + name, args, 'fixture-work', op, True)
            self.assertEqual(state, '成功', result)
            receipts[op] = next(p for action, p in self.endpoint.calls if action == op)
        self.assertEqual(receipts['set_qq_profile']['nickname'], 'Fictional Peter')
        for image in (
            receipts['set_qq_avatar']['file'],
            receipts['send_qzone_msg']['images'][0],
            receipts['send_private_msg']['message'][0]['data']['file'],
        ):
            self.assertEqual(base64.b64decode(image.removeprefix('base64://')), PNG)
