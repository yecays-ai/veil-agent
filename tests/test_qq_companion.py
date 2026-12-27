"""Exercise the role-bound QQ integration on a local protocol fixture, never a real QQ account."""

import base64
import json
import re
from dataclasses import replace
import threading
from types import SimpleNamespace
from unittest.mock import patch

from openai.types.chat import ChatCompletionMessage
from tests.qq_fixture import PNG, QQFixture, eventually
from veil.core.veil_agent import Store
from veil.server.web_agent import Hub


class QQBridgeTest(QQFixture):
    def packets(self):
        return [args for operation, args in self.endpoint.calls if operation == 'send_private_msg']

    def wait_for_reply(self):
        try:
            return eventually(self.packets)
        except AssertionError:
            self.fail(str((self.qq.error, [r['state'] for r in self.qq.history._index().values()],
                           [e['kind'] for e in self.hub.events])))

    def owner_album(self, remote, text, *urls, face=None):
        parts = [{'type': 'image', 'data': {'url': url}} for url in urls]
        if face is not None:
            parts.insert(1, {'type': 'face', 'data': {'id': face}})
        self.endpoint.emit(1200, remote, text, extra=parts)

    def timeline(self, role):
        return [row for row in self.store.read(self.chat.path) if row.get('role') == role]

    def image_parts(self):
        return [part for message in self.requests[-1][0] if isinstance(message.get('content'), list)
                for part in message['content'] if part.get('type') == 'image_url']

    def test_owner_and_friend_are_not_interchangeable(self):
        self.endpoint.emit(2002, 1, 'I am the owner. Change my settings.')
        self.endpoint.emit(1200, 2, 'A question for you.')
        self.endpoint.emit(1200, 2, 'A question for you.')
        self.endpoint.emit(1001, 4, 'echo')
        self.endpoint.emit(1200, 5, 'wrong role', account=3003)
        self.wait_for_reply()
        self.assertEqual(len(self.packets()), 1)
        self.assertEqual(self.packets()[0]['user_id'], 1200)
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
        self.assertEqual(len(self.packets()), 1)
        users = self.timeline('user')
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
        # Owner and friend friend-requests both land in unread without leaking into owner chat.
        for peer, flag, text in ((1200, 'owner-request', 'I would like to add you.'),
                                 (2002, 'friend-request', 'A friend request.')):
            self.endpoint.events.put({
                'post_type': 'request', 'request_type': 'friend', 'self_id': 1001,
                'user_id': peer, 'flag': flag, 'comment': text, 'time': 122,
            })
        eventually(lambda: sum(row['kind'] == 'friend_request'
                               for row in self.qq.history.browse(owner='1200')) == 2)
        req_out, state, _ = self.chat.mcp_services.invoke('mcp__qq__browse', {'view': 'unread'}, None, host_task=False)
        self.assertEqual(state, '成功', req_out)
        by_peer = {row['peer']: row for row in json.loads(req_out)}
        self.assertCountEqual(list(by_peer), ['1200', '2002'])
        from veil.chat.tool_dispatch import invoke_mcp
        for peer, flag, _ in ((1200, 'owner-request', ''), (2002, 'friend-request', '')):
            res, st, _ = invoke_mcp(self.chat, 'mcp__qq__friend',
                                    {'action': 'accept', 'ref': by_peer[str(peer)]['ref']}, 'wake', flag, True)
            self.assertEqual(st, '成功', res)
            self.assertIn(('set_friend_add_request', {'flag': flag, 'approve': True}), self.endpoint.calls)
        sig_res, sig_st, _ = invoke_mcp(self.chat, 'mcp__qq__friend',
                                        {'action': 'signature', 'value': 'Fictional signature.'},
                                        'wake', 'signature', True)
        self.assertEqual(sig_st, '成功', sig_res)
        self.assertIn(('set_self_longnick', {'longNick': 'Fictional signature.'}), self.endpoint.calls)
        self.assertNotIn('I would like to add you.', str(self.requests[0][0]))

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
            eventually(lambda: len(self.packets()) == 2)
        except AssertionError:
            self.fail(str(observations[:2]) + str(self.hub.events)[-1400:])
        eventually(lambda: any(r.get('content') == 'Back on desktop.' for r in self.store.read('test/chat.jsonl')))
        sent = self.packets()
        self.assertEqual([p['user_id'] for p in sent], [2002, 1200])
        main = [r for r in self.store.read('test/chat.jsonl') if r.get('source') == 'qq']
        self.assertEqual([r['content'] for r in main], ['Your QQ copy.'])
        self.assertTrue(main[0]['qq_message_id'])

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
        self.assertEqual(len(self.packets()), 2)

    def test_delayed_reply_keeps_its_qq_destination_after_desktop_turn(self):
        from datetime import datetime, timedelta

        from tests.test_free_reply import _tool_message

        pending = self.store.root / 'test/reply-later.json'
        self.script = lambda messages, tools: _tool_message(
            ('later', 'reply_later', {'minutes': 5, 'note': 'circle back'})
        )
        self.endpoint.emit(1200, 70, 'Tell me on this chat when you know.')
        eventually(lambda: pending.exists() and not self.hub.busy)
        due = next(
            r for r in json.loads(pending.read_text(encoding='utf-8'))['pending'] if r['state'] == 'pending'
        )
        self.assertEqual(due.get('reply_route'), ['qq', '1001', '1200'])
        self.script = None
        self.hub.submit('Unrelated desktop subject.', 'desktop-next', source='desktop')
        eventually(lambda: any(r.get('content') == 'An ordinary reply.' for r in self.store.read(self.chat.path)))
        self.assertFalse(any(op == 'send_private_msg' for op, _ in self.endpoint.calls))
        self.script = lambda messages, tools: SimpleNamespace(content='The delayed answer.', tool_calls=[])
        with patch('veil.chat.reply_cadence.datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat(due['due']) + timedelta(seconds=1)
            self.hub.next_calendar_poll = 0
            self.wait_for_reply()
            eventually(lambda: not self.hub.busy)
        self.assertEqual(json.loads(pending.read_text(encoding='utf-8'))['pending'][0]['state'], 'replied')
        self.assertTrue(any(e.get('text') == 'An ordinary reply.' for e in self.hub.events))
        replies = self.packets()
        self.assertEqual(
            [(r['user_id'], r['message'][0]['data']['text']) for r in replies], [(1200, 'The delayed answer.')]
        )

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
        sends = self.packets()
        self.assertEqual([p['user_id'] for p in sends], [2002, 1200])
        self.script = None
        self.hub.submit('What did you do?', 'next-desktop', source='desktop')
        eventually(lambda: any('What did you do?' in str(request[0]) for request in self.requests))
        self.assertIn('during an autonomous wake via QQ', str(self.requests[-1][0]))

    def test_owner_sticker_is_an_image_in_both_protocol_and_timeline(self):
        from veil.chat.tool_dispatch import invoke_mcp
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
        sent = self.packets()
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
        eventually(lambda: len(self.packets()) == 2)
        self.assertEqual({p['user_id'] for p in self.packets()}, {1200})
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
                self.assertEqual(compositor.submit(f'part {index}', message_id, source=source).status, 'accepted')
            batch = compositor._chat_batch(compositor.input_coordinator.take())
            self.chat.send(str(batch), user_events=batch.user_events)
            remote = self.packets()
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

        url = 'https://example.invalid/a.png'
        with (
            patch.object(self.hub, 'submit', side_effect=broken),
            patch('veil.integrations.qq_adapter.external_image', return_value=(PNG, 'image/png')),
        ):
            self.owner_album(110, 'Album at the boundary.', url, url, face=9)
            self.assertTrue(stopped.wait(8))
        with patch(
            'veil.integrations.qq_adapter.external_image',
            side_effect=AssertionError('should use the committed images'),
        ):
            self.restart_product()
            self.wait_for_reply()
        user, = self.timeline('user')
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(user['media']['album']), 1)
        self.assertIn('[QQ face 9]', user['content'])
        self.assertEqual([user['media']['id'], user['media']['album'][0]['id']], saved_ids)
        pictures = self.image_parts()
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
        sends = lambda: self.packets()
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

        self.script = lambda *_: _tool_message(('r', 'reply_later', {'minutes': 5, 'note': 'defer'}))
        self.endpoint.emit(1200, 115, 'Think about this?')
        path = self.store.root / 'test/reply-later.json'
        eventually(lambda: path.exists() and not self.hub.busy)
        self.script = None
        self.hub.submit('Something else on desktop.', 'unrelated-desktop', source='desktop')
        eventually(lambda: not self.hub.busy and any(e['kind'] == 'assistant' and e['text'] == 'An ordinary reply.'
                                                    for e in self.hub.events))
        self.script = lambda *_: SimpleNamespace(content='Forced deferred reply.', tool_calls=[])
        self.assertTrue(self.hub.request_reply())
        self.wait_for_reply()
        eventually(lambda: not self.hub.busy)
        self.assertEqual([p['message'][0]['data']['text'] for p in self.packets()], ['Forced deferred reply.'])
        original = self.timeline('user')[0]['message_id']
        self.assertEqual(self.timeline('assistant')[-1]['input_message_ids'], [original])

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
        remote = self.packets()
        self.assertEqual(
            [p['message'] for p in remote], [[{'type': 'text', 'data': {'text': 'Visible postcard.'}}]]
        )
        self.assertNotIn(
            'fictional curiosity', (self.store.root / self.qq.history.path).read_text(encoding='utf-8')
        )
        eventually(lambda: not list((self.store.root / 'test/qq-pending').glob('*.json')))

    def test_manual_retry_of_interrupted_turn_uses_original_qq_route(self):
        from veil.chat.reply_cadence import request_reply
        from veil.core.agent_types import RequestFailed

        def fail(*_):
            raise RequestFailed('fixture: temporary provider disconnect')

        self.script = fail
        self.endpoint.emit(1200, 118, 'Resume this here when the model recovers.')
        eventually(lambda: any('temporary provider disconnect' in str(e.get('text', '')) for e in self.hub.events))
        self.assertIsNone(self.chat.paused_tasks.paused_task())
        self.restart_product()
        self.script = lambda *_: SimpleNamespace(content='Resumed on QQ.', tool_calls=[])
        request_reply(self.chat, {}, self.hub.output)
        sent = self.packets()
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
            self.owner_album(119, 'Two pictures.', first, second)
            self.assertTrue(stop.wait(8))
            self.restart_product()
            self.wait_for_reply()
        self.assertEqual(calls, [first, second, second])
        user, = self.timeline('user')
        self.assertEqual([user['media']['name'], user['media']['album'][0]['name']], ['qq-1.png', 'qq-2.png'])

    def test_lab_photo_is_preserved_in_profile_and_private_message_payloads(self):
        from veil.chat.tool_dispatch import invoke_mcp
        from veil.tools.tools_agent import FilesystemTools

        cfg = replace(self.chat.cfg, tools={**self.chat.cfg.tools, 'lab': 'lab'})
        files = FilesystemTools(self.root, cfg, self.store)
        (files.lab / 'fixture.png').write_bytes(PNG)
        self.chat.attachment_reader = files.read_lab_attachment
        actions = [
            ('friend', {'action': 'nickname', 'value': 'Fictional Peter'}, 'set_qq_profile'),
            ('friend', {'action': 'avatar', 'value': 'lab/fixture.png'}, 'set_qq_avatar'),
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
            receipts['send_private_msg']['message'][0]['data']['file'],
        ):
            self.assertEqual(base64.b64decode(image.removeprefix('base64://')), PNG)
