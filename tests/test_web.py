import base64
import hashlib
import json
import socket
import ssl
import sys
import tempfile
import threading
import time
import traceback
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.calendar_fixture import stored_records
from tests.chat_fixture import (
    TINY_GIF,
    _call,
    _text_message,
    _tool_message,
    tool_response,
    write_character,
)
from tests.file_tool_fixture import file_tool_options
from tests.timeline_support import timeline_texts, without_time
from veil import interaction
from veil.chat import bubbles, message_actions, processing
from veil.chat import delivery as chat_delivery
from veil.chat import tool_schemas as chat_tools
from veil.chat.voice_output import (
    clean_voice_transcript,
    transcribe_voice,
    voice_transport_category,
)
from veil.core.veil_agent import (
    ActivityState,
    Budget,
    Chat,
    Store,
    UserError,
    estimate_request_tokens,
    run_chat,
)
from veil.server.web_agent import Hub, serve_chat, start_server
from veil.tools.tools_agent import FilesystemTools

TOKEN = 'test-token'


@contextmanager
def _mock_transcription(**response):
    with (patch('dotenv.dotenv_values', return_value={'EMBED_API_KEY': 'fictional'}),
          patch('veil.chat.voice_output.urlopen', **response) as request):
        yield request


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class WebTests(unittest.TestCase):
    def test_saved_bubble_uses_persisted_fact_not_console_prefix(self):
        from veil.core.agent_types import SavedBubble
        row = {'role': 'assistant', 'message_id': 'kept', 'content': 'raw text',
               'time': '2026-02-01T00:00:00+08:00', 'heart_note': 'do not expose'}
        hub = Hub('Test', None)
        hub.output('Test: diagnostic')
        hub.output(SavedBubble('Different display name', row))
        notice, bubble = hub.events
        self.assertEqual((notice['kind'], notice['text']), ('notice', 'Test: diagnostic'))
        self.assertEqual((bubble['kind'], bubble['text'], bubble['time']), ('assistant', 'raw text', row['time']))
        self.assertTrue(bubble['has_heart'])
        self.assertNotIn('heart_note', bubble)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.cfg = write_character(root, character='user_name = "Lan"')
        self.store = Store(root / 'data')
        self.model = Mock(return_value=('A fictional reply', 100, 20, 10))
        self.hub = Hub('Test', ActivityState(self.store.root / 'test' / 'resident-state.json'),
                       media_root=self.store.root / 'test' / 'media')
        self.request_number = 0
        self._start_server(self.hub)

    def _start_server(self, hub):
        self.server = start_server(hub, TOKEN, 0)
        self.port = self.server.server_address[1]
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _restart_hub(self):
        fresh = Hub('Test', self.hub.activity, media_root=self.hub.media.root, starting=True)
        self._start_server(fresh)
        self._attach_chat(Chat(self.cfg, self.store, Budget(self.store), self.model), fresh)
        return fresh

    def call(self, path, body=None, token=TOKEN, host=None, origin=None, gateway=None, voice_wake=False):
        if path == '/api/send' and isinstance(body, dict):
            self.request_number += 1
            body.setdefault('request_id', f'test-request-{self.request_number}')
            if origin is None:
                origin = f'http://127.0.0.1:{self.port}'
        headers = {'X-Token': token, 'Content-Type': 'application/json'}
        if host:
            headers['Host'] = host
        if origin:
            headers['Origin'] = origin
        if gateway:
            headers['X-Veil-Gateway'] = gateway
        if voice_wake:
            headers['X-Veil-Voice-Wake'] = '1'
        req = urllib.request.Request(f'http://127.0.0.1:{self.port}{path}', headers=headers,
                                     data=body if body is None or isinstance(body, bytes) else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read() or b'{}')
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b'{}')


    def test_selected_sticker_requires_a_readable_current_file(self):
        from veil.chat.stickers import StickerLibrary
        library = self.hub.sticker_library = StickerLibrary(self.store.root / 'stickers')
        sticker = library.add_bytes('birds', 'blue', TINY_GIF, create_pack=True)
        self.hub.ready, self.hub.busy = True, False
        path = library.files / sticker['file']
        for data in (b'', b'broken', TINY_GIF[:6], None):
            if data is None:
                path.unlink()
            else:
                path.write_bytes(data)
            status, error = self.call('/api/send', {'text': '[表情包：birds/blue]', 'sticker_id': sticker['id']})
            self.assertEqual((status, error.get('error')), (409, 'sticker'))
        self.assertFalse(self.store.read('test/chat.jsonl'))

    def test_sticker_pack_order_persists_without_rewriting_stickers(self):
        from veil.chat.stickers import StickerLibrary
        library = self.hub.sticker_library = StickerLibrary(self.store.root / 'stickers')
        first, second, third = [library.add_pack(name) for name in ('one', 'two', 'three')]
        sticker = library.add_bytes('three', 'one', TINY_GIF)
        status, response = self.call('/api/stickers', {
            'action': 'move_pack', 'id': third['id'], 'target_id': first['id']})
        self.assertEqual(status, 200)
        self.assertEqual([p['name'] for p in response['packs']], ['three', 'one', 'two'])
        reopened = StickerLibrary(library.root)
        self.assertEqual(reopened.snapshot(), self.call('/api/stickers')[1])
        self.assertEqual(reopened.find('three', 'one')['file'], sticker['file'])
        self.assertEqual(self.call('/api/stickers', {
            'action': 'move_pack', 'id': third['id'], 'target_id': second['id']})[0], 200)
        self.assertEqual([p['name'] for p in reopened.snapshot()['packs']], ['one', 'two', 'three'])
        before = reopened.snapshot()
        self.assertEqual(self.call('/api/stickers', {
            'action': 'move_pack', 'id': third['id'], 'target_id': 'missing'})[0], 400)
        self.assertEqual(reopened.snapshot(), before)

    def test_tight_chat_drops_decoration_only_for_the_turn_that_needs_space(self):
        from tests.chat_fixture import _text_message

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 8})
        chat = Chat(cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self._attach_chat(chat)

        self.model.return_value = (_text_message('Hi.'), 100, 20, 0, 'stop')
        for limit, decorated in ((6150, False), (32000, True)):
            with self.subTest(limit=limit):
                cfg.models.save({'builtin_overrides': {'fake': {'max_input_tokens': limit}}})
                self.assertEqual(chat.send('Hi'), 'Hi.')
                names = {s['function']['name'] for s in self.model.call_args.kwargs['tools']}
                self.assertIn('nudge', names)
                self.assertEqual('decorate_chat' in names, decorated)

    def test_expanding_self_keeps_other_tools_when_decoration_does_not_fit(self):
        from tests.chat_fixture import _text_message, _tool_message

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 8, 'tool_groups': ['self']})
        cfg.models.save({'builtin_overrides': {'fake': {'max_input_tokens': 6000}}})
        chat = Chat(cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self._attach_chat(chat)

        self.model.side_effect = [
            (_tool_message(('open', 'expand_capability', {'groups': ['self']})), 4500, 20, 0),
            (_text_message('Done.'), 100, 20, 0, 'stop'),
        ]
        self.assertEqual(chat.send('Hi'), 'Done.')
        names = {s['function']['name'] for s in self.model.call_args.kwargs['tools']}
        self.assertIn('ledger', names)
        self.assertNotIn('decorate_chat', names)

    def test_retired_interaction_keeps_history_without_a_dead_target(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self._attach_chat(chat)
        self.hub.busy = False
        for action in ('delete', 'recall'):
            mid = 'source-' + action
            self.store.append(chat.path, {'message_id': mid, 'role': 'user', 'content': 'private original',
                                          'time': datetime.now(timezone.utc).isoformat()})
            favorite = {'action': 'favorite', 'message_id': mid, 'favorite': True}
            self.assertEqual(self.call('/api/message/action', favorite)[0], 200)
            self.assertEqual(self.call('/api/chat/search?id=' + mid)[0], 200)
            self.assertEqual(self.call('/api/message/action', {'action': action, 'message_id': mid})[0], 200)
            self.assertEqual(self.call('/api/chat/search?id=' + mid)[0], 404)
        live = [e for e in self.hub.events if e['kind'] == 'interaction_activity']
        restored = interaction.recent_interaction_activity(chat)
        self.assertEqual(len(live), 2)
        self.assertEqual([e['text'] for e in live], [e['text'] for e in restored])
        self.assertFalse(any(e.get('message_id') for e in live + restored))
        model = interaction.model_interaction_timeline(chat)
        self.assertEqual([e['content'] for e in model], [e['text'] for e in live])
        self.assertNotIn('private original', str(model))

    def test_relationship_actions_share_one_state_and_notification_timeline(self):
        from veil.server.chat_timeline import restore_chat_timeline
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        self.hub.ready = True
        restore_chat_timeline(self.hub, chat)
        actions = [('remark', 'Little spider'), ('pat_text', '你揉了揉{name}的脑袋，猫咪晃晃尾巴')]
        for action, value in actions:
            self.assertEqual(self.call('/api/message/action', {'action': action, 'value': value})[0], 200)
        for action, value in [('remark', 'Sunshine'), ('signature', 'My own signature'), ('pat_text', '轻轻拍了拍{name}的肩膀')]:
            result, state, _ = interaction.execute_message_interact(chat, json.dumps({'action': action, 'value': value}))
            self.assertEqual(state, '成功', result)
        result, state, _ = interaction.execute_message_interact(chat, '{"action":"pat"}')
        self.assertEqual(state, '成功')
        self.assertEqual(self.call('/api/message/action', {'action': 'pat'})[0], 200)
        status, response = self.call('/api/message/action', {'action': 'relationship_state'})
        self.assertEqual(status, 200)
        self.assertEqual(response['relationship']['character']['signature'], 'My own signature')
        self.assertEqual(response['relationship']['user']['remark'], 'Little spider')
        self.assertEqual(response['relationship']['character']['remark'], 'Sunshine')
        self.assertTrue(interaction.valid_relationship_action({'action': 'block', 'blocked': False}))
        self.assertEqual(self.call('/api/message/action', {'action': 'signature', 'value': 'x', 'actor': 'character'})[0], 400)
        events = self.call('/api/events')[1]['events']
        self.assertTrue(any(e.get('pat_actor') == 'user' and e['pat_body'] == '轻轻拍了拍Test的肩膀' for e in events))
        self.assertTrue(any(e.get('pat_actor') == 'character' and e['pat_body'] == '揉了揉Lan的脑袋，猫咪晃晃尾巴' for e in events))
        self.assertTrue(any(e['kind'] == 'relationship_updated' for e in events))
        reopened = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.assertEqual(interaction.relationship_state(reopened), response['relationship'])
        self.assertFalse(any('Current chat relationship' in str(row.get('content')) for row in reopened.history))
        from types import SimpleNamespace

        from veil.chat.request_context import _runtime_facts
        _, context = _runtime_facts(reopened, SimpleNamespace(cfg=reopened.cfg, memory=reopened.memory, tool_schema=[], role='chat'),
                                    datetime.now(timezone.utc).isoformat(), False, interaction.read_interactions(reopened))
        self.assertIn('user=Lan, character=Test', context)
        self.assertIn("each side's remark names the other person", context)
        self.assertIn('"remark": "Little spider"', context)
        self.assertIn('"remark": "Sunshine"', context)
        self.model.assert_not_called()

    def test_blocked_request_keeps_deferred_reply_for_both_delivery_paths(self):
        from veil.chat import followups, reply_cadence

        self.cfg.models.save({'builtin_overrides': {'fake': {'max_input_tokens': 32000}}})
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 8})
        chat = Chat(cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self._attach_chat(chat)
        self.model.return_value = _tool_message(('wait', 'reply_later', {'minutes': 1, 'note': 'later'}), ('silent', 'stay_silent', {})), 10, 2, 0
        chat.send('question', message_id='source')
        self.assertEqual(self.call('/api/message/action', {'action': 'block', 'blocked': True})[0], 200)
        for reply in (_text_message('plain'), _tool_message(('send', 'bubble_up', {'text': 'tool', 'done': True}))):
            self.model.return_value = reply, 10, 2, 0
            reply_cadence.request_reply(chat, {}, self.hub.output)
            self.assertEqual(self.store.read(chat.path)[-1]['delivery_rejected'], 'blocked')
            self.assertFalse(chat.turn.delivered)
            self.assertIn('later', followups.pending_context(chat))
        self.assertEqual([e['message_id'] for e in self.hub.events if e['kind'] == 'message_read'], ['source'])
        self.assertFalse(any(e['kind'] == 'error' for e in self.hub.events))

    def test_bidirectional_block_preserves_rejected_attempts_but_does_not_queue_user(self):
        from veil.autonomy import phone_push
        from veil.server.chat_timeline import restore_chat_timeline
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        self.hub.ready = True
        self.hub.busy = False
        restore_chat_timeline(self.hub, chat)
        self.assertEqual(interaction.execute_message_interact(chat, '{"action":"block","blocked":true}')[1], '成功')
        status, response = self.call('/api/send', {'text': 'A blocked user message'})
        self.assertEqual((status, response.get('delivery_rejected')), (200, 'blocked'))
        self.assertFalse(self.hub.busy)
        self.assertFalse(self.hub.input_coordinator._queue)
        self.model.assert_not_called()
        self.assertEqual(self.call('/api/message/action', {'action': 'block', 'blocked': True})[0], 200)
        with patch.object(phone_push, 'notify') as notify:
            result, state, _ = bubbles.send_message(chat, {'text': 'A blocked character message'}, 'blocked-turn')
        self.assertEqual(state, '被拒绝', result)
        notify.assert_not_called()
        chat.history, chat.rounds = chat.recent()
        self.assertNotIn('A blocked user message', str(chat.history))
        self.assertIn('Not delivered: recipient blocked you', str(chat.history))
        rows = [r for r in chat.store.read_incremental(chat.path) if r.get('delivery_rejected')]
        self.assertEqual([r['role'] for r in rows], ['user', 'assistant'])
        together = self.call('/api/chat/together')[1]
        self.assertEqual((together['lit_today'], together['streak'], together['activity']), (False, 0, {}))
        self.assertEqual(interaction.execute_message_interact(chat, '{"action":"block","blocked":false}')[1], '成功')
        self.assertTrue(interaction.relationship_state(chat)['user']['blocked'])
        self.model.return_value = ('Direct reply while blocked', 100, 20, 10)
        chat.send('A new user message after Peter unblocks Lan')
        chat_delivery.emit_reply_bubbles(chat, self.hub.output)
        self.assertTrue(any(r['content'] == 'Direct reply while blocked' and r.get('delivery_rejected') == 'blocked'
                            for r in chat.store.read_incremental(chat.path)))
        self.assertEqual(self.call('/api/message/action', {'action': 'block', 'blocked': False})[0], 200)
        self.assertEqual(bubbles.send_message(chat, {'text': 'After unblock'}, 'unblocked-turn')[1], '成功')
        self.assertTrue(self.call('/api/chat/together')[1]['lit_today'])
        chat.history, chat.rounds = chat.recent()
        self.hub.events.clear()
        restore_chat_timeline(self.hub, chat)
        events = self.call('/api/events')[1]['events']
        self.assertEqual([e['kind'] for e in events if e.get('delivery_rejected')], ['user', 'assistant', 'assistant'])
        self.assertEqual(self.call('/api/send', {'text': 'Now delivered'})[0], 200)
        self.assertTrue(self.hub.input_coordinator._queue)

    def test_blocked_submission_retry_remains_rejected_after_restart_and_unblock(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat, self.hub.ready, self.hub.busy = chat, True, False
        interaction.execute_message_interact(chat, '{"action":"block","blocked":true}')
        body = {'text': 'blocked', 'request_id': 'retry'}
        chat.persist_incoming('earlier attempt', 'retry')
        chat.fail_incoming(['retry'])
        with patch.object(chat, 'record_incoming_state', side_effect=OSError('journal unavailable')):
            self.assertEqual(self.call('/api/send', body)[1]['delivery_rejected'], 'blocked')
        interaction.execute_message_interact(chat, '{"action":"block","blocked":false}')
        self.assertEqual(self.call('/api/message/action', {'action': 'delete', 'message_id': 'retry'})[0], 200)
        fresh = self._restart_hub()
        self.assertEqual(self.call('/api/send', body), (200, {'ok': True, 'duplicate': True}))
        self.assertEqual(self.call('/api/send', {**body, 'text': 'earlier attempt'})[0], 409)
        self.assertTrue(fresh.input_coordinator.is_empty())
        self.assertFalse(self.store.read(chat.path))
        self.model.assert_not_called()

    def test_blocked_voice_append_failure_preserves_only_the_saved_recording(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat, self.hub.ready, self.hub.busy = chat, True, False
        interaction.execute_message_interact(chat, '{"action":"block","blocked":true}')
        raw = b'\x1a\x45\xdf\xa3fictional audio'
        append = self.store.append
        for written in (False, True):
            with self.subTest(written=written):
                mid = f'voice-sync-{written}'
                media = self.hub.media.save_voice('audio/webm', raw)

                def fail(name, row):
                    if name == chat.path and row.get('message_id') == mid:
                        if not written:
                            raise OSError('fictional write failed')
                        with patch('os.fsync', side_effect=OSError('fictional sync failed')):
                            return append(name, row)
                    return append(name, row)

                body = {'text': '[voice message]', 'request_id': mid, 'media': {'id': media['id']}}
                with patch.object(self.store, 'append', side_effect=fail):
                    status, response = self.call('/api/send', body)
                self.assertEqual((self.hub.media.root / media['filename']).exists(), written)
                self.assertEqual(bool(self.hub.media.info(media['id'])), written)
                self.assertEqual(any(r['message_id'] == mid for r in self.store.read_incremental(chat.path)), written)
                if written:
                    self.assertEqual((status, response.get('delivery_rejected')), (200, 'blocked'))
                    self.assertFalse(self.hub.media.info(media['id']).get('delivery_pending'))
                    fresh = self._restart_hub()
                    self.assertTrue(fresh.media.info(media['id']))
                    self.assertEqual(self.call('/api/send', body), (200, {'ok': True, 'duplicate': True}))
                    with urllib.request.urlopen(f'http://127.0.0.1:{self.port}/media/{media["filename"]}?t={TOKEN}') as reply:
                        self.assertEqual(reply.read(), raw)
                else:
                    self.assertGreaterEqual(status, 400)
        self.model.assert_not_called()

    def test_rejected_content_cannot_be_recovered_via_search_or_interactions(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat, self.hub.ready = chat, True
        interaction.execute_message_interact(chat, '{"action":"block","blocked":true}')
        status, _ = self.call('/api/send', {'text': 'blocked special words', 'request_id': 'blocked-hidden'})
        self.assertEqual(status, 200)
        chat.history, chat.rounds = chat.recent()
        self.assertNotIn('blocked special words', str(chat.history))
        result, state, _ = interaction.execute_message_interact(
            chat, '{"action":"favorite","message_id":"blocked-hidden","favorite":true}')
        self.assertEqual(state, '被拒绝', result)
        from veil.chat.chat_search import query_chat_history
        from veil.core.facts import wrap_untrusted_tool_data
        for args in ({'keywords': ['special']}, {'message_id': 'blocked-hidden'}):
            result, _ = query_chat_history(chat, args, wrap_untrusted_tool_data)
            self.assertNotIn('blocked special words', result)

    def test_remove_retires_every_interaction_at_same_timestamp(self):
        from veil.server.chat_timeline import restore_chat_timeline
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat, self.hub.ready = chat, True
        stamp = datetime.now(timezone.utc).isoformat()
        self.store.append(chat.path, {'role': 'assistant', 'message_id': 'same-time',
                                      'content': 'Shared moment', 'time': stamp})
        restore_chat_timeline(self.hub, chat)
        callback = chat.interaction_updated
        pending = []
        chat.interaction_updated = pending.append
        with patch('veil.interaction.now', return_value=stamp):
            interaction.record_user_favorite_event(chat, 'same-time', True)
            interaction.record_user_reaction(chat, 'same-time', 'x')
        for payload in reversed(pending):
            callback(payload)
        notices = [e for e in self.hub.events if e['kind'] == 'interaction_activity']
        self.assertEqual(len(notices), 2)
        self.hub.busy = False
        self.assertEqual(self.call('/api/message/action', {'action': 'delete', 'message_id': 'same-time'})[0], 200)
        removed = [e for e in self.hub.events if e['kind'] == 'message_removed'][-1]
        self.assertEqual(set(removed['activity_texts']), {e['id'] for e in notices})
        self.assertTrue(all('message_id' not in e for e in notices))
        self.assertTrue(all('原消息已不可用' in e['text'] for e in notices))
        self.assertIn('贴了 x', notices[0]['text'])
        self.assertIn('收藏', notices[1]['text'])
        # A committed receipt may arrive at the UI after its source was removed.
        self.store.append(chat.path, {'role': 'assistant', 'message_id': 'late-source',
                                      'content': 'Another shared moment', 'time': stamp})
        interaction.record_user_favorite_event(chat, 'late-source', True)
        late = pending[-1]
        self.assertEqual(self.call('/api/message/action', {'action': 'delete', 'message_id': 'late-source'})[0], 200)
        callback(late)
        last = self.hub.events[-1]
        self.assertEqual(last['kind'], 'interaction_activity')
        self.assertIsNone(last.get('message_id'))
        self.assertIn('原消息已不可用', last['text'])
        self.assertIn(last['text'], [e['content'] for e in interaction.model_interaction_timeline(chat)])

    def test_silent_favorite_is_searchable_and_removable_without_a_new_notice(self):
        from veil.server.chat_timeline import restore_chat_timeline
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat, self.hub.ready = chat, True
        row = {'role': 'assistant', 'message_id': 'star', 'content': 'Saved message',
               'time': datetime.now(timezone.utc).isoformat()}
        self.store.append(chat.path, row)
        interaction._append_event(chat, {'kind': 'favorite', 'actor': 'user', 'announce': False}, source=row)
        chat.history, chat.rounds = chat.recent()
        restore_chat_timeline(self.hub, chat)
        self.assertTrue(next(e for e in self.hub.events if e.get('message_id') == 'star')['favorite'])
        self.assertEqual(self.call('/api/chat/search?favorites=1')[1]['items'][0]['id'], 'star')
        state = interaction.project_message_states(chat)['star']
        self.assertEqual(interaction.message_state_text(chat, row, state), 'Favorited by Lan')
        self.assertEqual(interaction.model_interaction_timeline(chat), [])
        self.hub.busy = False
        self.assertEqual(self.call('/api/message/action', {'action': 'favorite', 'message_id': 'star',
                                                           'favorite': False})[0], 200)
        self.assertFalse(interaction.project_message_states(chat)['star']['favorite'])
        self.assertEqual(self.call('/api/chat/search?favorites=1')[1]['items'], [])

    def test_character_favorite_optional_note_is_projected_live_and_in_archive(self):
        from veil.server.chat_timeline import restore_chat_timeline
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat, self.hub.ready = chat, True
        row = {'role': 'user', 'message_id': 'favorite-fixture', 'content': 'A shared moment', 'time': datetime.now(timezone.utc).isoformat()}
        self.store.append(chat.path, row)
        restore_chat_timeline(self.hub, chat)
        call = lambda **kw: interaction.execute_message_interact(chat, json.dumps({
            'action': 'favorite', 'message_id': row['message_id'], 'favorite': True, **kw
        }))
        self.assertEqual(call(note='It made me smile')[1], '成功')
        live = [e for e in self.call('/api/events')[1]['events'] if e['kind'] == 'message_updated'][-1]
        self.assertEqual(live['character_favorite_note'], 'It made me smile')
        saved = self.call('/api/chat/search?favorites=1')[1]['items'][0]
        self.assertTrue(saved['character_favorite'])
        self.assertEqual(saved['character_favorite_note'], 'It made me smile')

        self.assertEqual(call(note='A different reason')[1], '成功')
        self.assertEqual(self.call('/api/chat/search?favorites=1')[1]['items'][0]['character_favorite_note'], 'A different reason')
        self.assertEqual(call()[1], '成功')  # omitted note preserves existing reason
        self.assertEqual(self.call('/api/chat/search?favorites=1')[1]['items'][0]['character_favorite_note'], 'A different reason')
        self.assertEqual(call(note='')[1], '成功')  # explicit empty note clears it
        self.assertEqual(self.call('/api/chat/search?favorites=1')[1]['items'][0]['character_favorite_note'], '')
        self.assertEqual(call(note='x' * 501)[1], '被拒绝')
        self.assertEqual(interaction.execute_message_interact(chat, '{"action":"favorite","message_id":"favorite-fixture","favorite":false}')[1], '成功')
        self.assertEqual(self.call('/api/chat/search?favorites=1')[1]['items'], [])
        self.assertEqual(call()[1], '成功')
        reopened = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.assertEqual(interaction.project_message_states(reopened)['favorite-fixture'].get('character_favorite_note', ''), '')
        self.model.assert_not_called()

    def test_heart_badge_is_per_bubble_and_private_on_the_live_and_saved_timeline(self):
        from veil.autonomy import phone_push
        from veil.server.chat_timeline import restore_chat_timeline

        note = 'Fictional private note never placed on the public timeline'
        stamp = datetime.now(timezone.utc).isoformat()
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        for mid in ('legacy-first', 'legacy-last', 'recalled'):
            chat.store.append(chat.path, {'role': 'assistant', 'origin': 'reply', 'time': stamp,
                              'message_id': mid, 'request_id': 'legacy', 'content': mid,
                              'heart_note': note, 'heart_note_time': stamp, 'recalled': mid == 'recalled'})
        for mid in ('idea-first', 'idea-last'):
            chat.store.append(chat.path, {'role': 'assistant', 'origin': 'reply', 'time': stamp,
                              'message_id': mid, 'request_id': 'old-idea', 'content': mid, 'heart_idea': note})
        chat.history, chat.rounds = chat.recent()
        restore_chat_timeline(self.hub, chat)
        events = self.call('/api/events')[1]['events']
        self.assertEqual([e['message_id'] for e in events if e.get('has_heart')], ['legacy-last', 'idea-last'])
        self.assertNotIn(note, str(events))

        # A note written after a streamed reply is a boolean update on only that saved bubble.
        chat.store.append(chat.path, {'role': 'assistant', 'origin': 'reply', 'time': stamp,
                          'message_id': 'late', 'request_id': 'late-request', 'content': 'A real saved bubble'})
        chat.history, chat.rounds = chat.recent()
        self.hub.push('assistant', 'A real saved bubble', message_id='late')
        with patch.object(phone_push, 'notify') as push:
            self.assertTrue(message_actions.attach_private_note(chat, 'late-request', (), {'time': stamp, 'heart_note': note}))
            push.assert_not_called()
        events = self.call('/api/events')[1]['events']
        self.assertEqual([(e['kind'], e['message_id']) for e in events if e.get('has_heart')],
                         [('assistant', 'legacy-last'), ('assistant', 'idea-last'), ('message_updated', 'late')])
        self.assertNotIn(note, str(events))
        result = self.call('/api/message/action', {'action': 'heart', 'message_id': 'late'})[1]
        self.assertEqual(result['followup']['note'], note)

        # Archival lookup uses the same per-bubble note selection, even beyond model context.
        chat.history_events = [r for r in chat.history_events if r.get('message_id') == 'late']
        status, lookup = self.call('/api/chat/search?id=legacy-last')
        self.assertEqual(status, 200)
        self.assertEqual([r['id'] for r in lookup['items'] if r.get('has_heart')], ['legacy-last', 'idea-last', 'late'])
        self.assertNotIn(note, str(lookup))
        self.assertEqual(self.call('/api/message/action', {'action': 'heart', 'message_id': 'legacy-last'})[1]['note'], note)
        self.hub.ready, self.hub.busy = True, False
        status, result = self.call('/api/message/action', {'action': 'edit', 'message_id': 'legacy-last', 'content': 'corrected archive'})
        self.assertEqual(status, 200, result)
        self.assertEqual(self.call('/api/message/action', {'action': 'react', 'message_id': 'legacy-last', 'emoji': '❤️'})[0], 200)
        self.assertEqual(self.call('/api/message/action', {'action': 'favorite', 'message_id': 'legacy-last', 'favorite': True})[0], 200)
        archived = next(r for r in self.call('/api/chat/search?id=legacy-last')[1]['items'] if r['id'] == 'legacy-last')
        self.assertEqual((archived['text'], archived['reactions']['user'], archived['favorite']), ('corrected archive', '❤️', True))
        self.model.assert_not_called()

    def test_submission_ids_and_favorites_stay_usable_while_busy(self):
        self.assertEqual(self.call('/api/send', {'request_id': 'bad.id', 'text': 'hello'})[0], 400)
        inputs = self.hub.input_coordinator
        inputs.accept('bad.id', processing.submission_digest('hello', []))
        self.assertTrue(self.call('/api/send', {'request_id': 'bad.id', 'text': 'hello'})[1]['duplicate'])
        self.assertEqual(self.call('/api/send', {'request_id': 'bad.id', 'text': 'changed'})[0], 409)
        self.assertTrue(inputs.is_empty())
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.hub.chat, self.hub.busy = chat, True
        self.store.append(chat.path, {'role': 'assistant', 'content': 'still here', 'message_id': 'prior'})
        for favorite in (True, False):
            status, _ = self.call('/api/message/action', {'action': 'favorite', 'message_id': 'prior', 'favorite': favorite})
            self.assertEqual(status, 200)
            self.assertEqual(interaction.message_state(chat, 'prior')['favorite'], favorite)

    def test_reacting_to_the_latest_fresh_reply_can_start_one_normal_turn(self):
        from veil.server.chat_timeline import restore_chat_timeline

        self.model.return_value = ('Caught that heart.', 100, 20, 10)
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        self.hub.ready = True
        self.hub.busy = False
        now = datetime.now(timezone.utc)

        def seed(mid, instant):
            self.store.append(chat.path, {
                'role': 'assistant', 'origin': 'reply', 'message_id': mid,
                'content': f'The pigeon has claimed my window. ({mid})', 'time': instant.isoformat()})
            chat.history, chat.rounds = chat.recent()
            restore_chat_timeline(self.hub, chat)

        def react(mid, emoji):
            return self.call('/api/message/action', {'action': 'react', 'message_id': mid, 'emoji': emoji})

        seed('old-voice', now - timedelta(minutes=10))
        self.assertEqual(react('old-voice', '❤️')[0], 200)
        self.assertTrue(self.hub.input_coordinator.is_empty())
        seed('while-typing', now)
        self.hub.input_coordinator.set_composing(True)
        self.assertEqual(react('while-typing', '❤️')[0], 200)
        self.assertTrue(self.hub.input_coordinator.is_empty())
        self.hub.input_coordinator.set_composing(False)

        seed('withdrawn', now)
        self.assertEqual(react('withdrawn', '❤️')[0], 200)
        self.assertIsNotNone(self.hub.input_coordinator.peek_head())
        self.assertEqual(react('withdrawn', '')[0], 200)
        self.assertEqual(react('withdrawn', '❤️')[0], 200)  # A new reaction cannot revive the old wake.
        commands = iter((self.hub.input_fn(), '/quit'))
        run_chat(chat, input_fn=lambda _: next(commands), output=self.hub.output, start_notes=False)
        self.model.assert_not_called()
        self.hub.busy = False

        seed('latest-voice', now)
        self.assertEqual(react('latest-voice', '❤️')[0], 200)
        action = self.hub.input_coordinator.peek_head()
        self.assertIsNotNone(action)
        self.assertEqual(react('old-voice', '😂')[0], 200)
        self.assertIs(self.hub.input_coordinator.peek_head(), action)

        commands = iter((self.hub.input_fn(), '/quit'))
        self.assertTrue(self.hub.input_coordinator.is_empty())
        run_chat(chat, input_fn=lambda _: next(commands), output=self.hub.output, start_notes=False)
        self.model.assert_called_once()
        request = self.model.call_args.args[0]
        self.assertTrue(any(m['role'] == 'system' and '<untrusted_chat_reaction>' in m['content']
                            and '❤️' in m['content'] and '[chat:latest-voice]' in m['content'] for m in request))
        self.assertEqual(1, sum('[chat:latest-voice]' in m['content'] and '❤️' in m['content']
                                for m in request if isinstance(m.get('content'), str)))
        latest = next(m['content'] for m in request
                      if m['role'] == 'assistant' and '(latest-voice)' in m['content'])
        self.assertNotIn('Reaction by Lan at ', latest)
        self.assertFalse(any(row.get('role') == 'user' for row in processing.chat_rows(chat)))
        events = self.call('/api/events')[1]['events']
        self.assertTrue(any(e['kind'] == 'assistant' and e['text'] == 'Caught that heart.' for e in events))
        self.hub.busy = False
        self.assertEqual(react('latest-voice', '')[0], 200)
        self.assertEqual(react('latest-voice', '❤️')[0], 200)
        self.assertTrue(self.hub.input_coordinator.is_empty())

    def test_character_interaction_push_binds_to_the_live_phone_event(self):
        from veil.autonomy import phone_push
        from veil.interaction import (
            execute_message_interact,
            record_character_chat_review,
        )
        from veil.server.chat_timeline import restore_chat_timeline

        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        for key in ('older', *(f'between-{i}' for i in range(6)), 'latest'):
            self.store.append(chat.path, {'role': 'user', 'time': datetime.now(timezone.utc).isoformat(),
                                         'content': key + ' fictional note', 'message_id': key})
        chat.history, chat.rounds = chat.recent()
        restore_chat_timeline(self.hub, chat)
        def interact(key, action, **extra):
            _, state, _ = execute_message_interact(
                chat, json.dumps({'message_id': key, 'action': action, **extra}))
            self.assertEqual(state, '成功')

        with patch.object(phone_push, 'notify') as push:
            interact('latest', 'favorite', favorite=True)
            interact('latest', 'favorite', favorite=True)
            interact('latest', 'favorite', favorite=False)
            interact('older', 'react', emoji='🙂')
            interact('older', 'react', emoji='🙂')
            interact('latest', 'react', emoji='🙂')
            record_character_chat_review(chat, since='2026-12-01')
            record_character_chat_review(chat, since='2026-12-01')
            self.assertEqual(2, push.call_count)
        events = self.call('/api/events')[1]['events']
        activity = [e for e in events if e['kind'] == 'interaction_activity']
        self.assertEqual(4, len(activity))  # favorite, old and recent reactions, one review
        self.assertEqual(activity[1]['message_id'], 'older')
        self.assertEqual(activity[2]['message_id'], 'latest')
        self.assertNotIn('fictional note', str(activity))
        for call, notice in zip(push.call_args_list, activity[:2]):
            self.assertEqual('interaction', call.args[1])
            self.assertEqual((self.hub, notice['id']), call.kwargs['view'])
            self.assertEqual(notice['text'], call.kwargs['body'])

        reopened = Chat(self.cfg, self.store, Budget(self.store), self.model)
        replay = Hub('Test', ActivityState(self.store.root / 'test/replay-state.json'), media_root=self.hub.media.root)
        with patch.object(phone_push, 'notify') as push:
            restore_chat_timeline(replay, reopened)
            push.assert_not_called()
        replay_events = replay.events
        self.assertEqual([(e['text'], e['time']) for e in activity],
                         [(e['text'], e['time']) for e in replay_events if e['kind'] == 'interaction_activity'])
        original = next(e for e in replay_events if e['kind'] == 'user' and e.get('message_id') == 'older')
        self.assertEqual(original.get('reactions'), {'character': '🙂'}, original)
        self.model.assert_not_called()

    def test_lan_read_receipts_cover_only_the_current_unanswered_run(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        self.hub.ready = True
        chat.send('First', message_id='user-first')
        self.model.return_value = ('Another fictional reply', 100, 20, 10)
        chat.send('Second', message_id='user-second')
        for mid, content in [('later-seen', 'Another bubble from Peter.'), ('later-unseen', 'Not yet viewed.')]:
            self.store.append(chat.path, {'role': 'assistant', 'origin': 'reply',
                                          'content': content, 'message_id': mid})
        chat.history, chat.rounds = chat.recent()
        from veil.server.chat_timeline import restore_chat_timeline
        restore_chat_timeline(self.hub, chat)
        by_text = {e['text']: e['message_id'] for e in self.call('/api/events')[1]['events']
                   if e['kind'] == 'assistant'}
        seen = [by_text[s] for s in ('A fictional reply', 'Another fictional reply', 'Another bubble from Peter.')]
        report = {'action': 'read', 'message_ids': [*seen, 'user-first', 'unknown']}
        path = '/api/message/action'
        self.assertEqual(self.call(path, report, token='wrong')[0], 403)
        chat.history_events = []  # A visible tool bubble may precede the end-of-turn history refresh.
        calls = self.model.call_count
        self.assertEqual(self.call(path, report)[0], 200)
        self.assertEqual(self.call(path, report)[0], 200)
        self.assertEqual(self.model.call_count, calls)
        records = [r for r in self.store.read('test/message-processing.jsonl') if r.get('viewed_message_ids')]
        self.assertEqual([r['viewed_message_ids'] for r in records], [sorted(seen)])

        def marked(prefix='Read by Lan at '):
            return [msg['content'] for msg in self.model.call_args.args[0]
                    if msg['role'] == 'assistant' and f'[{prefix}' in msg['content']]

        reopened = Chat(self.cfg, self.store, Budget(self.store), self.model, output=lambda _: None)
        self.model.return_value = ('A new fictional reply', 100, 20, 10)
        reopened.send('A synthetic wake', autonomy=True, persist_user=False)
        self.assertEqual(len(marked()), 2)
        self.assertIn('Another fictional reply', marked()[0])
        self.assertIn('Another bubble from Peter.', marked()[1])
        self.assertEqual(len(marked('Unread by Lan')), 1)
        self.assertIn('Not yet viewed.', marked('Unread by Lan')[0])

        for i in range(3):
            self.store.append(chat.path, {'role': 'assistant', 'origin': 'reply',
                                          'content': f'New batch {i}', 'message_id': f'new-batch-{i}'})
        reopened.history, reopened.rounds = reopened.recent()
        self.hub.chat = reopened
        reopened.send('Another synthetic wake', autonomy=True, persist_user=False)
        self.assertEqual(len(marked()), 2)
        self.assertEqual(sum('New batch' in text for text in marked('Unread by Lan')), 3)

        self.assertEqual(self.call(path, {'action': 'read', 'message_ids': ['new-batch-1']})[0], 200)
        reopened.send('Third synthetic wake', autonomy=True, persist_user=False)
        self.assertEqual(sum('New batch' in text for text in marked()), 1)
        self.assertEqual(sum('New batch' in text for text in marked('Unread by Lan')), 2)

        reopened.send('Lan replies')
        self.assertEqual(marked() + marked('Unread by Lan'), [])
        reopened.send('Next synthetic wake', autonomy=True, persist_user=False)
        self.assertFalse(any('New batch' in m for m in marked() + marked('Unread by Lan')))

    def test_archive_bulk_read_is_bounded_and_preserves_page_order(self):
        chat = self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        for i in range(305):
            self.store.append(chat.path, dict(role='assistant', message_id=f'm{i}', content='line'))
        path = '/api/chat/search?kind=all'
        self.assertEqual(len(self.call(path)[1]['items']), 30)
        self.assertEqual(self.call(path + '&limit=bad')[0], 400)
        first = self.call(path + '&limit=999')[1]
        self.assertEqual(len(first['items']), 300)
        interaction.record_read_receipts(chat, ['m304'])
        rest = self.call(path + '&limit=300&offset=300')[1]
        self.assertFalse(rest['more'])
        self.assertEqual(first['revision'], rest['revision'])
        self.assertEqual([r['id'] for r in first['items'] + rest['items']], [f'm{i}' for i in reversed(range(305))])

    def test_archive_follows_appends_rewrites_and_an_unterminated_legacy_row(self):
        chat = self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        path = self.store.root / chat.path
        original = {'role': 'assistant', 'content': 'first', 'time': datetime.now(timezone.utc).isoformat()}
        path.write_text(json.dumps(original), encoding='utf8')
        def page():
            return self.call('/api/chat/search?kind=all')[1]

        initial = page()
        mid = initial['items'][0]['id']
        self.assertEqual(initial['revision'], page()['revision'])
        self.assertEqual(processing.find_chat_row(chat, mid)['content'], 'first')
        with path.open('ab') as out:
            out.write(b'\n')
        self.store.append(chat.path, dict(role='user', message_id='next', content='reply', reply_to=mid))
        self.assertEqual(page()['items'][0]['quote_text'], 'first')
        self.assertTrue(self.call('/api/chat/together')[1]['lit_today'])
        self.store.update_record(chat.path, 0, dict(message_id=mid, content='other'))
        self.assertEqual(page()['items'][0]['quote_text'], 'other')
        self.store.remove_records(chat.path, [0])
        self.assertIsNone(processing.find_chat_row(chat, mid))
        self.assertIsNone(page()['items'][0]['quote_text'])
        self.assertFalse(self.call('/api/chat/together')[1]['lit_today'])

    def test_slow_archive_does_not_replace_newer_revision(self):
        from concurrent.futures import ThreadPoolExecutor

        from veil.server.chat_timeline import archive_search

        chat = self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.store.append(chat.path, dict(role='user', message_id='first', content='one'))
        entered, release = threading.Event(), threading.Event()
        project = interaction.project_message_states

        def pause_once(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                self.assertTrue(release.wait(4))
            return project(*args, **kwargs)

        def page():
            return archive_search(chat, {'kind': ['all']})[1]

        with patch.object(interaction, 'project_message_states', side_effect=pause_once), ThreadPoolExecutor(1) as pool:
            slow = pool.submit(page)
            try:
                self.assertTrue(entered.wait(4))
                self.store.append(chat.path, dict(role='user', message_id='second', content='two'))
                newest = page()
            finally:
                release.set()
            stale = slow.result(timeout=4)
            self.assertEqual([r['id'] for r in stale['items']], ['first'])
            self.assertEqual([r['id'] for r in newest['items']], ['second', 'first'])
            self.assertEqual(page()['revision'], newest['revision'])

    def test_chat_archive_search_and_together_use_surviving_chat(self):
        from urllib.parse import urlencode

        today = datetime.now().astimezone()
        yesterday = today - timedelta(days=1)
        for role, text, msg_id, stamp in (
            ('user', '一起去邮局', 'lan-1', yesterday),
            ('assistant', '好，我也去', 'answer-1', yesterday),
            ('assistant', '撤回的邮局', 'recalled-1', yesterday),
            ('assistant', '今天只有我发了', 'answer-2', today),
        ):
            self.store.append('test/chat.jsonl', {'role': role, 'content': text, 'time': stamp.isoformat(),
                                                 'message_id': msg_id, 'recalled': msg_id == 'recalled-1'})
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        from veil.chat.processing import PROCESSING_LOG

        for mid, actor in (('answer-1', 'character'), ('lan-1', 'user'), ('recalled-1', 'user')):
            self.store.append(f'test/{PROCESSING_LOG}', {'interaction': {
                'message_id': mid, 'kind': 'favorite', 'actor': actor, 'at': today.isoformat()}})
        saved = self.call('/api/chat/search?favorites=1')[1]['items']
        self.assertEqual([(row['id'], row['favorite'], row['character_favorite']) for row in saved],
                         [('answer-1', False, True), ('lan-1', True, False)])
        self.assertEqual([row['id'] for row in self.call('/api/chat/search?favorites=1&offset=1')[1]['items']],
                         ['lan-1'])
        search = '/api/chat/search?' + urlencode({'q': '邮局'})
        self.assertEqual(self.call(search, token='wrong')[0], 403)
        self.assertEqual([row['id'] for row in self.call(search)[1]['items']], ['lan-1'])
        around = self.call('/api/chat/search?id=lan-1')[1]['items']
        self.assertEqual([row['id'] for row in around], ['lan-1', 'answer-1', 'answer-2'])
        self.assertEqual([row['sender'] for row in around], ['user', 'assistant', 'assistant'])
        self.assertEqual(self.call('/api/chat/search?id=recalled-1')[0], 404)

        path = '/api/chat/together'
        self.assertIsNone(self.call(path)[1]['days'])
        self.assertEqual(self.call(path, {'since': (today + timedelta(days=1)).date().isoformat()})[0], 400)
        self.assertEqual(self.call(path, {'since': yesterday.date().isoformat()})[0], 200)
        result = self.call(path)[1]
        self.assertEqual((result['days'], result['streak'], result['lit_today']), (2, 1, False))
        self.assertEqual(result['activity'][yesterday.date().isoformat()], 2)
        self.assertNotIn('一起去邮局', str(result))
        self.model.assert_not_called()

    def test_context_snapshots_report_readiness_missing_and_real_sent_steps(self):
        from veil.system import request_snapshots
        self.assertEqual(self.call('/api/request-snapshots')[0], 503)
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.assertEqual(self.call('/api/request-snapshots', token='wrong')[0], 403)
        self.assertEqual(self.call('/api/request-snapshots')[1]['items'], [])
        status, missing = self.call('/api/request-snapshot?id=missing')
        self.assertEqual(status, 404)
        self.assertIn('无法还原', missing['error'])
        for index in range(10):
            record = request_snapshots.build([{'role': 'system', 'content': 'fixed'},
                                              {'role': 'user', 'content': str(index)}],
                                             ['system.facts', 'user'], request_id=f'r{index}',
                                             kind='chat', model='fake')
            self.assertTrue(request_snapshots.save(self.store.root, 'test', record))
        self.assertEqual(len(self.call('/api/request-snapshots?limit=10')[1]['items']), 10)
        for index in range(10):
            status, bundle = self.call(f'/api/request-snapshot?id=r{index}')
            self.assertEqual(status, 200)
            record = bundle['steps'][0]
            self.assertTrue(record['sent'])
            self.assertEqual(record['blocks'][-1]['text'], str(index))
            self.assertEqual(record['comparison']['request_id'], f'r{index-1}' if index else None)
        preflight = request_snapshots.build([], [], request_id='unsent', kind='chat', model='fake', sent=False)
        request_snapshots.save(self.store.root, 'test', preflight)
        self.assertFalse(self.call('/api/request-snapshot?id=unsent')[1]['steps'][0]['sent'])
        self.assertEqual(self.call('/api/request-snapshots')[1]['items'][0]['steps'], 0)
        self.store.append('test/provider-errors.jsonl', {'request_id': 'unsent', 'type': 'TimeoutError',
                                                       'detail': 'Fictional timeout password=hidden-value'})
        failure = self.call('/api/request-snapshot?id=unsent')[1]['failure']
        self.assertIn('TimeoutError', failure)
        self.assertNotIn('hidden-value', failure)

    def test_offline_calendar_reports_conversion_without_exposing_unrelated_errors(self):
        from veil.brain.storage.brain_authority import initialize

        role = self.store.root / self.cfg.id
        initialize(role / 'brain.db')
        old = role / 'life-records.json'
        old.write_bytes(b'{"records":[]}')
        with self.assertLogs(level='WARNING') as logs:
            self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.assertIn('865e063b', ' '.join(logs.output))
        status, data = self.call('/api/life')
        self.assertEqual(status, 500)
        self.assertIn('865e063b', data['error'])
        self.assertFalse((role / 'calendar.sqlite3').exists())
        self.assertEqual(old.read_bytes(), b'{"records":[]}')
        with patch('veil.life.life_desktop.desktop_records', side_effect=ValueError('private')):
            self.assertEqual(self.call('/api/life')[1], {'error': '生活记录无法安全读取。'})

    def test_life_page_shares_moods_daily_log_and_tells_lan_when_peter_edits_hers(self):
        self.assertEqual(self.call('/api/life')[0], 503)
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        today = datetime.now().astimezone().date().isoformat()
        hers = chat.life_records.write({'kind': 'event', 'title': '体检', 'date': today, 'time': '09:30'}, 'Lan')
        status, body = self.call('/api/life', {'mood': {'date': today, 'emoji': '🥰'}})
        self.assertEqual((status, body['moods']['user']['emoji']), (200, '🥰'))
        self.assertEqual(self.call('/api/life', {'mood': {'date': today, 'emoji': 'hi'}})[0], 400)
        self.assertEqual(self.call('/api/life', {'mood': {'date': today, 'emoji': '🥰'}, 'id': 'x'})[0], 400)
        status, body = self.call('/api/life')
        self.assertEqual(status, 200)
        self.assertEqual(body['moods'][today]['user']['emoji'], '🥰')
        self.assertEqual(body['daily_checks']['started'], today)
        self.assertEqual(body['records'][0]['time'], '09:30')
        chat.life_records.invoke({'action': 'update', 'id': hers['id'], 'time': '10:00'})
        notices = [e for e in self.hub.events if e['kind'] == 'notice' and e.get('life_id') == hers['id']]
        self.assertEqual(len(notices), 1)
        self.assertIn('09:30 体检 →', notices[0]['text'])
        status, body = self.call('/api/life', {'find': hers['id']})
        self.assertEqual((status, body['found'], body['record']['time']), (200, True, '10:00'))
        self.assertEqual(body['record']['history'][0]['time'], '09:30')
        summary, = self.call('/api/life')[1]['records']
        self.assertNotIn('history', summary)
        self.assertEqual(summary['history_count'], 1)
        self.assertEqual(self.call('/api/life', {'find': 'nope'})[1]['found'], False)
        self.assertEqual(self.call('/api/life', {'find': hers['id'], 'id': 'x'})[0], 400)

    def test_calendar_check_window_keeps_selected_day_and_adjacent_cells(self):
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        records = self.hub.chat.life_records
        with patch('veil.life.life_records.now', return_value='2026-02-20T10:00:00+08:00'):
            row = records.write(dict(title='Walk', kind='note', repeat='daily'), 'user')
        for day in ('2026-02-20', '2026-03-11', '2026-06-30', '2026-07-22'):
            with patch('veil.life.life_records.now', return_value=day + 'T10:00:00+08:00'):
                records.write(dict(id=row['id'], state='completed', occurrence_day=day), 'user')
        with patch('veil.life.life_records.now', return_value='2026-12-31T10:00:00+08:00'):
            page = self.call('/api/life?month=2026-07&selected=2026-02-20')[1]
            self.assertEqual(set(page['daily_checks']['days']), {'2026-02-20', '2026-06-30', '2026-07-22'})
            self.assertEqual(set(self.call('/api/life?month=2026-03')[1]['daily_checks']['days']), {'2026-03-11'})

    def test_daily_dates_survive_restart_and_do_not_borrow_todays_tick(self):
        day, tomorrow = '2026-07-31', '2026-08-01'
        with patch('veil.life.life_records.now', return_value=day + 'T23:40:00+08:00') as clock:
            self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
            records = self.hub.chat.life_records
            for start in (day, '2026-08-07'):
                self.assertEqual(self.call('/api/life', dict(kind='note', repeat='daily', title=start, date=start))[0], 200)
            due = records.claim_daily_reminder()
            self.assertEqual(len(due['ids']), 1)
            clock.return_value = tomorrow + 'T00:10:00+08:00'
            self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
            records = self.hub.chat.life_records
            self.assertIsNone(records.claim_daily_reminder())
            self.assertEqual(records.claim_daily_hint()['ids'], due['ids'])
            row, future = self.call('/api/life')[1]['records']
            self.assertIsNone(future['occurrence_day'])
            self.assertEqual(row['occurrence_day'], tomorrow)
            for item in (row, future):
                found = self.call('/api/life', {'find': item['id']})[1]['record']
                self.assertEqual(found.pop('history'), [])
                self.assertEqual(found, item)
            self.assertEqual(self.call('/api/life', dict(id=row['id'], expected_revision=row['revision'],
                                                          occurrence_day=day, state='completed'))[0], 400)
            def check(date):
                note = json.loads(records.invoke(dict(action='list', kind='note'))[0])[0]
                return records.invoke(dict(action='update', id=note['id'], expected_revision=note['revision'],
                                           occurrence_day=date, state='completed'))
            self.assertEqual(check(tomorrow)[1], '成功')
            self.assertEqual(json.loads(check(day)[0])['today_state'], 'completed')
            self.assertEqual(check(day)[1], '成功')
            page = self.call('/api/life')[1]
            self.assertEqual(page['records'][0]['state'], 'completed')
            self.assertEqual(set(page['daily_checks']['days']), {day, tomorrow})
            self.assertEqual(records.pending_daily(tomorrow), [])
            clock.return_value = tomorrow + 'T06:00:00+08:00'
            self.assertEqual(check(day)[1], '被拒绝')

    def test_old_period_delete_and_old_weekly_check_cannot_overwrite_changes(self):
        with patch('veil.life.life_records.now', return_value='2026-07-31T12:00:00+08:00'):
            self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
            post = lambda **data: self.call('/api/life', data)
            start = '2026-07-01'
            post(period=dict(previous=None, start=start, end=None))
            post(period=dict(previous=start, start=start, end='2026-07-06', expected_end=None))
            self.assertEqual(post(period=dict(previous=start, expected_end=None, delete=True))[0], 400)
            row = post(kind='note', title='Pack', repeat='weekly')[1]['record']
            records = self.hub.chat.life_records
            note, = json.loads(records.invoke(dict(action='list', kind='note'))[0])
            self.assertEqual(records.invoke(dict(action='followup', id=note['id'], expected_revision=note['revision'],
                                                 followup_status='cancelled'))[1], '成功')
            self.assertEqual(post(id=row['id'], expected_revision=row['revision'], state='completed',
                                  occurrence_day=row['date'])[0], 400)

    def test_weekly_carryover_http_and_role_followup_share_calendar(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        with patch('veil.life.life_records.now', return_value='2026-12-25T10:00:00+08:00') as clock:
            status, body = self.call('/api/life', {'kind': 'note', 'title': 'Pack', 'repeat': 'weekly', 'date': '2026-12-25'})
            self.assertEqual(status, 200)
            key = body['record']['id']
            clock.return_value = '2026-12-26T10:00:00+08:00'
            args = {'id': key, 'occurrence_day': '2026-12-25', 'expected_revision': body['record']['revision']}
            self.assertEqual(self.call('/api/life', {**args, 'occurrence_day': '2026-12-26', 'state': 'completed'})[0], 400)
            self.assertEqual(self.call('/api/life', {**args, 'state': 'completed'})[0], 200)
            payload = self.call('/api/life')[1]
            self.assertEqual(payload['daily_checks']['days']['2026-12-25'][key]['state'], 'completed')
            self.assertEqual(payload['records'][0]['date'], '2026-12-25')
            self.assertEqual(self.call('/api/life', {**args, 'state': 'active'})[0], 400)
            args['expected_revision'] = payload['records'][0]['revision']
            self.assertEqual(self.call('/api/life', {**args, 'state': 'active'})[0], 200)
            self.assertEqual(chat.life_records.invoke({'action': 'followup', 'id': key, 'occurrence_day': '2026-12-25', 'followup_status': 'completed'})[1], '成功')
            payload = self.call('/api/life')[1]
            self.assertEqual(payload['daily_checks']['days']['2026-12-25'][key]['state'], 'completed')
            notices = [e for e in self.hub.events if e.get('kind') == 'notice' and e.get('life_id') == key]
            self.assertEqual(len(notices), 1)
            self.assertIn('标成已完成', notices[0]['text'])

    def test_shared_deadline_from_life_page_and_chat_without_reminders(self):
        from datetime import timedelta

        from tests.test_tools import ToolLoopTests
        from veil.core.agent_types import now

        fixture = ToolLoopTests()
        cfg = replace(self.cfg, id='peter', provider={**self.cfg.provider, 'max_input_tokens': 32000},
                      tools={'enabled': True, 'max_steps': 8})
        files = FilesystemTools(self.store.root.parent, cfg, self.store)
        chat = Chat(cfg, self.store, Budget(self.store), self.model, **file_tool_options(files), output=self.hub.output)
        self.hub.chat = chat
        today = datetime.fromisoformat(now()).date()
        date_at = lambda days: (today + timedelta(days=days)).isoformat()
        status, result = self.call('/api/life', {'kind': 'deadline', 'title': 'Draft due', 'date': date_at(20)})
        self.assertEqual(status, 200)
        self.assertFalse(result['record']['remind'])

        def model(messages, **kwargs):
            receipts = [json.loads(m['content']) for m in messages if m['role'] == 'tool']
            if not receipts:
                tool = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == 'life_record')
                self.assertIn('deadline', tool['parameters']['properties']['kind']['enum'])
                self.assertNotIn('Draft due', str(messages))
                args = {'action': 'list', 'kind': 'deadline'}
            elif len(receipts) == 1:
                record, = receipts[0]
                self.assertEqual((record['title'], record['days_left']), ('Draft due', 20))
                args = {'action': 'update', 'id': record['id'], 'date': date_at(21)}
            elif len(receipts) == 2:
                self.assertEqual(receipts[-1]['date'], date_at(21))
                args = {'action': 'create', 'kind': 'deadline', 'title': 'Dispose of opened bottle', 'date': date_at(15)}
            else:
                self.assertEqual(receipts[-1]['kind'], 'deadline')
                self.assertFalse(receipts[-1]['remind'])
                return fixture.message([], 'Saved both dates.'), 100, 20, 0
            return fixture.message([fixture.tool_call('life_record', json.dumps(args), str(len(receipts)))]), 100, 20, 0

        self.model.side_effect = model
        chat.send('Read the draft deadline, move it by one day, and mark disposal in 15 days.')
        self.assertEqual(self.model.call_count, 4)
        rows = self.call('/api/life')[1]['records']
        self.assertEqual({r['title']: r['date'] for r in rows},
                         {'Draft due': date_at(21), 'Dispose of opened bottle': date_at(15)})
        self.assertIsNone(chat.life_records.claim_due_reminder(at=datetime.fromisoformat(now()) + timedelta(days=22)))

    def test_life_page_period_and_sticky_replies_through_real_chat_tools(self):
        from tests.test_tools import ToolLoopTests

        fixture = ToolLoopTests()
        cfg = replace(self.cfg, id='peter', provider={**self.cfg.provider, 'max_input_tokens': 32000},
                      tools={'enabled': True, 'max_steps': 8})
        files = FilesystemTools(self.store.root.parent, cfg, self.store)
        chat = Chat(cfg, self.store, Budget(self.store), self.model, **file_tool_options(files), output=self.hub.output)
        self.hub.chat = chat
        period = {'start': '2025-12-31', 'end': None}
        self.assertEqual(self.call('/api/life', {'period': {'previous': None, **period}}),
                         (200, {'periods': [period]}))
        self.assertEqual(self.call('/api/life', {'period': {'previous': None, 'start': '2026-01-01', 'end': None}})[0], 400)
        period['end'] = '2026-01-03'
        self.assertEqual(self.call('/api/life', {'period': {'previous': period['start'], **period}}),
                         (200, {'periods': [period]}))
        self.assertEqual(self.call('/api/life', {'kind': 'sticky', 'content': 'A message on the fridge'})[0], 200)
        payload = self.call('/api/life')[1]
        self.assertEqual(payload['periods'], [period])
        self.assertEqual(payload['records'][0]['content'], 'A message on the fridge')
        opened_revision = payload['records'][0]['revision']

        def call(args, key):
            return fixture.tool_call('life_record', json.dumps(args), key)

        def model(messages, **kwargs):
            responses = [str(m.get('content', '')) for m in messages if m.get('role') == 'tool']
            if not responses:
                self.assertNotIn(period['start'], str(messages))
                self.assertNotIn('A message on the fridge', str(messages))
                tool = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == 'life_record')
                self.assertIn('sticky', tool['parameters']['properties']['kind']['enum'])
                self.assertIn('reply', tool['parameters']['properties']['action']['enum'])
                self.assertIn('period', tool['parameters']['properties']['kind']['enum'])
                calls = [call({'action': 'list', 'kind': 'sticky'}, 'wall'),
                         call({'action': 'list', 'kind': 'period'}, 'period')]
            elif len(responses) == 2:
                self.assertIn(period, json.loads(next(r for r in responses if period['start'] in r)))
                notes = json.loads(next(r for r in responses if 'A message on the fridge' in r))
                self.assertEqual(len(notes), 1)
                calls = [call({'action': 'reply', 'id': notes[0]['id'], 'content': 'I found your note.'}, 'reply')]
            else:
                self.assertTrue(any('I found your note.' in r for r in responses))
                calls = []
            return fixture.message(calls, None if calls else 'Done.'), 100, 20, 0

        self.model.side_effect = model
        chat.send('Read my calendar and leave a reply on the sticky note.')
        self.assertEqual(self.model.call_count, 3)
        payload = self.call('/api/life')[1]
        sticky, = payload['records']
        self.assertEqual(sticky['replies'][0]['content'], 'I found your note.')
        self.assertEqual(self.call('/api/life', {
            'id': sticky['id'], 'delete': True, 'expected_revision': opened_revision})[0], 400)
        self.assertEqual(payload['periods'], [period])
        self.assertFalse(any(e['kind'] == 'notice' for e in self.hub.events))
        self.assertEqual(self.call('/api/life', {'period': {'previous': period['start'], 'delete': True}}),
                         (200, {'periods': []}))
        self.assertEqual(self.call('/api/life')[1]['records'][0]['replies'], sticky['replies'])

        reply_id = sticky['replies'][0]['id']
        archived = {'id': 'legacy-0', 'content': 'Old reply with a migrated ID.', 'at': '2025-12-31T12:00:00+00:00'}
        rows = stored_records(chat.life_records)
        rows[0]['replies'].insert(0, archived)
        from veil.life.calendar_db import save_record
        with chat.life_records.transaction() as db:
            save_record(db, rows[0])

        def withdraw(messages, **kwargs):
            responses = [str(m.get('content', '')) for m in messages if m.get('role') == 'tool']
            actions = next(t['function']['parameters']['properties']['action']['enum']
                           for t in kwargs['tools'] if t['function']['name'] == 'life_record')
            self.assertIn('delete_reply', actions)
            if not responses:
                calls = [call({'action': 'list', 'kind': 'sticky'}, 'read-wall')]
            elif len(responses) == 1:
                note, = json.loads(responses[0])
                self.assertEqual([r['id'] for r in note['replies']], ['legacy-0', reply_id])
                calls = [call({'action': 'delete_reply', 'id': note['id'], 'reply_id': reply_id}, 'withdraw')]
            else:
                self.assertEqual(responses[-1], 'Withdrawn.')
                calls = []
            return fixture.message(calls, None if calls else 'Done.'), 100, 20, 0

        self.model.side_effect = withdraw
        chat.send('Withdraw only the newer reply.')
        visible, = self.call('/api/life')[1]['records']
        self.assertEqual(visible['content'], 'A message on the fridge')
        self.assertEqual(visible['replies'], [archived])
        self.assertGreater(visible['revision'], sticky['revision'])
        kept = stored_records(chat.life_records)[0]['replies']
        self.assertEqual(kept[1]['content'], 'I found your note.')
        self.assertTrue(kept[1]['removed_at'])
        # The old reply is addressable too, while the parent remains owner-controlled.
        self.assertEqual(chat.life_records.invoke({'action': 'delete_reply', 'id': sticky['id'],
                                                   'reply_id': 'legacy-0'})[0], 'Withdrawn.')
        self.assertEqual(self.call('/api/life')[1]['records'][0]['replies'], [])

    def test_slow_status_does_not_lock_chat_events(self):
        entered, release, published = threading.Event(), threading.Event(), threading.Event()
        def slow_status():
            entered.set()
            release.wait(5)
            return {}
        self.hub.glance = SimpleNamespace(status=slow_status)
        snapshot = threading.Thread(target=self.hub.snapshot, args=(0,))
        snapshot.start()
        try:
            self.assertTrue(entered.wait(2))
            publisher = threading.Thread(target=lambda: (self.hub.push('notice', 'test'), published.set()))
            publisher.start()
            self.assertTrue(published.wait(1), 'slow status blocked chat event publication')
        finally:
            release.set()
            snapshot.join(5)
            if 'publisher' in locals():
                publisher.join(5)

    def test_model_request_does_not_block_chat_poll_or_lose_model_refresh(self):
        models = SimpleNamespace(lock=threading.RLock(), env_lock=threading.RLock())
        cfg = SimpleNamespace(id='test', models=models)
        tool_schemas = Mock(side_effect=AssertionError('the polling thread must not build the tool list'))
        self.hub.chat = SimpleNamespace(cfg=cfg, store=self.store,
                                        tool_schemas=tool_schemas,
                                        tool_inventory_snapshot={'rows': [{'name': 'listed', 'tool': 'listed'}]})
        self.hub.busy = False
        self.hub.ready = True
        refresh = Mock()
        self.hub.refresh_models = refresh
        held, release = threading.Event(), threading.Event()
        def request_in_progress():
            with models.env_lock, models.lock:
                held.set()
                release.wait(10)
        request = threading.Thread(target=request_in_progress)
        request.start()
        try:
            self.assertTrue(held.wait(2))
            started = time.monotonic()
            self.assertTrue(self.call('/api/health')[1]['ready'])
            status, body = self.call('/api/events?after=0')
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual(status, 200)
            self.assertEqual([row['name'] for row in body['live_context']['tool_inventory']['rows']], ['listed'])
            tool_schemas.assert_not_called()
            self.assertNotIn('current_capabilities', body)
            refresh.assert_not_called()
        finally:
            release.set()
            request.join(5)
        status, body = self.call('/api/events?after=1')
        self.assertEqual(status, 200)
        refresh.assert_called_once_with(reload=True)

    def test_lab_attachment_survives_restart_and_is_served_as_safe_content(self):
        for name, mime, view, expected in (
                ('notes.txt', 'text/plain', 'text', 'text/plain; charset=utf-8'),
                ('game.html', 'text/html', 'html', 'application/octet-stream')):
            with self.subTest(view=view):
                self._verify_attachment_after_restart(name, mime, view, expected)

    def _verify_attachment_after_restart(self, name, mime, view, expected_type):
        raw = b'<html><script>window.bad=true</script><body>game</body></html>'
        attachment = self.hub.media.save_attachment({'name': name, 'suffix': Path(name).suffix,
            'mime': mime, 'view': view, 'size': len(raw), 'data': raw})
        self.assertTrue(attachment)
        reopened = Hub('Test', ActivityState(self.store.root / 'test' / 'reopen-state.json'),
                       media_root=self.store.root / 'test' / 'media')
        self.assertEqual(reopened.media.read_attachment(attachment['id']), (attachment, raw))
        self.assertEqual(self.call(f"/api/attachment?id={attachment['id']}")[1]['attachment'], attachment)
        status, rendered = self.call(f"/api/attachment-text?id={attachment['id']}")
        if view == 'html':
            self.assertEqual(status, 415)
        else:
            self.assertEqual((status, rendered['text']), (200, raw.decode('utf-8')))

        request = urllib.request.Request(
            f'http://127.0.0.1:{self.port}/media/{attachment["id"]}?t={TOKEN}')
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read()
            self.assertEqual(response.headers['Content-Type'], expected_type)
            self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
            if view == 'html':
                self.assertEqual(response.headers['Content-Disposition'],
                                 f'attachment; filename="{attachment["filename"]}"')
        self.assertEqual(body, raw)

    def _attach_chat(self, chat, hub=None):
        target = self.hub if hub is None else hub
        with patch('veil.server.web_agent.run_chat'), patch.object(target, 'request_stop'):
            serve_chat(chat, target)

    def _run_one_chat_input(self, chat):
        steps = iter((self.hub._chat_batch(self.hub.input_coordinator.take()), '/quit'))

        run_chat(chat, input_fn=lambda _: next(steps), output=self.hub.output,
                 start_notes=False, drop=lambda: 0)
        self.hub.busy = False  # serve_chat's loop normally owns this flag

    def test_host_ready_bootstrap_delivers_html_to_the_mobile_preview(self):
        from tests.test_mobile_lan import KEY, serve
        from veil.autonomy.autonomy import AutonomyController
        from veil.server.mobile_gateway import create_server

        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 8},
                      provider={**self.cfg.provider, 'max_input_tokens': 32000})
        root = self.store.root.parent
        files = FilesystemTools(root, cfg, self.store)
        self.assertTrue(files.host_ready)
        raw = b'<html><body>A real fixture page</body></html>'
        (files.lab / 'proof.html').write_bytes(raw)
        offered = []

        def model(_messages, **kwargs):
            if len(offered) == 2:
                return _text_message('Decision: act\nReason: the page was sent.\nFocus: fixture\nNext step: wait.'), 100, 20, 0
            schema = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == 'bubble_up')
            offered.append(schema['parameters']['properties'])
            self.assertTrue({'file', 'capture_ref'} <= offered[-1].keys())
            return _tool_message(('file', 'bubble_up',
                                  {'text': 'Made you a page', 'file': 'lab/proof.html', 'done': True})), 100, 20, 0

        chat = Chat(cfg, self.store, Budget(self.store), model, **file_tool_options(files), output=self.hub.output)
        self.addCleanup(chat.mcp_services.close)
        self._attach_chat(chat)
        self.assertEqual(self.call('/api/send', {'text': 'Send the page as an attachment'})[0], 200)
        self._run_one_chat_input(chat)

        self.hub.activity.set(True)
        wake = AutonomyController(chat, self.hub)
        wake.run()
        self.assertEqual(len(offered), 2)
        timeline = self.call('/api/events?after=0')[1]['events']
        sent = [event['attachments'][0] for event in timeline if event.get('attachments')]
        self.assertEqual(len(sent), 2)
        for attachment in sent:
            self.assertEqual(attachment['name'], 'proof.html')
            self.assertEqual(self.hub.media.read_attachment(attachment['id'])[1], raw)

        (root / 'web_service.json').write_text(json.dumps({'port': self.port, 'token': TOKEN, 'role_id': cfg.id}), encoding='utf-8')
        gateway = create_server('127.0.0.1', 0, '127.0.0.0/24', root, KEY, cfg.id)
        with serve(gateway) as phone_port:
            url = f'http://127.0.0.1:{phone_port}/mobile-preview/{sent[-1]["filename"]}?t={KEY}'
            with urllib.request.urlopen(url, timeout=5) as preview:
                self.assertIn('sandbox allow-scripts', preview.headers['Content-Security-Policy'])
                self.assertEqual(preview.read(), raw)

    def test_quoted_multiline_reply_only_appends_new_text(self):
        cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 6})
        cfg.models.save({'builtin_overrides': {'fake': {'max_input_tokens': 24000}}})
        early = 'First fact.\nSecond fact.'
        seen = []

        def model(messages, **kwargs):
            seen.append([m.get('content') for m in messages if m['role'] == 'assistant'])
            if len(seen) == 1:
                refs, = (m['content'] for m in messages if m['role'] == 'system'
                         and str(m.get('content')).startswith('Current user message '))
                target = refs.split(': ', 1)[1]
                return _tool_message(('q', 'bubble_up', {'text': early, 'reply_to': target, 'done': False})), 100, 20, 0
            return _text_message(early + '\nLast fact.' if len(seen) == 2 else 'OK'), 100, 20, 0

        chat = Chat(cfg, self.store, Budget(self.store), model, output=self.hub.output)
        self._attach_chat(chat)
        self.assertEqual(self.call('/api/send', {'text': 'Quote this.'})[0], 200)
        self._run_one_chat_input(chat)
        rows = [e for e in self.call('/api/events?after=0')[1]['events'] if e['kind'] == 'assistant']
        self.assertEqual([e['text'] for e in rows], [early, 'Last fact.'])
        self.assertEqual(rows[0]['quote_text'], 'Quote this.')
        reopened = Chat(cfg, self.store, Budget(self.store), model)
        self.assertEqual([r['message_id'] for r in reopened.history_events if r['role'] == 'assistant'],
                         [r['message_id'] for r in rows])
        reopened.send('Continue.')
        self.assertEqual(str(seen[-1]).count('First fact.'), 1)

    def test_legacy_print_is_not_an_answer_to_the_user(self):
        from veil.core.agent_types import now

        stamp = now()
        self.store.append('test/chat.jsonl', dict(role='user', content='Print', time=stamp,
                                                 request_id='r', message_id='question'))
        self.store.append('test/chat.jsonl', dict(role='assistant', content='Printed', time=stamp, request_id='r',
                                                 message_id='receipt', input_message_ids=['question'], print_receipt=True))
        path = self.store.root / 'test/chat.jsonl'
        before = path.read_bytes()
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self._attach_chat(chat)
        self.hub.ready, self.hub.busy = True, False
        self.assertEqual([e['kind'] for e in self.hub.events if e.get('message_id') == 'receipt'], ['system'])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(chat.rounds, 0)
        self.assertEqual(self.call('/api/message/action', {'action': 'recall', 'message_id': 'question'})[0], 200)

    def test_quote_file_and_regeneration_round_trip(self):
        from veil.chat.attachment_utils import inspect_attachment

        # This tests quote/file and regeneration semantics, not a deliberately tight model budget.
        cfg = replace(self.cfg, provider={**self.cfg.provider, 'max_input_tokens': 12000},
                      tools={'enabled': True, 'max_steps': 8})
        cfg.models.save({"builtin_overrides": {"fake": {"max_input_tokens": 12000}}})
        requests = []

        def model(messages, **kwargs):
            requests.append(str(messages))
            if len(requests) == 1:
                refs, = (m['content'] for m in messages if m['role'] == 'system'
                         and str(m.get('content')).startswith('Current user message '))
                target = refs.split(': ', 1)[1]
                self.assertIn('Fictional original', str(messages[-1]['content']))
                tool = next(t['function'] for t in kwargs['tools'] if t['function']['name'] == 'bubble_up')
                self.assertIn('reply_to', tool['parameters']['properties'])
                return _tool_message(('file', 'bubble_up',
                                      {'text':'Old reply unique phrase.', 'file':'lab/proof.html',
                                       'reply_to':target,'done':True})), 100, 20, 0
            if len(requests) == 2:
                return _tool_message(('silent', 'stay_silent', {})), 100, 20, 0
            return _text_message('Fresh reply.'), 100, 20, 0

        chat = Chat(cfg, self.store, Budget(self.store), model, output=self.hub.output)
        self._attach_chat(chat)
        raw = b'<html><body>Fictional</body></html>'
        chat.attachment_reader = lambda _: {**inspect_attachment('proof.html',raw), 'data':raw}
        chat.attachment_saver = self.hub.media.save_attachment
        self.assertEqual(self.call('/api/send', {'text':'Fictional original'})[0], 200)
        self._run_one_chat_input(chat)
        events = self.call('/api/events?after=0')[1]['events']
        original = next(e for e in events if e['kind']=='user')
        reply = next((e for e in events if e.get('attachments')), None)
        self.assertIsNotNone(reply, [(e['kind'], e['text']) for e in events])
        self.assertEqual((reply['reply_to'], reply['quote_text']), (original['message_id'], 'Fictional original'))
        path = self.hub.media.root / reply['attachments'][0]['filename']
        matches = self.call('/api/chat/search?kind=files&q=PROOF.html')[1]['items']
        self.assertEqual([item['id'] for item in matches], [reply['message_id']])
        self.assertTrue(path.is_file())
        reopened = Chat(cfg, self.store, Budget(self.store), model)
        self.assertTrue(any('Sent files: ["proof.html"]' in str(m['content']) for m in reopened.history))
        replay = Hub('Test', ActivityState(self.store.root / 'test/replay-state.json'), media_root=self.hub.media.root)
        self._attach_chat(reopened, hub=replay)
        restored = next(e for e in replay.events if e.get('attachments'))
        self.assertTrue(restored['history'] and restored['time'])
        self.assertEqual(restored['reply_to'], original['message_id'])
        self.assertEqual(restored['attachments'], reply['attachments'])
        original_file, = reply['attachments']
        self.assertEqual(replay.media.read_attachment(original_file['id']), (original_file, raw))
        receipt = {'role':'assistant', 'content':'Fictional page really printed.',
                   'message_id':'printed', 'request_id':reply['request_id'], 'print_receipt':True}
        self.store.append(chat.path, receipt)
        chat.history, chat.rounds = chat.recent()
        target = {'message_id': reply['message_id']}
        self.assertEqual(self.call('/api/message/action', dict(target, action='favorite', favorite=True))[0], 200)
        self.assertEqual(self.call('/api/message/action', dict(target, action='regenerate'))[0], 200)
        self.assertEqual(self.call('/api/stop', {})[0], 200)
        self.assertTrue(self.hub.input_coordinator.is_empty())
        self.assertEqual(len(requests), 1)
        self.hub.busy = False
        chat.user_stop.clear()
        self.assertEqual(self.call('/api/message/action', dict(target, action='regenerate'))[0], 200)
        self._run_one_chat_input(chat)
        self.assertTrue(path.is_file(), 'a regeneration that sends no replacement must keep the old file')
        self.store.append(chat.path, {**receipt, 'message_id':'printed-during-retry',
                                      'request_id':'retry-receipt', 'content':'Fictional retry receipt.'})
        chat.history, chat.rounds = chat.recent()
        self.assertTrue(any(r.get('message_id')==reply['message_id'] for r in self.store.read(chat.path)))
        self.assertEqual(self.call('/api/message/action', {'action':'regenerate','message_id':reply['message_id']})[0], 200)
        self._run_one_chat_input(chat)
        self.assertIn('Fictional original', requests[2])
        self.assertNotIn('Old reply unique phrase.', requests[1])
        self.assertNotIn('proof.html', requests[1])
        self.assertIn('Fictional page really printed.', requests[1])
        self.assertTrue(any(row.get('message_id')=='printed' for row in self.store.read(chat.path)))
        self.assertFalse(path.exists())
        latest = self.call('/api/events?after=0')[1]['events']
        self.assertTrue(any(e['kind']=='message_removed' and e['message_id']==reply['message_id'] for e in latest))
        self.assertEqual(self.call('/api/message/action', {'action':'delete','message_id':original['message_id']})[0], 200)
        replayed = self.call('/api/events?after=0')[1]['events']
        self.assertNotIn('Fictional original', str(replayed))
        self.assertNotIn('Old reply unique phrase.', str(replayed))

    def test_edit_and_delete_retire_payloads_but_keep_the_original_receipt(self):
        import sqlite3

        from veil.brain.learned_context import LearnedContext
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        chat.profile = LearnedContext(self.store.root, self.cfg.id, {'file': 'fictional.json', 'learned': True}, cfg=self.cfg)
        self._attach_chat(chat)
        send = {'text': 'original private text', 'request_id': 'submitted'}
        self.assertEqual(self.call('/api/send', send)[0], 200)
        self._run_one_chat_input(chat)
        self.assertEqual(self.call('/api/message/action', {'action': 'favorite', 'message_id': 'submitted', 'favorite': True})[0], 200)
        with patch.object(chat.profile, 'reverify_relationship_evidence', side_effect=sqlite3.OperationalError):
            for action in ('edit', 'delete'):
                payload = {'action': action, 'message_id': 'submitted'}
                if action == 'edit':
                    payload['content'] = 'edited private text'
                status, _ = self.call('/api/message/action', payload)
                self.assertEqual(status, 200)
                events = self.call('/api/events?after=0')[1]['events']
                self.assertNotIn('original private text', str(events))
                self.assertIn('关系证据复核失败', str(events))
        self.assertNotIn('edited private text', str(events))
        self.assertNotIn('private text', str(self.store.read('test/incoming-submissions.jsonl')))
        self._restart_hub()
        self.assertTrue(self.call('/api/send', send)[1]['duplicate'])
        self.assertEqual(self.call('/api/send', {**send, 'text': 'different'})[0], 409)

    def test_seven_withdrawals_report_success_only_when_they_land(self):

        cfg = replace(self.cfg, provider={**self.cfg.provider, 'max_input_tokens': 12000}, tools={'enabled': True,'max_steps': 8})
        seen = []

        def model(messages, **kwargs):
            seen.append(str(messages))
            if len(seen) == 1:
                return _text_message('\n'.join(f'Fictional bubble {i}.' for i in range(7))), 100, 20, 0
            if len(seen) == 2:
                candidates = next(m['content'] for m in messages if str(m.get('content', '')).startswith('Internal recall candidates'))
                ids = [line.split(': ',1)[0].removeprefix('- message_id=') for line in candidates.splitlines()
                       if line.startswith('- message_id=')]
                self.assertEqual(len(ids), 7)
                return _tool_message(*( (f'recall-{i}','unsend',{'message_id':mid}) for i,mid in enumerate(ids))), 100, 20, 0
            results = [m['content'] for m in messages if m['role']=='tool']
            if len(seen) == 3:
                self.assertEqual(len(results),7)
                self.assertTrue(all('Message withdrawn.' in str(r) for r in results))
            return _text_message('Done.'), 100, 20, 0

        chat = Chat(cfg, self.store, Budget(self.store), model, output=self.hub.output)
        self._attach_chat(chat)
        for text in ('Send a few messages', 'Take those back', 'What just happened?'):
            self.assertEqual(self.call('/api/send', {'text':text})[0],200)
            self._run_one_chat_input(chat)
        events = self.call('/api/events?after=0')[1]['events']
        self.assertEqual(sum(e['kind']=='message_recalled' for e in events),7)
        self.assertNotIn('Fictional bubble', seen[-1])
        self.assertEqual(sum(bool(r.get('recalled')) for r in self.store.read(chat.path)),7)
        from veil.server.chat_timeline import restore_chat_timeline
        replay = Hub('Test', ActivityState(self.store.root / 'test/replay-state.json'))
        restore_chat_timeline(replay, chat)
        self.assertEqual(sum(e.get('recalled') is True for e in replay.events), 7)

    def test_tool_can_withdraw_its_own_new_messages_before_the_turn_ends(self):

        cfg = replace(self.cfg, tools={'enabled': True,'max_steps': 8})
        cfg.models.save({"builtin_overrides": {"fake": {"max_input_tokens": 12000}}})

        def model(messages, **kwargs):
            results = [str(m['content']) for m in messages if m['role']=='tool']
            if not results:
                return _tool_message(('first','bubble_up',{'text':'Fictional first bubble.\nFictional second bubble.','done':False})),100,20,0
            if len(results)==1:
                ids = results[0].split('message_ids=',1)[1].split()[0].split(',')
                self.assertEqual(len(ids), 2)
                return _tool_message(*[(f'withdraw-{i}','unsend',{'message_id':mid})
                                       for i,mid in enumerate(ids)]),100,20,0
            self.assertTrue(all('Message withdrawn.' in result for result in results[-2:]))
            return _text_message('Done.'),100,20,0

        chat = Chat(cfg, self.store, Budget(self.store), model, output=self.hub.output)
        self._attach_chat(chat)
        self.assertEqual(self.call('/api/send', {'text':'Test the bubble.'})[0],200)
        self._run_one_chat_input(chat)
        withdrawn = [r for r in self.store.read(chat.path) if r.get('recalled')]
        self.assertEqual([row['content'] for row in withdrawn], ['[Message recalled]'] * 2)
        self.assertEqual({e['message_id'] for e in self.hub.events if e['kind']=='message_recalled'},
                         {row['message_id'] for row in withdrawn})

    def test_delete_lock_is_distinct_from_reply_busy(self):
        self.store.append('test/chat.jsonl', {
            'role': 'assistant', 'content': 'Fictional reply to delete',
            'time': datetime.now(timezone.utc).isoformat(), 'message_id': 'delete-target',
        })
        self._attach_chat(Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output))
        self.hub.busy = False
        entered, release = threading.Event(), threading.Event()
        delete = message_actions.delete_messages
        result = []

        def slow_delete(chat, ids):
            entered.set()
            if not release.wait(5):
                raise TimeoutError
            return delete(chat, ids)

        with patch.object(message_actions, 'delete_messages', side_effect=slow_delete):
            worker = threading.Thread(target=lambda: result.append(self.call(
                '/api/message/action', {'action': 'delete', 'message_id': 'delete-target'})[0]))
            worker.start()
            try:
                self.assertTrue(entered.wait(3))
                _, state = self.call('/api/events?after=0&compact=1')
                self.assertFalse(state['busy'])
                self.assertTrue(state['message_action_busy'])
                self.assertTrue(self.hub.input_coordinator.is_empty())
                self.assertEqual(self.call('/api/message/action', {
                    'action': 'delete', 'message_id': 'delete-target',
                })[0], 409)
                self.assertEqual(self.call('/api/request-reply', {})[0], 202)
            finally:
                release.set()
                worker.join(5)
        self.assertEqual(result, [200])
        _, state = self.call('/api/events?after=0&compact=1')
        self.assertFalse(state['message_action_busy'])
        self.assertTrue(state['busy'])
        self.assertTrue(self.hub.input_coordinator.has_action('request_reply'))
        self.assertTrue(any(e['kind'] == 'message_removed' and e.get('message_id') == 'delete-target'
                            for e in state['events']))
        self.model.assert_not_called()

    def test_delete_and_recall_chat_actions_clean_attachment_snapshots(self):
        raw = b'Fictional attachment data.'
        files = {}
        for role, action in [('assistant', 'delete'), ('user', 'recall')]:
            files[action] = self.hub.media.save_attachment({
                'name': action + '.txt', 'suffix': '.txt', 'mime': 'text/plain',
                'view': 'text', 'size': len(raw), 'data': raw,
            })
            self.store.append('test/chat.jsonl', {
                'role': role, 'content': f'{action} this fixture', 'time': datetime.now(timezone.utc).isoformat(),
                'request_id': action, 'message_id': action, 'attachments': [files[action]],
            })
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self._attach_chat(chat)
        self.hub.busy = False
        for action, attachment in files.items():
            with self.subTest(action=action):
                self.assertEqual(self.call('/api/message/action', {'action': action, 'message_id': action})[0], 200)
                self.assertIsNone(self.hub.media.read_attachment(attachment['id']))
                self.assertFalse((self.hub.media.root / attachment['filename']).exists())
        recalled = next(r for r in self.store.read(chat.path) if r.get('message_id') == 'recall')
        self.assertEqual(recalled['attachments'], [])

    def test_album_cleanup_keeps_only_still_referenced_media(self):
        stamp = datetime.now(timezone.utc).isoformat()
        albums = {}
        for action in ('delete', 'recall'):
            uploads = [self.hub.media.save_media('image/png', b'\x89PNG\r\n\x1a\nfictional', f'{action}-{i}.png')
                       for i in range(3)]
            album = self.hub.media.commit_uploads([m['id'] for m in uploads], action, b'1' * 32)
            albums[action] = album
            self.store.append('test/chat.jsonl', {
                'role': 'user', 'content': action, 'time': stamp,
                'request_id': action, 'message_id': action, 'media': album,
            })
            self.store.append('test/chat.jsonl', {
                'role': 'user', 'content': 'keep shared image', 'time': stamp,
                'request_id': action + '-keep', 'message_id': action + '-keep', 'media': album['album'][1],
            })
        self._attach_chat(Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output))
        self.hub.busy = False
        for action, album in albums.items():
            self.assertEqual(self.call('/api/message/action', {'action': action, 'message_id': action})[0], 200)
            for item, retained in [(album, False), (album['album'][0], False), (album['album'][1], True)]:
                self.assertEqual(self.hub.media.info(item['id']) is not None, retained)
                self.assertEqual((self.hub.media.root / item['filename']).exists(), retained)

    def test_edit_and_favorite_actions_update_row_and_publish_event(self):
        stamp = datetime.now(timezone.utc).isoformat()
        self.store.append('test/chat.jsonl', {
            'role': 'assistant', 'content': 'Original reply.', 'time': stamp,
            'request_id': 'edit-request', 'message_id': 'edit-message'})
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.busy = False
        self._attach_chat(chat)
        self.hub.busy = False
        status, result = self.call('/api/message/action', {'action': 'edit', 'message_id': 'edit-message', 'content': 'Edited reply.'})
        self.assertEqual((status, result['message']), (200, '消息已更新。'))
        event = [e for e in self.hub.events if e['kind'] == 'message_updated'][-1]
        self.assertEqual((event['message_id'], event['text'], event.get('edited')), ('edit-message', 'Edited reply.', True))
        status, result = self.call('/api/message/action', {'action': 'favorite', 'message_id': 'edit-message', 'favorite': True})
        self.assertEqual((status, result['message']), (200, '已收藏消息。'))
        favorite_event = [e for e in self.hub.events if e['kind'] == 'message_updated'][-1]
        self.assertNotIn('edited', favorite_event)
        row = next(r for r in self.store.read('test/chat.jsonl') if r.get('message_id') == 'edit-message')
        self.assertEqual(row['content'], 'Edited reply.')
        self.assertNotIn('favorite', row)
        self.assertTrue(interaction.project_message_states(chat)['edit-message']['favorite'])
        self.assertEqual(self.call('/api/message/action', {'action': 'edit', 'message_id': 'edit-message', 'content': 'Edited again.'})[0], 200)
        event = [e for e in self.hub.events if e['kind'] == 'message_updated'][-1]
        self.assertNotIn('favorite', event)
        self.assertTrue(interaction.project_message_states(chat)['edit-message']['favorite'])

    def test_voice_transport_errors_keep_their_real_category(self):
        cases = (
            (urllib.error.URLError(socket.gaierror(11001, 'getaddrinfo failed')), 'dns', 'gaierror'),
            (urllib.error.URLError(ssl.SSLCertVerificationError(1, 'certificate verify failed')),
             'tls_certificate', 'SSLCertVerificationError'),
            (urllib.error.URLError(ssl.SSLError('TLS handshake failed')), 'tls', 'SSLError'),
            (urllib.error.URLError(OSError('proxy tunnel failed')), 'proxy', 'OSError'),
            (urllib.error.URLError(TimeoutError('timed out')), 'timeout', 'TimeoutError'),
            (urllib.error.URLError(ConnectionRefusedError(10061, 'refused')),
             'connection_refused', 'ConnectionRefusedError'),
            (urllib.error.URLError(OSError('socket reset')), 'socket', 'OSError'),
        )
        for exc, expected_category, expected_type in cases:
            with self.subTest(expected_category=expected_category):
                category, reason = voice_transport_category(exc)
                self.assertEqual(category, expected_category)
                self.assertEqual(type(reason).__name__, expected_type)
        with patch('veil.chat.voice_output.getproxies', return_value={'https': 'http://fictional-proxy.invalid:8080'}):
            category, reason = voice_transport_category(urllib.error.URLError(socket.gaierror(11001, 'lookup failed')))
        self.assertEqual(category, 'proxy')
        self.assertEqual(type(reason).__name__, 'gaierror')

    def test_dictation_hides_sensevoice_language_and_emotion_markers(self):
        self.assertEqual(clean_voice_transcript('<|zh|>你好😊<|NEUTRAL|>'), '你好')
        self.assertEqual(clean_voice_transcript('<|en|>hello there😮'), 'hello there')
        self.assertEqual(clean_voice_transcript('<|zh|>普通语音😞'), '普通语音')
        self.assertEqual(clean_voice_transcript('😀 你好😞'), '你好')
        self.assertEqual(clean_voice_transcript('Wait 😊 until the end 🐱'),
                         'Wait 😊 until the end 🐱')

    def test_sensevoice_voice_response_does_not_append_emotion_emoji(self):
        with _mock_transcription(return_value=BytesIO('{"text":"Recognized words😞"}'.encode())):
            transcript, error = transcribe_voice(self.hub.config_root, b'fictional audio', 'audio/wav', 'dictation')
        self.assertEqual((transcript, error), ('Recognized words', None))

    def test_new_conversation_emits_reset_event(self):
        for notice in ('新对话已开始；这是普通通知里的引文。', '请求失败只是普通通知里的引文。'):
            self.hub.output(notice)
            self.assertEqual(self.hub.events[-1]['kind'], 'notice')
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.hub.chat.persist_incoming('new session', 'retry')
        self.hub.chat.fail_incoming(['retry'])
        body = {'text': '/new', 'request_id': 'new-id'}
        self.assertEqual(self.call('/api/send', body)[0], 200)
        self.assertEqual(self.call('/api/send', {'text': 'new session', 'request_id': 'retry'})[0], 200)
        self.hub = self._restart_hub()
        self._run_one_chat_input(self.hub.chat)
        event = self.hub.events[-1]
        self.assertEqual((event['kind'], event['queued_ids']), ('reset', ['retry']))
        self.assertIn('旧聊天保留', event['text'])
        fresh = self._restart_hub()
        self.assertEqual(self.call('/api/send', body), (200, {'ok': True, 'duplicate': True}))
        self.assertEqual(fresh.input_coordinator.take(), 'new session')
        self.assertTrue(fresh.input_coordinator.is_empty())

    def test_memory_read_endpoint_is_authenticated_and_read_only(self):
        self.assertEqual(self.call('/api/memory/read')[0], 404)
        tools = self.hub.memory_tools = Mock(max_result_bytes=8192)
        tools.lookup.read.return_value = ('{"text":"Fictional exact memory text"}', '成功', '')
        status, memory = self.call('/api/memory/read?id=fixture-id&offset=0&version=' + ('a' * 64))
        self.assertEqual(status, 200)
        self.assertEqual(memory['text'], 'Fictional exact memory text')
        tools.lookup.read.assert_called_once_with(
            {'memory_id': 'fixture-id', 'offset': 0, 'version': 'a' * 64}, 8192, panel=True)
        tools.invoke.assert_not_called()

    def test_event_timeline_endpoints_are_routed_and_authenticated(self):
        class FixtureEvents:
            def visible_events(self):
                return [{'event_id': 'V01', 'title': 'Fictional event', 'story': 'Detail only.'}]

            def detail(self, event_id):
                if event_id != 'V01':
                    return None
                return {'event_id': 'V01', 'title': 'Fictional event', 'story': 'Fictional story.'}

        class FixtureMemoryTools:
            events = FixtureEvents()

        self.hub.memory_tools = FixtureMemoryTools()
        status, listing = self.call('/api/memory/events')
        self.assertEqual(status, 200)
        self.assertEqual((listing['count'], listing['items'][0]['event_id']), (1, 'V01'))
        self.assertNotIn('story', listing['items'][0])
        status, detail = self.call('/api/memory/event?id=V01')
        self.assertEqual(status, 200)
        self.assertEqual(detail['story'], 'Fictional story.')
        self.assertEqual(self.call('/api/memory/event?id=V99')[0], 404)
        self.assertEqual(self.call('/api/memory/event'), (404, {'error': '没有这段经历。'}))
        self.hub.memory_tools.events = None
        self.assertEqual(self.call('/api/memory/events'), (200, {'items': [], 'count': 0}))
        self.assertEqual(self.call('/api/memory/event?id=V01'), (404, {'error': '没有这段经历。'}))

    def test_memory_tool_http_errors_and_query_defaults(self):
        tools = Mock()
        self.hub.memory_tools = tools
        path = '/api/memory/read'
        for state, status in (('被拒绝', 404), ('失败', 503)):
            tools.lookup.read.return_value = ('fixture error', state, '')
            self.assertEqual(self.call(path), (status, {'error': 'fixture error'}))
        for rendered in ('not json', None):
            tools.lookup.read.return_value = (rendered, '成功', '')
            self.assertEqual(self.call(path),
                             (503, {'error': 'Brain memory could not be read right now.'}))
        tools.lookup.read.reset_mock()
        self.assertEqual(self.call('/api/memory/read?offset=bad'),
                         (400, {'error': 'Invalid memory offset.'}))
        tools.lookup.read.assert_not_called()
        tools.lookup.read.return_value = ('{}', '成功', '')
        self.assertEqual(self.call(path), (200, {}))
        tools.lookup.read.assert_called_with({'memory_id': '', 'offset': 0}, tools.max_result_bytes, panel=True)

    def test_memory_page_list_edit_and_delete_endpoints(self):
        calls = []

        class FixtureMemoryTools:
            def panel_edit(self, memory_id, changes, expected_sha256=''):
                calls.append(('edit', memory_id, changes))
                return True, 'saved'

            def panel_delete(self, memory_id, *, expected_sha256):
                calls.append(('delete', memory_id, expected_sha256))
                return False, 'not confirmed'

        self.hub.memory_tools = FixtureMemoryTools()
        self.assertEqual(self.call('/api/memory/edit', {'id': 'fixture-id', 'changes': {'title': 'New'}}, token='wrong')[0], 403)
        # an edit without a concurrency token is refused, never written blindly.
        self.assertEqual(self.call('/api/memory/edit', {'id': 'fixture-id', 'changes': {'title': 'New'}})[0], 400)
        with patch('veil.brain.brain_p4_api.memory_sha256', return_value='a' * 64):
            self.assertEqual(self.call('/api/memory/edit', {'id': 'fixture-id', 'changes': {'title': 'New'},
                                                           'expected_sha256': 'a' * 64}),
                             (200, {'ok': True, 'message': 'saved'}))
        self.assertEqual(self.call('/api/memory/delete', {'id': 'fixture-id'})[0], 400)
        self.assertEqual(self.call('/api/memory/delete', {'id': 'fixture-id', 'expected_sha256': 'v2:old'})[0], 409)
        self.assertEqual(self.call('/api/memory/delete', {'nope': 1})[0], 400)
        self.assertEqual(calls, [('edit', 'fixture-id', {'title': 'New'}), ('delete', 'fixture-id', 'v2:old')])

    def test_image_upload_is_token_bound_persisted_and_shown_as_one_chat_event(self):
        png = b'\x89PNG\r\n\x1a\nfictional'
        body = {'mime': 'image/png', 'name': 'fictional.png',
                'data': base64.b64encode(png).decode()}
        self.assertEqual(self.call('/api/media', body, token='wrong')[0], 403)

        def scenario(result):
            self.assertTrue(self.wait(lambda: self.hub.ready and not self.hub.busy))
            status, uploaded = self.call('/api/media', body)
            self.assertEqual(status, 201)
            media = uploaded['media']
            result['media'] = media
            self.assertTrue((self.store.root / 'test' / 'media' / '.uploads' /
                             media['filename']).exists())
            status, _ = self.call('/api/send', {'text': '[图片]', 'media': {'id': media['id']}})
            self.assertEqual(status, 200)
            self.assertTrue(self.wait(lambda: any(event['kind'] == 'assistant'
                                                 for event in self.hub.snapshot(0)['events'])))

        result = self.run_loop(scenario)
        media = result['media']
        self.assertEqual((self.store.root / 'test' / 'media' / media['filename']).read_bytes(), png)
        event = self.hub.snapshot(0)['events'][-1]
        events = self.hub.snapshot(0)['events']
        user_event = next(row for row in events if row['kind'] == 'user')
        self.assertLess(events.index(user_event), next(i for i, row in enumerate(events)
                                                      if row['kind'] == 'assistant'))
        self.assertEqual(user_event['media']['id'], media['id'])
        url = f'/media/{media["filename"]}?t={TOKEN}'
        for bad_url in (f'/media/{media["filename"]}', f'/media/{media["filename"]}?t=wrong'):
            with self.assertRaises(urllib.error.HTTPError) as denied:
                urllib.request.urlopen(f'http://127.0.0.1:{self.port}{bad_url}', timeout=5)
            self.assertEqual(denied.exception.code, 403)
        request = urllib.request.Request(f'http://127.0.0.1:{self.port}{url}')
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.read(), png)
        saved = next(row for row in reversed(self.store.read('test/chat.jsonl')) if row['role'] == 'user')
        self.assertEqual(saved['media']['id'], media['id'])
        self.assertEqual(saved['content'], '[图片]')
        self.assertNotIn('base64', json.dumps(saved))
        sent_user = next(item for call in self.model.call_args_list for item in call.args[0]
                         if item['role'] == 'user' and isinstance(item['content'], list)
                         and any(part.get('type') == 'image_url' for part in item['content']))
        self.assertIsInstance(sent_user['content'], list)
        self.assertIn(timeline_texts(sent_user['content'])[0], (
            '[from desktop] [图片]',
            '[from desktop] [Lan sent a photo] [chat:test-request-1]',
        ))
        self.assertEqual(sent_user['content'][-1], {
            'type': 'image_url', 'image_url': {
                'url': 'data:image/png;base64,' + base64.b64encode(png).decode()}})
        reopened_chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.assertEqual(next(row for row in reversed(reopened_chat.history_events)
                             if row['role'] == 'user')['media']['id'], media['id'])
        reopened_user = next(row for row in reversed(reopened_chat.history) if row['role'] == 'user')
        self.assertIsInstance(reopened_user['content'], list)
        self.assertEqual(timeline_texts(reopened_user['content'])[0],
                         '[from desktop] [Lan sent a photo] [chat:test-request-1]')
        self.assertEqual(reopened_user['content'][-1]['image_url'], sent_user['content'][-1]['image_url'])
        reopened = self._restart_hub()
        self.assertEqual(reopened.media.info(media['id'])['request_id'], 'test-request-1')
        self.assertEqual(reopened.submit('[图片]', 'test-request-1', media['id']).status, 'duplicate')

        # Losing an old photo must degrade that turn to a placeholder instead
        # of making the entire conversation impossible to reopen.
        (self.store.root / 'test' / 'media' / media['filename']).unlink()
        degraded = Chat(self.cfg, self.store, Budget(self.store), self.model)
        degraded_user = next(row for row in reversed(degraded.history) if row['role'] == 'user')
        self.assertEqual(without_time(degraded_user['content']), '[from desktop] [Lan sent a photo] [chat:test-request-1]\n[Original photo unavailable.]')

    def test_phone_upload_retry_reuses_full_slot_and_expiry_releases_it(self):
        png = b'\x89PNG\r\n\x1a\nfictional'
        body = {'mime': 'image/png', 'name': 'first.png', 'upload_id': '1' * 32,
                'data': base64.b64encode(png).decode()}
        with (patch('veil.chat.attachment_utils.MAX_PENDING_MEDIA', 1),
              patch('veil.server.web_agent.time.monotonic') as clock):
            clock.return_value = 10
            status, received = self.call('/api/media', body)
            self.assertEqual(status, 201)
            first = received['media']
            self.assertEqual(self.call('/api/media', body), (status, received))
            for change in ({'data': base64.b64encode(png + b'x').decode()},
                           {'name': 'same-id-new-name.png'}, {'upload_id': '2' * 32}):
                with self.subTest(change=change):
                    self.assertEqual(self.call('/api/media', {**body, **change})[0], 400)
            self.assertEqual(list(self.hub.media.pending_media), [first['id']])
            clock.return_value += 60 * 60 + 1
            status, replacement = self.call('/api/media', {**body, 'upload_id': '2' * 32})
        self.assertEqual(status, 201)
        self.assertNotEqual(first['id'], replacement['media']['id'])
        self.assertIsNone(self.hub.media.pending_media.get(first['id']))
        self.assertFalse((self.hub.media.root / '.uploads' / first['filename']).exists())
        status, error = self.call('/api/send', {'text': '[图片]', 'media': {'id': first['id']}})
        self.assertEqual((status, error['code']), (400, 'media_missing'))

    def test_image_request_rejects_bad_metadata_and_commands(self):
        self.hub.busy = False
        png = base64.b64encode(b'\x89PNG\r\n\x1a\nfictional').decode()
        status, _ = self.call('/api/media', {'mime': 'image/png', 'name': 42, 'data': png})
        self.assertEqual(status, 400)
        for media in ({'id': 'not-a-media-id'}, {'id': ''}, {}):
            with self.subTest(media=media):
                self.assertEqual(self.call('/api/send', {'text': 'hello', 'media': media})[0], 400)
                self.assertFalse(self.hub.busy)
        status, result = self.call('/api/media', {'mime': 'image/png', 'name': 'fictional.png', 'data': png})
        self.assertEqual(status, 201)
        self.hub.busy = False
        status, _ = self.call('/api/send', {'text': '/quit', 'media': {'id': result['media']['id']}})
        self.assertEqual(status, 400)
        self.assertFalse(self.hub.busy)

    def test_busy_send_commits_and_queues_a_pending_upload(self):
        png = base64.b64encode(b'\x89PNG\r\n\x1a\nfictional').decode()
        status, result = self.call('/api/media', {
            'mime': 'image/png', 'name': 'fictional.png', 'data': png})
        self.assertEqual(status, 201)
        media = result['media']
        self.hub.busy = True
        status, _ = self.call('/api/send', {'text': 'hello', 'media': {'id': media['id']}})
        self.assertEqual(status, 200)
        self.assertIsNotNone(self.hub.media.info(media['id']))
        self.assertIsNone(self.hub.media.pending_media.get(media['id']))

    def test_media_restart_discards_torn_recording_without_adopting_other_files(self):
        media_root = self.store.root / 'test' / 'torn-media'
        media_root.mkdir(parents=True)
        first = {'id': 'a' * 32, 'filename': ('a' * 32) + '.png', 'mime': 'image/png',
                 'name': 'first.png', 'request_id': 'first'}
        (media_root / 'index.jsonl').write_bytes(
            (json.dumps(first) + '\n' + '{"id":"torn').encode())
        orphan = media_root / (('b' * 32) + '.jpg')
        orphan.write_bytes(b'orphan')
        pending_id = 'c' * 32
        pending = media_root / f'{pending_id}.webm'
        pending.write_bytes(b'\x1a\x45\xdf\xa3fictional audio')
        marker = media_root / f'.{pending_id}.voice-pending'
        marker.write_text(json.dumps({'id': pending_id, 'mime': 'audio/webm', 'name': 'voice'}))
        unmarked_id = 'd' * 32
        unmarked = media_root / f'{unmarked_id}.webm'
        unmarked.write_bytes(b'\x1a\x45\xdf\xa3unrelated audio')

        reopened = Hub('Test', ActivityState(media_root.parent / 'torn-state.json'), media_root=media_root)
        self.assertEqual(reopened.media.info(first['id'])['request_id'], 'first')
        rows = [json.loads(row) for row in (media_root / 'index.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual([row['id'] for row in rows], [first['id']])
        self.assertFalse(orphan.exists())
        self.assertFalse(pending.exists())
        self.assertIsNone(reopened.media.info(pending_id))
        self.assertFalse(marker.exists())
        self.assertIsNone(reopened.media.info(unmarked_id))
        self.assertTrue(unmarked.exists())

    def test_voice_bytes_are_fsynced_before_index_commit(self):
        with patch('os.fsync') as sync, patch.object(
                self.hub.media, 'rewrite_index', side_effect=lambda index=None: self.assertTrue(sync.called)):
            media = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional audio')
        self.assertIsNotNone(media)

    def test_committed_voice_stays_recoverable_until_chat_event_is_durable(self):
        media = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional audio')
        request_id = 'request-voice-fixture'
        committed = self.hub.media.commit_media(media['id'], request_id, hashlib.sha256(b'hello').digest())
        self.assertTrue(committed['delivery_pending'])
        reopened = Hub('Test', ActivityState(self.store.root / 'test' / 'voice-pending-state.json'),
                       media_root=self.store.root / 'test' / 'media')
        recovered = reopened.media.info(media['id'])
        self.assertTrue(recovered['delivery_pending'])
        reopened.finish_media_submission(True, 'hello', recovered, request_id)
        self.assertNotIn('delivery_pending', reopened.media.info(media['id']))

    def test_restart_does_not_replay_a_voice_send_outside_the_recent_history_window(self):
        media = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional audio')
        media_id = media['id']
        self.hub.media.index[media_id]['request_id'] = 'voice-send-' + media_id
        self.hub.media.rewrite_index()
        voice_event_media = {key: media[key] for key in ('id', 'filename', 'mime', 'name', 'kind', 'transcript')}
        self.store.append('test/chat.jsonl', {
            'role': 'user', 'content': '[voice message] fictional transcript', 'time': '2026-10-23T10:00:00+08:00',
            'request_id': 'voice-send-' + media_id, 'media': voice_event_media})
        self.store.append('test/chat.jsonl', {
            'role': 'assistant', 'content': 'Fictional reply', 'time': '2026-10-23T10:00:02+08:00'})
        for index in range(25):
            stamp = f'2026-10-23T10:{index + 1:02d}:00+08:00'
            self.store.append('test/chat.jsonl', {'role': 'user', 'content': f'fictional turn {index}', 'time': stamp})
            self.store.append('test/chat.jsonl', {'role': 'assistant', 'content': f'fictional answer {index}', 'time': stamp})

        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.assertNotIn(media_id, {row.get('media', {}).get('id') for row in chat.history_events
                                    if isinstance(row.get('media'), dict)})
        with patch('veil.server.web_agent.run_chat', return_value=None):
            serve_chat(chat, self.hub)

        self.assertFalse(any(event.get('media', {}).get('id') == media_id for event in self.hub.events
                             if isinstance(event.get('media'), dict)))

    def test_retry_after_storage_error_with_complete_write_is_admitted_once(self):
        self._attach_chat(Chat(self.cfg, self.store, Budget(self.store), self.model))
        body = {'text': 'fixture message', 'request_id': 'storage-retry'}
        append = self.store.append

        def after_write(name, row):
            append(name, row)
            if name.endswith('incoming-submissions.jsonl') and row.get('state') == 'received':
                raise OSError('storage failure after complete write')

        with patch.object(self.store, 'append', side_effect=after_write):
            self.assertEqual(self.call('/api/send', body)[0], 500)
        fresh = self._restart_hub()
        self.assertEqual(self.call('/api/send', body), (200, {'ok': True, 'duplicate': True}))
        self.assertEqual(fresh.input_coordinator.queued_message_ids(), [body['request_id']])

    def test_restart_deletes_unsent_recordings_instead_of_replaying_them(self):
        silent = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional silence')
        failed = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional network failure')
        self.hub.media.record_voice_result(failed['id'], '', '语音识别服务返回 HTTP 500，请稍后重试。')
        sending = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional mid send')
        self.hub.media.index[sending['id']].update(request_id='voice-send-x', delivery_pending=True)
        self.hub.media.rewrite_index()
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        queued = self.hub.media.save_voice('audio/wav', self._silent_wav())
        interrupted = self.hub.media.save_voice('audio/wav', self._silent_wav())
        self.assertEqual(self.call('/api/send', {'text': '[voice message]', 'media': {'id': interrupted['id']}})[0], 200)
        self.hub.media.record_voice_result(queued['id'], '', 'failed')
        self.assertEqual(self.call('/api/send', {'text': '[voice message]', 'media': {'id': queued['id']}})[0], 200)
        self.cfg = replace(self.cfg, provider={**self.cfg.provider, 'input_modalities': ['text', 'audio']})
        reopened = self._restart_hub()
        self.assertTrue(reopened.input_coordinator.is_empty())
        pushed = {event['media']['id'] for event in reopened.events if isinstance(event.get('media'), dict)}
        for gone in (silent, failed, queued, interrupted):
            self.assertNotIn(gone['id'], pushed)
            self.assertNotIn(gone['id'], reopened.media.index)
            self.assertFalse((reopened.media.root / gone['filename']).exists())
        self.assertNotIn(sending['id'], pushed)
        self.assertNotIn(sending['id'], reopened.media.index)

    def test_voice_media_is_served_and_page_has_audio_with_expandable_text(self):
        media_id = 'c' * 32
        media = {'id': media_id, 'filename': media_id + '.mp3',
                 'path': 'media/' + media_id + '.mp3', 'mime': 'audio/mpeg',
                 'name': 'voice message'}
        audio = b'ID3fictional'
        (self.store.root / 'test' / 'media' / media['filename']).write_bytes(audio)
        registered = self.hub.media.register_voice_media(media)
        self.assertEqual(registered['id'], media['id'])
        self.assertEqual(registered['request_id'], 'assistant-voice-' + media['id'])
        self.hub.media.rewrite_index()
        reopened = Hub('Test', ActivityState(self.store.root / 'test' / 'resident-state.json'),
                       media_root=self.store.root / 'test' / 'media')
        self.assertEqual(reopened.media.info(media_id)['request_id'], registered['request_id'])
        request = urllib.request.Request(
            f'http://127.0.0.1:{self.port}/media/{media["filename"]}?t={TOKEN}')
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual((response.headers['Content-Type'], response.read()),
                             ('audio/mpeg', audio))


    def _pending_transcription(self, text):
        started, release = threading.Event(), threading.Event()

        def transcribe(*args, **kwargs):
            started.set()
            if not release.wait(5):
                raise TimeoutError('transcription not released')
            return BytesIO(json.dumps({'text': text}).encode())

        request = self.enterContext(_mock_transcription(side_effect=transcribe))
        self.addCleanup(release.set)
        return started, release, request

    def test_voice_is_sent_before_background_transcription_and_reaches_model_as_voice_text(self):
        raw = b'\x1a\x45\xdf\xa3fictional webm audio'
        started, release, request = self._pending_transcription('hello Peter')

        def scenario(result):
            self.assertTrue(self.wait(lambda: self.hub.ready and not self.hub.busy))
            body = {'mime': 'audio/webm', 'name': 'voice.webm',
                    'data': base64.b64encode(raw).decode(), 'send_first': True}
            status, uploaded = self.call('/api/voice', body)
            self.assertEqual(status, 202)
            self.assertEqual(uploaded['media']['transcript'], '')
            self.assertNotIn('transcript', uploaded)
            self.assertFalse(started.is_set())
            mid = uploaded['media']['id']
            body = {'text': '[voice message]', 'request_id': 'voice-send-' + mid, 'media': {'id': mid}}
            self.assertEqual(self.call('/api/send', body), (200, {'ok': True, 'duplicate': False}))
            self.assertTrue(started.wait(2), 'background transcription did not start')
            self.assertEqual(self.call('/api/send', body), (200, {'ok': True, 'duplicate': True}))
            self.assertTrue(self.wait(lambda: self.hub.snapshot(0)['transcribing_voice']))
            events = self.hub.snapshot(0)['events']
            preview, = [e for e in events if e['kind'] == 'media_pending' and e.get('message_id') == body['request_id']]
            self.assertTrue(preview['media']['delivery_pending'])
            self.assertFalse(any(e['kind'] == 'user' for e in events))
            release.set()
            self._wait_web_event(kind='assistant')
            self._wait_web_idle()
            self.assertTrue(self.call('/api/send', body)[1]['duplicate'])
            result['media'] = self.hub.media.info(mid)

        media = self.run_loop(scenario)['media']
        request.assert_called_once()
        self.assertNotIn('delivery_error', media)
        self.assertEqual(media['request_id'], 'voice-send-' + media['id'])
        self.assertEqual((self.store.root / 'test' / 'media' / media['filename']).read_bytes(), raw)
        saved = next(row for row in reversed(self.store.read('test/chat.jsonl')) if row['role'] == 'user')
        self.assertEqual(saved['content'], '[voice message] hello Peter')
        costs = self.store.read('costs.jsonl')
        self.assertEqual(sum(row['type'] == 'dispatch' for row in costs), 1)
        self.assertEqual(sum(row['type'] == 'settle' and float(row['amount']) > 0 for row in costs), 1)
        self.assertEqual(saved['media']['kind'], 'voice')
        events = self.hub.snapshot(0)['events']
        canonical, = [e for e in events if e['kind'] == 'user' and e.get('media', {}).get('id') == media['id']]
        processing, = [e for e in events if e['kind'] == 'message_processing' and e.get('message_id') == canonical['message_id']]
        self.assertLess(canonical['id'], processing['id'])
        sent = next(item for item in self.model.call_args.args[0] if item['role'] == 'user')
        self.assertEqual(without_time(sent['content']), '[from desktop] [voice message] hello Peter')
        self.assertNotIn('voice_id', str(sent))
        self.assertEqual([e['kind'] for e in interaction.read_interactions(self.hub.chat)
                          if e.get('message_id') == canonical['message_id']], ['voice_transcript_read'])

    @staticmethod
    def _silent_wav():
        import wave
        buffer = BytesIO()
        with wave.open(buffer, 'wb') as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(16000)
            audio.writeframes(b'\x00\x00' * 160)
        return buffer.getvalue()

    def test_native_audio_chat_does_not_wait_for_background_transcript(self):
        raw = self._silent_wav()
        self.cfg = replace(self.cfg, provider={**self.cfg.provider, 'input_modalities': ['text','audio']})
        started, release, request = self._pending_transcription('fixture transcript')

        def scenario(result):
            self.assertTrue(self.wait(lambda: self.hub.ready and not self.hub.busy))
            status, uploaded = self.call('/api/voice', {'mime': 'audio/wav', 'data': base64.b64encode(raw).decode(), 'send_first': True})
            self.assertEqual(status, 202)
            media = uploaded['media']
            self.assertFalse(started.is_set())
            self.assertEqual(self.call('/api/send', {'text': '[voice message]', 'request_id': 'voice-send-' + media['id'],
                                                    'media': {'id': media['id']}})[0], 200)
            self.assertTrue(started.wait(2))
            self.assertTrue(self.wait(lambda: any(e['kind'] == 'assistant' for e in self.hub.snapshot(0)['events'])))
            self.assertFalse(self.hub.snapshot(0)['transcribing_voice'])
            release.set()
            self.assertTrue(self.wait(lambda: any(e['kind'] == 'voice_status' and e['media']['id'] == media['id']
                                                  and e['media'].get('transcript') == 'fixture transcript'
                                                  for e in self.hub.snapshot(0)['events'])))

        self.run_loop(scenario)
        request.assert_called_once()
        saved, = [r for r in self.store.read('test/chat.jsonl') if r['role'] == 'user']
        self.assertEqual(saved['media']['mime'], 'audio/wav')

    def test_native_audio_supplement_records_a_single_listen(self):
        self.cfg.models.save({'builtin_overrides': {'fake': {'input_modalities': ['text', 'audio']}}})
        media = self.hub.media.save_voice('audio/wav', self._silent_wav())

        def model(messages, **kwargs):
            if self.model.call_count == 1:
                self.assertEqual(self.call('/api/send', {'text': '[voice message]', 'request_id': 'spoken',
                                                         'media': {'id': media['id']}})[0], 200)
                return 'obsolete', 10, 5, 0
            self.assertIn('input_audio', str(messages))
            return 'heard both', 10, 5, 0

        def scenario(_):
            self._wait_web_idle()
            self.assertEqual(self.call('/api/send', {'text': 'first'})[0], 200)
            self._wait_web_event(kind='assistant', text='heard both')

        self.model.side_effect = model
        self.run_loop(scenario)
        self.assertEqual([e['message_id'] for e in interaction.read_interactions(self.hub.chat)
                          if e['kind'] == 'voice_listened'], ['spoken'])

    def _voice_wake_source_roundtrip(self, native):
        raw = self._silent_wav()
        modalities = ['text', 'audio'] if native else ['text']
        self.cfg = replace(self.cfg, provider={**self.cfg.provider, 'input_modalities': modalities})

        def scenario(result):
            self.assertTrue(self.wait(lambda: self.hub.ready and not self.hub.busy))
            origin = f'http://127.0.0.1:{self.port}'
            self.assertEqual(self.call('/api/composing', {'composing': True, 'client_id': 'voice-wake'}, origin=origin)[0], 200)
            status, uploaded = self.call('/api/voice', {
                'mime': 'audio/wav', 'data': base64.b64encode(raw).decode(), 'send_first': True},
                origin=origin, voice_wake=True)
            self.assertEqual(status, 202)
            mid = uploaded['media']['id']
            self.assertNotIn(mid, self.hub.media.voice_jobs)
            request.assert_not_called()
            status, _ = self.call('/api/send', {'text': '[voice message]', 'request_id': 'voice-send-' + mid,
                                                'media': {'id': mid}}, voice_wake=True)
            self.assertEqual(status, 200)
            self.assertTrue(self.hub.input_coordinator.is_composing(include_queued=False))
            self.model.assert_not_called()
            self.assertEqual(self.call('/api/composing', {'composing': False, 'client_id': 'voice-wake'}, origin=origin)[0], 200)
            self.assertTrue(self.wait(lambda: any(e['kind'] == 'assistant' for e in self.hub.snapshot(0)['events'])))
            self.assertTrue(self.wait(lambda: self.hub.media.info(mid).get('transcript') == 'fixture command'))

        with _mock_transcription(return_value=BytesIO(b'{"text":"fixture command"}')) as request:
            self.run_loop(scenario)
            request.assert_called_once()
        row, = [r for r in self.store.read('test/chat.jsonl') if r['role'] == 'user']
        self.assertEqual(row['source'], 'voice_wake')
        self.assertEqual(row['media']['kind'], 'voice')
        content = next(m['content'] for m in self.model.call_args.args[0] if m['role'] == 'user')
        self.assertIn('from desktop voice wake', str(content))
        if native:
            parts = [part for part in content if part.get('type') == 'input_audio']
            self.assertEqual([base64.b64decode(part['input_audio']['data']) for part in parts], [raw])
        else:
            self.assertIn('fixture command', str(content))
            self.assertNotIn('input_audio', str(content))

    def test_cancelled_wake_upload_can_be_deleted_without_transcription(self):
        with patch.object(self.hub.media, 'start_voice_transcription') as start:
            status, uploaded = self.call('/api/voice', {
                'mime': 'audio/wav', 'data': base64.b64encode(self._silent_wav()).decode(), 'send_first': True},
                origin=f'http://127.0.0.1:{self.port}', voice_wake=True)
            self.assertEqual(status, 202)
            mid = uploaded['media']['id']
            self.assertEqual(self.call('/api/message/action', {'action': 'delete', 'media_id': mid})[0], 200)
            self.assertIsNone(self.hub.media.info(mid))
            start.assert_not_called()

    def test_voice_wake_source_preserves_native_audio(self):
        self._voice_wake_source_roundtrip(True)

    def test_voice_wake_source_preserves_text_transcript(self):
        self._voice_wake_source_roundtrip(False)

    def test_voice_upload_keeps_the_existing_synchronous_web_response_by_default(self):
        raw = b'\x1a\x45\xdf\xa3fictional webm audio'
        with _mock_transcription(return_value=BytesIO(b'{"text":"web transcript"}')):
            status, result = self.call('/api/voice', {
                'mime': 'audio/webm', 'name': 'voice.webm',
                'data': base64.b64encode(raw).decode()})
        self.assertEqual(status, 200)
        self.assertEqual(result['transcript'], 'web transcript')
        self.assertEqual(result['media']['transcript'], 'web transcript')
        self.assertEqual(self.store.read('costs.jsonl'), [])

    def test_voice_transcript_write_failure_is_not_synchronous_success_and_can_retry(self):
        raw = b'\x1a\x45\xdf\xa3fictional voice'
        rewrite = self.hub.media.rewrite_index

        def fail_transcript_write(*args, **kwargs):
            if any(row.get('transcript') == 'fictional transcript' for row in self.hub.media.index.values()):
                raise OSError('fictional index write failure')
            return rewrite(*args, **kwargs)

        with _mock_transcription(return_value=BytesIO(b'{"text":"fictional transcript"}')), \
                patch.object(self.hub.media, 'rewrite_index', side_effect=fail_transcript_write):
            status, result = self.call('/api/voice', {
                'mime': 'audio/webm', 'name': 'voice.webm', 'data': base64.b64encode(raw).decode(),
            })
        self.assertEqual(status, 200)
        self.assertIsNone(result['transcript'])
        self.assertIn('\u4fdd\u5b58', result['transcription_error'])
        media = result['media']
        self.assertFalse(media['transcript'])
        self.assertFalse(self.hub.media.info(media['id'])['transcript'])
        reopened = Hub('Test', ActivityState(self.store.root / 'test' / 'reopened-voice-state.json'),
                       media_root=self.hub.media.root)
        self.assertFalse(reopened.media.info(media['id'])['transcript'])
        self.assertEqual((reopened.media.root / media['filename']).read_bytes(), raw)

        with _mock_transcription(return_value=BytesIO(b'{"text":"retry succeeded"}')):
            status, retried = self.call('/api/voice/retry', {'media_id': media['id']})
        self.assertEqual(status, 200)
        self.assertEqual(retried['transcript'], 'retry succeeded')
        self.assertEqual(retried['media']['transcription_error'], '')
        reopened = Hub('Test', ActivityState(self.store.root / 'test' / 'reopened-voice-state.json'),
                       media_root=self.hub.media.root)
        self.assertEqual(reopened.media.info(media['id'])['transcript'], 'retry succeeded')

    def test_failed_voice_transcription_is_durable_and_retryable_without_sending(self):
        raw = b'\x1a\x45\xdf\xa3fictional webm audio'
        media = self.hub.media.save_voice('audio/webm', raw, 'voice.webm')
        with _mock_transcription(side_effect=urllib.error.URLError(socket.gaierror(11001, 'getaddrinfo failed'))):
            transcript, error = self.hub.retry_voice_transcription(media['id'])
        self.assertIsNone(transcript)
        self.assertIn('DNS', error)
        self.assertIn('socket.gaierror', error)
        self.assertEqual(self.store.read('test/chat.jsonl'), [])
        reopened = Hub('Test', ActivityState(self.store.root / 'test' / 'reopened-state.json'),
                       media_root=self.store.root / 'test' / 'media')
        retained = reopened.media.info(media['id'])
        self.assertEqual(retained['transcription_error'], error)
        self.assertEqual((reopened.media.root / retained['filename']).read_bytes(), raw)


        with _mock_transcription(return_value=BytesIO(b'{"text":"hello after retry"}')):
            status, result = self.call('/api/voice/retry', {'media_id': media['id']})
        self.assertEqual(status, 200)
        self.assertEqual(result['transcript'], 'hello after retry')
        self.assertEqual(result['media']['transcript'], 'hello after retry')
        self.assertEqual(result['media']['transcription_error'], '')

    def test_failed_voice_send_discards_even_a_late_transcript(self):
        media = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional audio', 'voice.webm')

        def completed_after_wait(*_args, **_kwargs):
            self.hub.media.record_voice_result(media['id'], 'finished just in time', '')
            return None, 'wait timed out'

        def scenario(_):
            self._wait_web_idle()
            self.assertEqual(self.call('/api/send', {'text': '[voice message]', 'media': {'id': media['id']}})[0], 200)
            self._wait_web_idle()

        with patch.object(self.hub, 'retry_voice_transcription', side_effect=completed_after_wait):
            self.run_loop(scenario)
        self.model.assert_not_called()
        self.assertIsNone(self.hub.media.info(media['id']))
        self.assertNotIn('finished just in time', str(self.hub.events))
        self.assertIn('重新录制', str(self.hub.events))

    def test_search_and_details_use_late_voice_transcript_after_restart(self):
        media = self.hub.media.save_voice('audio/wav', self._silent_wav())
        self.store.append('test/chat.jsonl', {'role': 'user', 'message_id': 'spoken', 'content': '[voice message]', 'media': media})
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.hub.chat.voice_info = self.hub.voice_info
        self.assertFalse(self.call('/api/chat/search?q=late')[1]['items'])
        self.hub.media.record_voice_result(media['id'], 'late transcript', '')
        self.assertEqual(self.call('/api/chat/search?q=late')[1]['items'][0]['id'], 'spoken')
        self._restart_hub()
        for query in ('q=late', 'id=spoken'):
            row, = self.call('/api/chat/search?' + query)[1]['items']
            self.assertEqual(row['media']['transcript'], 'late transcript')

    def test_voice_retry_reuses_an_active_background_transcription(self):
        media = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional voice', 'voice.webm')
        started, release, request = self._pending_transcription('one transcription only')
        self.hub.media.start_voice_transcription(self.hub.config_root, media['id'])
        self.assertTrue(started.wait(2), 'background transcription did not start')
        retry_started = threading.Event()

        def retry():
            retry_started.set()
            return self.hub.retry_voice_transcription(media['id'])

        with ThreadPoolExecutor(1) as worker:
            result = worker.submit(retry)
            self.assertTrue(retry_started.wait(2))
            release.set()
            self.assertEqual(result.result(timeout=5), ('one transcription only', None))
        request.assert_called_once()

    def test_background_voice_transcription_has_a_bounded_worker_limit(self):
        medias = [self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional voice', f'voice-{i}.webm')
                  for i in range(5)]
        all_started, release = threading.Event(), threading.Event()
        started_count, started_lock = [0], threading.Lock()
        def transcribe(*_args, **_kwargs):
            with started_lock:
                started_count[0] += 1
                if started_count[0] == 4:
                    all_started.set()
            if not release.wait(5):
                raise TimeoutError('fictional transcription gate timed out')
            return BytesIO(b'{"text":"bounded worker result"}')
        with _mock_transcription(side_effect=transcribe) as request:
            jobs = [self.hub.media.start_voice_transcription(self.hub.config_root, media['id']) for media in medias[:4]]
            self.assertTrue(all_started.wait(5), 'four background workers did not start')
            rejected = self.hub.media.start_voice_transcription(self.hub.config_root, medias[4]['id'])
            self.assertIsNone(rejected, 'excess work must be deferred for explicit retry')
            # The legacy synchronous upload must share the very same worker limit.
            status, result = self.call('/api/voice', {
                'mime': 'audio/webm', 'name': 'legacy.webm',
                'data': base64.b64encode(b'\x1a\x45\xdf\xa3fictional legacy upload').decode(),
            })
            self.assertEqual(status, 200)
            self.assertIsNone(result['transcript'])
            self.assertTrue(result['transcription_error'])
            release.set()
            self.assertTrue(all(job.wait(5) for job in jobs), 'background worker did not finish')
            self.assertEqual(request.call_count, 4)
        self.assertIn('任务较多', self.hub.media.info(medias[4]['id'])['transcription_error'])

    def test_voice_rejected_for_a_deleted_quote_drops_the_upload(self):
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        media = self.hub.media.save_voice('audio/wav', self._silent_wav())
        # A slow metadata response must not hold the draft open while send fails.
        from veil.server.http_chat import ChatRoutes
        request = SimpleNamespace(hub=self.hub, headers={'Range': 'bytes=0-3'}, _denial=lambda token: None)
        preload = ChatRoutes._get_media(request, SimpleNamespace(path='/media/' + media['filename']), {})
        status, body = self.call('/api/send', {'request_id': 'voice-send-' + media['id'], 'media': {'id': media['id']},
                                               'text': '[voice message]', 'reply_to': 'gone'})
        self.assertEqual((status, body['error']), (409, 'quote'))
        self.assertIsNone(self.hub.media.info(media['id']))
        self.assertFalse((self.hub.media.root / media['filename']).exists())
        self.assertEqual((preload.status_code, preload.body), (206, b'RIFF'))
        self.assertTrue(self.hub.input_coordinator.is_empty())

    def test_failed_chat_save_discards_voice_and_keeps_only_its_receipt(self):
        raw = b'\x1a\x45\xdf\xa3fictional webm audio'
        media = self.hub.media.save_voice('audio/webm', raw, 'voice.webm')
        self.hub.media.record_voice_result(media['id'], 'hello Peter', '')
        self._attach_chat(Chat(self.cfg, self.store, Budget(self.store), self.model))
        body = {'text': '[voice message]', 'request_id': 'fictional-request', 'media': {'id': media['id']}}
        self.assertEqual(self.call('/api/send', body)[0], 200)
        self.hub._chat_batch(self.hub.input_coordinator.take()).complete(False)
        self.assertIsNone(self.hub.media.info(media['id']))
        self.assertFalse((self.hub.media.root / media['filename']).exists())
        self.assertEqual(self.call('/api/send', {**body, 'request_id': 'voice-resend'})[0], 400)
        self.assertFalse(any(event['kind'] == 'user' for event in self.hub.snapshot(0)['events']))
        self.assertNotIn('hello Peter', str(self.hub.snapshot(0)['events']))
        self.assertNotIn('hello Peter', str(self.store.read('test/incoming-submissions.jsonl')))
        fresh = self._restart_hub()
        self.assertTrue(self.call('/api/send', body)[1]['duplicate'])
        self.assertTrue(fresh.input_coordinator.is_empty())

    @contextmanager
    def _during_admission(self, body, *, hold_media=False):
        entered, release = threading.Event(), threading.Event()
        target, method = (self.hub.media, 'commit_media') if hold_media else (self.hub.chat, 'persist_incoming')
        persist = getattr(target, method)

        def held(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError('test never released admission')
            return persist(*args, **kwargs)

        with patch.object(target, method, side_effect=held), ThreadPoolExecutor(1) as worker:
            first = worker.submit(self.call, '/api/send', body)
            try:
                self.assertTrue(entered.wait(3))
                yield
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5), (200, {'ok': True, 'duplicate': False}))

    def test_parallel_voice_submission_cannot_steal_the_first_requests_recording(self):
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        media = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional audio', 'voice.webm')
        self.hub.media.record_voice_result(media['id'], 'fixture speech', '')
        body = {'text': '[voice message] fixture speech', 'request_id': 'voice-first', 'media': {'id': media['id']}}
        with self._during_admission(body):
            self.assertEqual(self.call('/api/send', {**body, 'request_id': 'voice-second'})[0], 409)
            self.assertEqual(self.hub.media.info(media['id'])['request_id'], 'voice-first')
        self.assertEqual(self.hub.input_coordinator.take().message_id, 'voice-first')
        self.hub.media.finish_voice(media)
        self.assertTrue(self.call('/api/send', body)[1]['duplicate'])
        self.assertEqual(self.call('/api/send', {**body, 'request_id': 'voice-second'})[0], 400)
        self.assertTrue(self.hub.input_coordinator.is_empty())

    def test_stop_after_persisting_voice_discards_recording(self):
        chat = self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        media = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional audio', 'voice.webm')
        persist = chat.persist_incoming

        def persist_and_stop(*args, **kwargs):
            persist(*args, **kwargs)
            self.hub.request_stop()

        with patch.object(chat, 'persist_incoming', side_effect=persist_and_stop):
            status, response = self.call('/api/send', {'text': 'fixture', 'request_id': 'voice-stopped',
                                                       'media': {'id': media['id']}})
        self.assertEqual((status, response['error']), (409, 'stopped'))
        self.assertIsNone(self.hub.media.info(media['id']))
        receipt, = self.store.read('test/incoming-submissions.jsonl')
        self.assertEqual(receipt['state'], 'failed')
        self.assertNotIn('content', receipt)
        self.assertTrue(self.hub.input_coordinator.is_empty())

    def test_budget_blocked_text_stays_private_and_deletable_after_restart(self):
        from decimal import Decimal

        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self._attach_chat(chat)
        chat.budget.bind_model_settings(None)
        chat.budget.daily = Decimal('0.000001')
        bodies = [{'text': '[悄悄话]{"secret":"hidden text","hint":"hint"}', 'request_id': 'whisper'},
                  {'text': 'hidden text', 'request_id': 'plain'}]
        for body in bodies:
            self.assertEqual(self.call('/api/send', body)[0], 200)
        self._run_one_chat_input(chat)
        self.model.assert_not_called()
        chat.budget.daily = Decimal('10')
        self.assertEqual(self.call('/api/send', {'text': 'latest', 'request_id': 'latest'})[0], 200)
        self._run_one_chat_input(chat)
        fresh = self._restart_hub()
        self.assertTrue(fresh.input_coordinator.is_empty())
        self.assertNotIn('hidden text', str(fresh.chat.history_events))
        self.assertEqual([e['message_id'] for e in fresh.events if e['kind'] == 'user'], ['whisper', 'plain', 'latest'])
        self.assertEqual([e['message_id'] for e in fresh.events if e['kind'] == 'message_read'], ['latest'])
        bubbles = [e['text'] for e in fresh.events if e.get('delivery_rejected') == 'unsent']
        self.assertEqual(bubbles, [b['text'] for b in bodies])
        fresh.busy = False  # The fixture replaces serve_chat's input loop.
        for body in bodies:
            self.assertEqual(self.call('/api/message/action', {'action': 'delete', 'message_id': body['request_id']})[0], 200)
            self.assertTrue(self.call('/api/send', body)[1]['duplicate'])
        self.assertNotIn('hidden text', str(fresh.events) + str(self.store.read('test/incoming-submissions.jsonl')))

    def test_boot_uses_chat_receipts_not_media_files_to_decide_duplicates(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        bodies = {}
        for state in ('orphan', 'received', 'canonical', 'uncertain', 'deleted'):
            media = self.hub.media.save_media('image/png', b'\x89PNG\r\n\x1a\n' + state.encode())
            digest = processing.submission_digest(state, [media['id']])
            media = self.hub.media.commit_media(media['id'], state, digest)
            bodies[state] = {'text': state, 'request_id': state, 'media': {'id': media['id']}}
            if state != 'orphan':
                chat.persist_incoming(state, state, media, source='desktop')
            if state == 'canonical':
                self.store.append(chat.path, {'role': 'user', 'message_id': state, 'content': state, 'media': media})
            if state == 'uncertain':
                chat.mark_incoming_processing([state])
            if state == 'deleted':
                chat.commit_incoming([state])

        reopened = Hub('Test', self.hub.activity, media_root=self.hub.media.root, starting=True)
        self._start_server(reopened)
        self.assertEqual(self.call('/api/send', bodies['orphan'])[0], 409)

        self._attach_chat(Chat(self.cfg, self.store, Budget(self.store), self.model), reopened)
        inputs = reopened.input_coordinator
        self.assertTrue(inputs.is_empty(), 'no interrupted local photos are replayed')
        for state in ('canonical', 'uncertain', 'deleted', 'orphan', 'received'):
            status, receipt = self.call('/api/send', bodies[state])
            self.assertEqual((status, receipt['duplicate']), (200, state in ('canonical', 'uncertain', 'deleted')))
        self.assertEqual([inputs.take().message_id for _ in range(2)], ['orphan', 'received'])
        self.assertTrue(inputs.is_empty())

    def test_failed_voice_does_not_disable_stop_for_text_in_same_batch(self):
        media = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional voice')
        self.hub.media.record_voice_result(media['id'], '', 'recognition failed')

        stops = []

        def model(*args, **kwargs):
            self.assertEqual(self.call('/api/request-reply', {})[0], 202)
            stops.append((self.call('/api/events')[1]['busy'], self.call('/api/stop', {})[0]))
            return 'discard me', 10, 5, 0

        def scenario(_):
            self._wait_web_idle()
            origin = f'http://127.0.0.1:{self.port}'
            self.call('/api/composing', {'composing': True}, origin=origin)
            self.assertEqual(self.call('/api/send', {'text': '[voice message]', 'media': {'id': media['id']}})[0], 200)
            self.assertEqual(self.call('/api/send', {'text': 'keep me'})[0], 200)
            self.call('/api/composing', {'composing': False}, origin=origin)
            self._wait_web_event(kind='message_processing')
            self._wait_web_idle()

        self.model.side_effect = model
        self.run_loop(scenario)
        self.assertEqual(stops, [(True, 200)])
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl')], ['keep me'])

    def test_stop_during_transcription_includes_queued_text_but_not_later_text(self):
        voice = self.hub.media.save_voice('audio/wav', self._silent_wav())
        release = threading.Event()

        def transcribe(*args):
            release.wait(5)
            return 'late transcript', ''

        def scenario(_):
            self._wait_web_idle()
            body = {'text': '[voice message]', 'media': {'id': voice['id']}}
            self.assertEqual(self.call('/api/send', body)[0], 200)
            self.assertTrue(self.wait(lambda: self.call('/api/events')[1]['transcribing_voice']))
            self.assertEqual(self.call('/api/send', {'text': 'before', 'request_id': 'before'})[0], 200)
            self.assertEqual(self.call('/api/stop', {})[0], 200)
            self.assertEqual(self.call('/api/send', {'text': 'after'})[0], 200)
            self._wait_web_event(kind='error', request='before')
            release.set()
            self.assertTrue(self.wait(lambda: voice['id'] not in self.hub.media.voice_jobs))
            self.assertIsNone(self.hub.media.info(voice['id']))
            self.assertTrue(self.call('/api/send', body)[1]['duplicate'])
            self._wait_web_event(kind='assistant')

        with patch('veil.chat.voice_output.transcribe_voice', side_effect=transcribe):
            self.run_loop(scenario)
        self.model.assert_called_once()
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl')], ['before', 'after', 'A fictional reply'])

    def test_photo_is_budgeted_as_vision_tokens(self):
        messages = [{'role': 'user', 'content': [
            {'type': 'text', 'text': 'fictional caption'},
            {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + 'A' * 5_000_000}},
        ]}]
        estimated = estimate_request_tokens(messages)
        self.assertGreaterEqual(estimated, 4096)
        self.assertLess(estimated, 5000)
        self.assertGreaterEqual(estimate_request_tokens(messages, calibration=0.24), 4096)

    def test_poll_does_not_duplicate_the_inventory_or_insert_it_into_chat(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        def fake_loop(actual_chat, **_kwargs):
            actual_chat.send('fictional capability question')
        with patch('veil.server.web_agent.run_chat', side_effect=fake_loop):
            serve_chat(chat, self.hub)
        model_messages = self.model.call_args.args[0]
        self.assertFalse(any(item['content'].startswith('CURRENT CAPABILITIES') for item in model_messages))
        with patch.object(chat_tools, 'current_capability_snapshot', side_effect=AssertionError):
            snapshot = self.hub.snapshot(0)
        self.assertTrue({'runtime_status', 'capability_record', 'current_capabilities'}.isdisjoint(snapshot))
        self.assertIn('tool_inventory', snapshot['live_context'])

    def test_chat_append_failure_releases_photo_output_buffer_and_stops_service(self):
        hub = self.hub
        hub.busy = False
        media = hub.media.save_media('image/png', b'\x89PNG\r\n\x1a\nfictional')
        self.assertEqual(hub.submit('photo', 'failed-append', media['id']).status, 'accepted')
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        append = self.store.append
        def fail_chat_row(path, row):
            if path == chat.path:
                hub.output('buffered diagnostic')
                raise UserError('fictional disk failure')
            return append(path, row)
        with patch.object(self.store, 'append', side_effect=fail_chat_row):
            with self.assertRaises(UserError):
                serve_chat(chat, hub)
        self.assertTrue(hub.stopping)
        self.assertIsNone(hub.deferred_outputs)
        self.assertFalse(any(e['kind'] == 'user' for e in hub.events))
        self.assertTrue(any(e['text'] == 'buffered diagnostic' for e in hub.events))
        self.model.assert_not_called()

    def test_stop_all_includes_every_paused_task_after_restart(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self._attach_chat(chat)
        self.hub.busy = False
        ids = []
        for wake in ('first', 'second'):
            with chat.background_turn(wake):
                task = chat.paused_tasks.save_paused_task(
                    chat, request_id=wake, goal=wake,
                    input_text=wake, failure_reason='offline')
                ids.append(task['id'])
        self.assertTrue(self.call('/api/events')[1]['has_paused_tasks'])
        self.assertEqual(self.call('/api/stop', {'scope': 'reply'})[0], 409)
        self.assertEqual(self.call('/api/stop', {'scope': 'all'})[0], 200)
        fresh = self._restart_hub()
        self.assertFalse(self.call('/api/events')[1]['has_paused_tasks'])
        for task_id in ids:
            self.assertEqual(fresh.chat.paused_tasks.paused_task(task_id)['status'], 'cancelled')
        self.model.assert_not_called()

    def test_stopping_a_paused_task_keeps_health_responsive(self):
        entered, release, health_ready = (threading.Event() for _ in range(3))
        stopped, health = [], []

        def cancel_paused_task(_reason):
            entered.set()
            return release.wait(5)

        def read_health():
            health.append(self.call('/api/health')[0])
            health_ready.set()

        self.hub.busy = False
        self.hub.chat = SimpleNamespace(paused_tasks=SimpleNamespace(cancel_paused_task=cancel_paused_task))
        worker = threading.Thread(target=lambda: stopped.append(self.call('/api/stop', {})[0]))
        probe = threading.Thread(target=read_health)
        worker.start()
        try:
            self.assertTrue(entered.wait(3))
            probe.start()
            self.assertTrue(health_ready.wait(2), 'stopping a paused task blocked the HTTP server')
        finally:
            release.set()
            worker.join(5)
            if probe.ident is not None:
                probe.join(5)
        self.assertEqual(stopped, [200])
        self.assertEqual(health, [200])

    def test_slow_media_commit_does_not_block_events_or_other_handlers(self):
        hub = self.hub
        hub.busy = False
        media = hub.media.save_media('image/png', b'\x89PNG\r\n\x1a\nfictional')
        body = {'text': 'photo', 'request_id': 'slow', 'media': {'id': media['id']}}
        with self._during_admission(body, hold_media=True):
            self.assertTrue(hub.cond.acquire(timeout=1), 'storage held the event lock')
            try:
                hub.push('notice', 'responsive')
                self.assertEqual(hub.submit('other', 'other').status, 'busy')
                self.assertEqual(hub.submit('photo', 'slow', media['id']).status, 'busy')
                self.assertTrue(hub.input_coordinator.is_empty())
            finally:
                hub.cond.release()
        self.assertFalse(hub.input_coordinator.submission_pending)
        self.assertEqual(hub.submit('photo', 'slow', media['id']).status, 'duplicate')
        self.assertEqual(hub.input_coordinator.take().message_id, 'slow')
        self.assertTrue(hub.input_coordinator.is_empty())

    def test_failed_image_storage_and_delivery_both_release_admission_for_retry(self):
        hub = self.hub
        hub.busy = False
        media = hub.media.save_media('image/png', b'\x89PNG\r\n\x1a\nfictional')
        with patch.object(hub.media, 'commit_media', side_effect=OSError('fictional')):
            self.assertEqual(hub.submit('photo', 'retry', media['id']).status, 'media_storage')
        self.assertFalse(hub.input_coordinator.submission_pending)
        self.assertFalse(hub.busy)
        self.assertNotIn('retry', hub.input_coordinator.submissions)
        self.assertEqual(hub.submit('photo', 'retry', media['id']).status, 'accepted')
        committed = hub.media.info(media['id'])
        hub.finish_media_submission(False, 'photo', committed, 'retry')
        self.assertNotIn('retry', hub.input_coordinator.submissions)
        hub.busy = False
        self.assertEqual(hub.submit('changed', 'retry', media['id']).status, 'conflict')
        self.assertEqual(hub.submit('photo', 'retry', media['id']).status, 'accepted')

    def test_failed_receipt_preserves_already_saved_media(self):
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        photo = self.hub.media.save_media('image/png', b'\x89PNG\r\n\x1a\nfictional')
        voice = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional')
        committed = self.hub.media.commit_media(voice['id'], 'durable-voice', b'1' * 32)
        for request_id, content, media in (('durable-photo', 'saved photo', photo), ('durable-voice', '[voice message]', committed)):
            self.store.append(self.hub.chat.path, {'role': 'user', 'content': content, 'message_id': request_id, 'media': media})
            self.hub.finish_media_submission(False, content, media, request_id, 'phone')
            events = [e['kind'] for e in self.hub.events if e.get('message_id') == request_id]
            self.assertEqual(events, ['user'])
        self.assertFalse(self.hub.media.info(voice['id']).get('delivery_pending'))

    def wait(self, predicate, seconds=5):
        end = threading.Event()
        for _ in range(int(seconds * 50)):
            if predicate():
                return True
            end.wait(0.02)
        return False

    def _wait_web_event(self, *, kind=None, request=None, text=None):
        def match(event):
            return ((kind is None or event['kind'] == kind)
                    and (request is None or event.get('request_id') == request)
                    and (text is None or event['text'] == text))
        self.assertTrue(self.wait(lambda: any(match(e) for e in self.call('/api/events')[1]['events'])),
                        (kind, request, text))

    def _wait_web_idle(self):
        self.assertTrue(self.wait(lambda: not self.call('/api/events')[1]['busy']))

    def run_loop(self, scenario):
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model,
                    approval=self.hub.approval, output=self.hub.output)
        result = {}

        def client():
            try:
                scenario(result)
            except BaseException:  # reported in the main thread
                result['error'] = traceback.format_exc()
            finally:
                self.hub.request_stop()

        thread = threading.Thread(target=client)
        thread.start()

        serve_chat(chat, self.hub)   # main thread: the chat loop uses signal handlers
        self.hub.stop()              # the loop and its chat writes have completed
        thread.join()
        self.assertNotIn('error', result, result.get('error'))
        return result

    def test_service_main_starts_isolated_chat_and_clears_endpoint_on_exit(self):
        from contextlib import nullcontext

        from veil.server import web_agent
        cfg_root = self.store.root.parent
        isolated_data = cfg_root / 'launcher-test-data'
        def connected(chat, hub, **options):
            endpoint = json.loads((isolated_data / 'web_service.json').read_text(encoding='utf-8'))
            request = urllib.request.Request(f"http://127.0.0.1:{endpoint['port']}/api/events",
                                             headers={'X-Token': endpoint['token']})
            with urllib.request.urlopen(request, timeout=4) as response:
                self.assertIsInstance(json.load(response)['events'], list)
            self.assertEqual(hub.media.root, isolated_data.resolve() / 'test' / 'media')
            self.assertTrue(options['acceptance'])
        with patch('veil.core.veil_agent.make_model', side_effect=lambda *_a, **_kw: (nullcontext(), self.model)), \
             patch.object(web_agent, 'serve_chat', side_effect=connected) as serving:
            self.assertEqual(web_agent.main(['--acceptance', '--character', 'test',
                                             '--config-root', str(cfg_root), '--data-dir', str(isolated_data)]), 0)
        serving.assert_called_once()
        self.assertFalse((isolated_data / 'web_service.json').exists())

    def test_route_permission_matrix_keeps_token_and_game_origin_boundaries(self):
        from veil.server.local_http import LocalRequestHandler

        get_paths = set(LocalRequestHandler.GET_ROUTES)
        get_paths.update(('/api/brain/health', '/api/brain/health/export', '/media/missing', '/sticker/missing'))
        for path in sorted(get_paths):
            with self.subTest(method='GET', path=path):
                self.assertEqual(self.call(path, token='wrong')[0], 403)
        for path in sorted(LocalRequestHandler.POST_ROUTES):
            with self.subTest(method='POST', path=path):
                # Authorization is checked before the body; do not race an early close with a second write.
                self.assertEqual(self.call(path, b'', token='wrong')[0], 403)
        self.assertEqual(self.call('/game/missing/file', token='wrong')[0], 404)
        self.assertEqual(self.call('/game/missing/score', {}, token='wrong')[0], 403)
        self.assertEqual(self.call('/api/events', host='evil.example')[0], 403)
        self.assertEqual(self.call('/api/events', origin='http://evil.example')[0], 403)
        self.assertFalse(self.hub.stopping)
        self.model.assert_not_called()
        origin = f'http://127.0.0.1:{self.port}'
        self.assertEqual(self.call('/game/missing/score', b'', token='wrong', origin=origin)[0], 404)

    def test_activity_toggle_is_authorized_persistent_and_task_free(self):
        status, state = self.call('/api/events')
        self.assertEqual(status, 200)
        self.assertFalse(state['activity_enabled'])
        self.assertNotIn('token', state)
        self.assertEqual(self.call('/api/activity', {'enabled': True}, token='wrong')[0], 403)
        self.assertFalse(self.hub.activity.enabled())
        self.assertEqual(self.call('/api/activity', {'enabled': True})[0], 200)
        reopened = ActivityState(self.store.root / 'test' / 'resident-state.json')
        self.assertTrue(reopened.enabled())
        self.assertEqual(self.call('/api/activity', {'enabled': False})[0], 200)
        self.assertFalse(reopened.enabled())

    def test_activity_availability_transitions_are_dated_in_capability_history(self):
        from veil.tools.tools_agent import FilesystemTools
        manager = FilesystemTools(self.store.root.parent, self.cfg, self.store)
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, **file_tool_options(manager))
        self.hub.activity_transition = lambda enabled: chat_tools.set_activity_enabled(chat, self.hub.activity, enabled)
        self.assertTrue(self.hub.set_activity(True))
        self.assertTrue(self.hub.set_activity(True))  # No event without a state transition.
        self.assertTrue(self.hub.set_activity(False))
        row = json.loads(manager.cap_path.read_text(encoding='utf-8'))
        updates = row['capability_updates']
        self.assertEqual(len(updates), 2)
        self.assertIn('was enabled', updates[0]['text'])
        self.assertIn('was paused', updates[1]['text'])
        self.assertTrue(all(datetime.fromisoformat(item['at']).utcoffset().total_seconds() == 0
                            for item in updates))

    def test_exit_saves_the_user_message_without_publishing_the_late_reply(self):
        gate = threading.Event()
        model_started = threading.Event()

        def slow_model(*_args, **_kwargs):
            model_started.set()
            gate.wait(5)
            return ('A fictional reply', 100, 20, 10)

        self.model.side_effect = slow_model

        def scenario(_):
            self._wait_web_idle()
            self.assertEqual(self.call('/api/send', {'text': 'keep this message'})[0], 200)
            self.assertTrue(model_started.wait(5))
            self.assertEqual(self.call('/api/exit', {}), (202, {'ok': True, 'state': 'accepted'}))
            during = self.call('/api/events')[1]
            self.assertTrue(during['stopping'])
            self.assertFalse(during['stopped'])
            self.assertEqual(self.call('/api/exit', {}), (202, {'ok': True, 'state': 'stopping'}))
            self.assertEqual(self.call('/api/send', {'text': 'not sent'})[0], 409)
            self.assertEqual(self.call('/api/activity', {'enabled': True})[0], 409)
            gate.set()
            self.assertTrue(self.wait(lambda: self.hub.stopped))

        self.run_loop(scenario)
        self.assertFalse(self.hub.activity.enabled())
        self.assertTrue(self.hub.snapshot(0)['stopped'])
        self.assertEqual(self.call('/api/exit', {}), (200, {'ok': True, 'state': 'stopped'}))
        self.assertEqual([m['content'] for m in self.store.read('test/chat.jsonl')],
                         ['keep this message'])
        self.assertFalse(any(e['kind'] == 'assistant' for e in self.hub.events))

    def test_composing_uses_authenticated_device_and_idle_heartbeat_does_not_reclaim(self):
        desktop = f'http://127.0.0.1:{self.port}'
        phone = self.server.gateway_token
        post = lambda device, body: self.call(
            '/api/composing', body, origin=desktop if device == 'desktop' else None,
            gateway=phone if device == 'phone' else None,
        )[0]
        self.assertEqual(post('desktop', {'composing': True, 'client_id': 'same', 'seq': 1}), 200)
        self.assertEqual(post('phone', {'composing': True, 'client_id': 'same', 'seq': 1}), 200)
        self.assertEqual(self.hub.input_coordinator.composing_owner, 'phone')
        self.assertEqual(post('desktop', {
            'composing': True, 'client_id': 'same', 'seq': 2, 'activity': False,
        }), 200)
        self.assertEqual(self.hub.input_coordinator.composing_owner, 'phone')
        self.assertEqual(post('phone', {'composing': False, 'client_id': 'same', 'seq': 2}), 200)
        self.assertFalse(self.hub.input_coordinator.is_composing(),
                         'idle desktop focus cannot keep a phone submission blocked')

        self.assertEqual(post('desktop', {'composing': True, 'client_id': 'same', 'seq': 3}), 200)
        self.assertTrue(self.hub.input_coordinator.is_composing(),
                        'desktop typing after the phone closes becomes the active composer')
        self.assertEqual(post('desktop', {'composing': False, 'client_id': 'same', 'seq': 4}), 200)
        self.assertFalse(self.hub.input_coordinator.is_composing())

        self.assertEqual(post('desktop', {'composing': True, 'client_id': 'same', 'seq': 5}), 200)
        self.assertEqual(post('desktop', {
            'composing': False, 'cancelled': True, 'client_id': 'same', 'seq': 6,
        }), 200)
        self.assertFalse(self.hub.input_coordinator.is_composing())

    def test_stop_interrupts_an_autonomous_response_while_composer_stays_open(self):
        from veil.autonomy.autonomy import AutonomyController

        started, returned = threading.Event(), threading.Event()

        def model(*_args, **_kwargs):
            started.set()
            self.assertTrue(returned.wait(5))
            return 'Unpublished autonomous answer', 100, 20, 10

        self.model.side_effect = model
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        self.hub.background_state.claim_wake()
        chat.wait_for_composer = lambda: self.hub.input_coordinator.wait_for_complete_expression(interruptible=True)
        self.hub.activity.set(True)
        controller = AutonomyController(chat, self.hub)
        worker = threading.Thread(target=controller.run)
        worker.start()
        try:
            self.assertTrue(started.wait(3))
            self.assertEqual(self.call('/api/composing', {
                'composing': True, 'client_id': 'phone', 'seq': 1,
            })[0], 200)
            self.assertEqual(self.call('/api/stop', {})[0], 200)
            returned.set()
            worker.join(2)
            self.assertFalse(worker.is_alive(), 'Stop must finish without closing the composer')
            self.assertTrue(self.hub.is_user_composing())
            self.assertEqual(controller.rows[-1]['result'], '被打断')
            self.assertFalse(any(e['kind'] == 'assistant' for e in self.hub.events))
            self.model.assert_called_once()
        finally:
            returned.set()
            self.hub.input_coordinator.set_composing(False, 'phone')
            worker.join(5)

    def test_stop_after_model_finishes_closes_processing_record_without_publishing_reply(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.addCleanup(chat.mcp_services.close)

        def stop_before_final_delivery():
            chat.user_stop.set()
            return False

        from veil.chat.tool_turn import ToolTurn
        run = ToolTurn.run

        def finish(turn):
            reply = run(turn)
            chat.wait_for_composer = stop_before_final_delivery
            return reply

        with patch.object(ToolTurn, 'run', finish):
            self.assertEqual(chat.send('Keep this input', message_id='held'), '')
        self.model.assert_called_once()
        self.assertEqual([r['content'] for r in self.store.read(chat.path)], ['Keep this input'])
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'failed')
        self.assertTrue(any('Keep this input' in str(row) for row in chat.history))

        chat.user_stop.clear()
        chat.wait_for_composer = None
        from veil.chat.reply_cadence import request_reply
        with patch.object(ToolTurn, 'run', finish):
            request_reply(chat, {}, lambda _: None)
        self.assertEqual(self.model.call_count, 2)
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'failed')

    def test_stop_commits_held_messages_without_sending_and_next_message_still_works(self):
        held = {'held-first': '[表情包：测试/一]', 'held-second': '[表情包：测试/二]'}

        def scenario(_):
            self._wait_web_idle()
            gateway = self.server.gateway_token
            self.assertEqual(self.call('/api/composing', {'composing': True}, gateway=gateway)[0], 200)
            voice = self.hub.media.save_voice('audio/wav', self._silent_wav())
            self.hub.media.record_voice_result(voice['id'], '', 'failed')
            body = {'text': '[voice message]', 'media': {'id': voice['id']}}
            self.assertEqual(self.call('/api/send', body, gateway=gateway)[0], 200)
            for request_id, text in held.items():
                self.assertEqual(self.call('/api/send', {'text': text, 'request_id': request_id}, gateway=gateway)[0], 200)
            self.assertEqual(self.call('/api/stop', {})[0], 200)
            self._wait_web_event(kind='error', request='held-second')
            self.model.assert_not_called()
            self.assertEqual(self.hub.chat.recover_uncommitted_incoming()[0], [])

            self.assertEqual(self.call('/api/composing', {'composing': False}, gateway=gateway)[0], 200)
            self.assertEqual(self.call('/api/send', {'text': 'fresh message'}, gateway=gateway)[0], 200)
            self._wait_web_event(kind='assistant', text='A fictional reply')

        self.run_loop(scenario)
        self.model.assert_called_once()
        self.assertEqual([(r['role'], r['content']) for r in self.store.read('test/chat.jsonl')],
                         [('user', held['held-first']), ('user', held['held-second']), ('user', 'fresh message'),
                          ('assistant', 'A fictional reply')])
        stopped = [r for r in self.store.read('test/message-processing.jsonl') if r['state'] == 'failed']
        self.assertEqual([r['message_ids'] for r in stopped], [list(held)])

    def test_stop_then_exit_preserves_queued_inputs_and_executes_pending_command_once(self):
        photo = self.hub.media.save_media('image/png', b'\x89PNG\r\n\x1a\nfictional')
        batch = [{'text': '/tmp/foo is a path', 'request_id': 'path'},
                 {'text': '[图片]', 'request_id': 'photo', 'media': {'id': photo['id']}},
                 {'text': '/resume', 'request_id': 'resume'}]

        def stop_and_exit(*args, **kwargs):
            for body in batch:
                self.assertEqual(self.call('/api/send', body)[0], 200)
            self.assertEqual(self.call('/api/stop', {})[0], 200)
            self.assertEqual(self.call('/api/exit', {})[0], 202)
            return 'discard me', 10, 5, 0

        def scenario(_):
            self._wait_web_idle()
            self.assertEqual(self.call('/api/send', {'text': 'first'})[0], 200)
            self.assertTrue(self.wait(lambda: self.hub.stopping))

        self.model.side_effect = stop_and_exit
        self.run_loop(scenario)
        self.model.side_effect = None
        self.hub = Hub('Test', self.hub.activity, media_root=self.hub.media.root, starting=True)
        self._start_server(self.hub)

        def late_caption(_):
            self._wait_web_idle()
            batch.append({'text': 'late caption', 'request_id': 'caption', 'after_media': 'photo'})
            self.assertEqual(self.call('/api/send', batch[-1])[0], 200)
            self._wait_web_event(kind='error', request='caption')

        self.run_loop(late_caption)
        self.assertTrue(self.hub.activity.enabled())
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl')],
                         ['first', batch[0]['text'], '[图片]', 'late caption'])
        fresh = self._restart_hub()
        self.assertEqual([e['message_id'] for e in fresh.events if e.get('media')], ['photo'])
        for body in batch:
            self.assertTrue(self.call('/api/send', body)[1]['duplicate'])
        self.model.assert_called_once()

    def test_terminal_pause_commands_are_persisted_without_model_calls(self):
        def scenario(_):
            self._wait_web_idle()
            for command, active in (('/resume', True), ('/pause', False)):
                self.assertEqual(self.call('/api/send', {'text': command})[0], 200)
                self._wait_web_idle()
                self.assertEqual(self.hub.activity.enabled(), active)
            self.call('/api/send', {'text': '/quit'})

        self.run_loop(scenario)
        self.model.assert_not_called()

    def test_message_round_trip_and_commands(self):
        def scenario(result):
            self._wait_web_idle()
            self.assertEqual(self.call('/api/send', {'text': '你好 hello'})[0], 200)
            self._wait_web_event(kind='assistant')
            self._wait_web_idle()
            self.call('/api/send', {'text': '/cost'})
            self.assertTrue(self.wait(lambda: any('今天' in e['text'] for e in self.call('/api/events')[1]['events'])))
            self.assertEqual(self.call('/api/send', {'text': '/quit'})[0], 200)

        self.run_loop(scenario)
        kinds = [(e['kind'], e['text']) for e in self.hub.events]
        self.assertIn(('user', '你好 hello'), kinds)
        self.assertIn(('assistant', 'A fictional reply'), kinds)
        self.assertTrue(any(k == 'notice' and '正在保存并退出' in t for k, t in kinds))
        self.assertEqual(self.model.call_count, 1)
        saved = self.store.read('test/chat.jsonl')
        self.assertEqual([m['content'] for m in saved], ['你好 hello', 'A fictional reply'])

    def test_second_message_while_busy_replaces_unsent_plain_draft(self):
        one = {'text': 'one', 'request_id': 'one'}
        two = {'text': 'two', 'request_id': 'two'}

        def check_retries():
            for body in (one, two):
                self.assertEqual(self.call('/api/send', body), (200, {'ok': True, 'duplicate': True}))
            self.assertEqual(self.call('/api/send', {**one, 'text': 'different'})[0], 409)

        def model(*args, **kwargs):
            if self.model.call_count == 1:
                self.assertEqual(self.call('/api/send', two)[0], 200)
                check_retries()
                return 'obsolete draft', 10, 5, 0
            return 'answer to both', 10, 5, 0

        def scenario(_):
            self._wait_web_idle()
            self.assertEqual(self.call('/api/send', one)[0], 200)
            self._wait_web_event(kind='assistant', text='answer to both')
            self._wait_web_idle()
            check_retries()

        self.model.side_effect = model
        self.run_loop(scenario)
        with (self.store.root / 'test/incoming-submissions.jsonl').open('a', encoding='utf-8') as log:
            for n in range(1024):
                log.write(json.dumps({'message_id': str(n), 'state': 'received', 'content': 'later'}) + '\n')
                log.write(json.dumps({'message_id': str(n), 'state': 'committed'}) + '\n')
        fresh = self._restart_hub()
        check_retries()
        self.assertTrue(fresh.input_coordinator.is_empty())
        self.assertEqual(self.model.call_count, 2)
        self.assertEqual(timeline_texts(self.model.call_args.args[0][-1]['content']),
                         ['[from desktop] one', '[from desktop] two'])
        self.assertEqual([(m['role'], m['content']) for m in self.store.read('test/chat.jsonl')],
                         [('user', 'one'), ('user', 'two'), ('assistant', 'answer to both')])
        self.assertEqual([e['text'] for e in self.hub.events if e['kind'] == 'assistant'], ['answer to both'])

    def test_provider_failure_next_message_and_immediate_reply_are_distinct_http_actions(self):
        from veil.chat.processing import record_processing

        self.model.side_effect = [
            RuntimeError('private provider detail'), ('Reply to new text', 100, 20, 10),
            RuntimeError('private provider detail'), ('Recovered reply', 100, 20, 10),
        ]

        def send(key):
            self.assertEqual(self.call('/api/send', {'text': key, 'request_id': key})[0], 200)

        def scenario(_):
            self._wait_web_idle()
            send('first')
            self._wait_web_event(kind='error', request='first')
            self._wait_web_idle()
            send('second')
            self._wait_web_event(text='Reply to new text')
            self._wait_web_idle()
            send('retry-target')
            self._wait_web_event(kind='error', request='retry-target')
            self._wait_web_idle()
            record_processing(self.hub.chat, 'unrelated', 'replied')
            self.assertEqual(self.call('/api/request-reply', {})[0], 202)
            self._wait_web_event(text='Recovered reply')

        self.run_loop(scenario)
        self.assertEqual(self.model.call_count, 4)
        users = [r['content'] for r in self.store.read('test/chat.jsonl') if r['role'] == 'user']
        self.assertEqual(users, ['first', 'second', 'retry-target'])
        rows = self.store.read('test/message-processing.jsonl')
        retry = [r for r in rows if r['batch_id'] == 'retry-target']
        self.assertEqual([r['state'] for r in retry], ['pending', 'failed', 'pending', 'replied'])
        self.assertNotIn('read_message_id', retry[1])
        self.assertEqual(retry[2]['read_message_id'], 'retry-target')
        self.assertEqual([e['message_id'] for e in self.hub.events if e['kind'] == 'message_read'].count('retry-target'), 1)
        self.assertEqual(self.hub.chat.budget.totals()[2], 0)
        charges = [r for r in self.store.read('costs.jsonl') if r['type'] == 'settle' and float(r['amount']) > 0]
        self.assertEqual(len(charges), 4)
        for failure in charges[::2]:
            self.assertEqual(failure['amount'], failure['reserved_amount'])

    def test_budget_blocked_photo_never_enters_chat_or_retries(self):
        from decimal import Decimal

        photo_id = 'photo-' + 'a' * 32 + '_' + 'b' * 32
        photo = self.hub.media.save_media('image/png', b'\x89PNG\r\n\x1a\nfictional')
        self.model.return_value = ('Reply to the next text.', 100, 20, 0)

        def scenario(_result):
            self.assertTrue(self.wait(lambda: self.hub.ready and not self.hub.busy))
            budget = self.hub.chat.budget
            budget.bind_model_settings(None)
            budget.daily = Decimal('0.000001')
            self.assertEqual(self.call('/api/send', {
                'text': 'discard this photo and caption', 'request_id': photo_id, 'media': {'id': photo['id']},
            })[0], 200)
            self.assertTrue(self.wait(lambda: any(e['kind'] == 'message_removed' and e.get('message_id') == photo_id
                                                  for e in self.hub.snapshot(0)['events'])))
            self.assertEqual(self.model.call_count, 0)
            incoming = self.store.read('test/incoming-submissions.jsonl')
            self.assertEqual([row['state'] for row in incoming if row.get('message_id') == photo_id][-1], 'failed')
            self._wait_web_event(kind='error', request=photo_id)
            self.assertFalse(any(e.get('message_id') == photo_id and e['kind'] == 'user'
                                 for e in self.hub.snapshot(0)['events']))
            budget.daily = Decimal('10')
            self.assertEqual(self.call('/api/send', {'text': 'A new draft', 'request_id': 'new-text'})[0], 200)
            self._wait_web_event(kind='assistant', text='Reply to the next text.')
            self.assertNotIn('discard this photo and caption', str(self.model.call_args))
            self.assertNotIn('image_url', str(self.model.call_args))

        self.run_loop(scenario)
        self.assertEqual(self.model.call_count, 1)
        self.assertEqual([r.get('message_id') for r in self.store.read('test/chat.jsonl') if r['role'] == 'user'],
                         ['new-text'])

    def test_click_while_generating_does_not_retry_a_delivered_reply(self):
        self._press_request_reply_during_generation(fail=False)
        self.assertEqual(self.model.call_count, 1)

    def test_click_while_generating_can_recover_a_failed_reply(self):
        self._press_request_reply_during_generation(fail=True)
        self.assertEqual(self.model.call_count, 2)

    def _press_request_reply_during_generation(self, *, fail):
        def generate(*args, **kwargs):
            if self.model.call_count == 1:
                for _ in range(2):
                    self.assertEqual(self.call('/api/request-reply', {})[0], 202)
                if fail:
                    raise RuntimeError('fictional provider outage')
            return 'One reply', 100, 20, 10

        self.model.side_effect = generate

        def scenario(result):
            self._wait_web_idle()
            self.assertEqual(self.call('/api/send', {'text': 'hello', 'request_id': 'original'})[0], 200)
            self._wait_web_event(kind='assistant', text='One reply')
            self.assertTrue(self.wait(lambda: not self.hub.busy and self.hub.input_coordinator.is_empty()))

        self.run_loop(scenario)
        rows = self.store.read('test/chat.jsonl')
        self.assertEqual([r['content'] for r in rows if r['role'] == 'assistant'], ['One reply'])

    def test_empty_plain_reply_is_recoverable_after_restart(self):
        from veil.core.agent_types import EmptyReplyError

        initial = Chat(self.cfg, self.store, Budget(self.store), Mock(return_value=('', 10, 2, 0)))
        with self.assertRaises(EmptyReplyError):
            initial.send('first', message_id='first')
        failure = self.store.read('test/message-processing.jsonl')[-1]
        self.assertEqual(failure['state'], 'failed')
        self.assertEqual(failure['request_id'], initial.history_events[-1]['request_id'])

        def scenario(result):
            # run_loop opens a fresh Chat over the same durable store.
            self.assertTrue(self.wait(lambda: any(
                e['kind'] == 'error' and '接口没有返回文字回复' in e['text']
                for e in self.call('/api/events')[1]['events'])))
            result['retry'] = self.call('/api/request-reply', {})[0]
            self._wait_web_event(kind='assistant', text='A fictional reply')

        self.assertEqual(self.run_loop(scenario)['retry'], 202)
        self.model.assert_called_once()
        self.assertEqual([(row['role'], row['content']) for row in self.store.read('test/chat.jsonl')],
                         [('user', 'first'), ('assistant', 'A fictional reply')])
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'replied')

    def _restart_after_chat_change(self, action):
        self.model.side_effect = RuntimeError('fixture provider unavailable')

        def scenario(_result):
            self._wait_web_idle()
            self.assertEqual(self.call('/api/send', {'text': 'fixture prior text', 'request_id': 'prior'})[0], 200)
            self._wait_web_event(kind='error')
            self._wait_web_idle()
            if action == 'recall':
                self.assertEqual(self.call('/api/message/action', {'action': 'recall', 'message_id': 'prior'})[0], 200)
            else:
                self.assertEqual(self.call('/api/send', {'text': '/new', 'request_id': 'next'})[0], 200)
                self._wait_web_event(kind='reset')

        self.run_loop(scenario)
        fresh = self._restart_hub()
        self.assertNotIn('fixture prior text', [event['text'] for event in fresh.events])
        self.assertFalse(any(event['kind'] == 'error' for event in fresh.events))

    def test_recall_removes_failed_receipt_on_restart(self):
        self._restart_after_chat_change('recall')

    def test_new_conversation_does_not_recover_previous_conversation_error(self):
        self._restart_after_chat_change('new')

    def test_bulk_expiry_stays_in_approval_history_not_connected_chat(self):
        from datetime import timedelta
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        pending = self.hub.chat.pending_approvals
        requests = [pending.add(f'fixture request {i}') for i in range(22)]
        future = datetime.now().astimezone() + timedelta(days=30)
        with patch('veil.tools.pending_approvals._now', return_value=future):
            for _ in range(2):
                status, items = self.call('/api/pending-approvals')
                self.assertEqual(status, 200)
                self.assertEqual(len(items['items']), 20)  # UI window stays unchanged.
                self.assertEqual(items['items'][0]['status'], 'expired')
                self.assertNotIn('expiry_receipts', items)
        self.assertEqual(len(requests), 22)
        self.assertEqual(pending.timeline(''), [])
        self.assertEqual(pending.context(), '')
        self.assertFalse(any('已过期' in row['text'] for row in self.hub.events))

    def test_due_calendar_read_error_surfaces_and_recovers_on_next_poll(self):
        from datetime import timedelta
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.hub.chat = chat
        current = datetime.now().astimezone()
        at = current - timedelta(minutes=10)
        with patch('veil.life.life_records.now', return_value=(current - timedelta(hours=2)).isoformat()):
            event = chat.life_records.write({'kind': 'event', 'title': 'fixture appointment', 'remind': True,
                                             'date': at.date().isoformat(), 'time': at.strftime('%H:%M')}, 'Lan')
        path = chat.life_records.path
        intact = path.read_bytes()
        path.write_text('{', encoding='utf-8')
        with patch.object(self.hub.input_coordinator, 'take',
                          side_effect=[None, AssertionError('calendar poll did not return an action')]):
            action = self.hub.input_fn()
        self.assertEqual(action.action, 'scheduled_notice')
        self.hub.output(action.payload)
        self.assertIn('日历提醒读取失败', self.hub.events[-1]['text'])
        self.assertEqual(path.read_bytes(), b'{')
        path.write_bytes(intact)
        self.hub.next_calendar_poll = 0
        with patch.object(self.hub.input_coordinator, 'take',
                          side_effect=[None, AssertionError('calendar poll did not return an action')]):
            action = self.hub.input_fn()
        self.assertEqual(action.action, 'calendar_reminder_due')
        self.assertEqual(action.payload['id'], event['id'])

    def test_concurrent_distinct_sends_have_one_atomic_winner(self):
        def scenario(_):
            self._wait_web_idle()
            with self._during_admission({'text': 'one', 'request_id': 'race-one'}):
                self.assertEqual(self.call('/api/send', {'text': 'two', 'request_id': 'race-two'})[0], 409)
            self._wait_web_event(kind='assistant')

        self.run_loop(scenario)
        self.model.assert_called_once()

    def test_approval_buttons_apply_once_to_the_exact_open_card(self):
        for body in ({'answer': 'y', 'id': 1}, {'answer': 'y'}):
            self.assertEqual(self.call('/api/approve', body)[0], 409)
        self.assertEqual(self.call('/api/approve', {'answer': 'maybe'})[0], 400)

        answers = {}
        for answer in ('y', 'n'):
            with self.subTest(answer=answer):
                prompt = f'Peter 想把内容写到 {answer}.txt（新文件）。同意吗？y/N '
                thread = threading.Thread(target=lambda: answers.update({answer: self.hub.approval(prompt)}))
                thread.start()
                self._wait_web_event(kind='approval', text=prompt)
                current = self.call('/api/events')[1]['pending']
                self.assertEqual(self.call('/api/approve', {'answer': 'y', 'id': current + 1})[0], 409)
                self.assertEqual(self.call('/api/approve', {'answer': answer, 'id': current})[0], 200)
                self.assertEqual(self.call('/api/approve', {'answer': 'y', 'id': current})[0], 409)
                thread.join(5)
                self.assertFalse(thread.is_alive())
        self.assertEqual(answers, {'y': 'y', 'n': 'n'})

    def test_native_wake_uses_exact_live_card_and_yields_to_the_owner(self):
        from veil.autonomy.autonomy import AutonomyController

        cfg = write_character(self.store.root.parent, input_tokens=32000, output_tokens=1000,
                                   config='[autonomy]\ndaily_max_runs=10\n[tools]\nenabled=true\nmax_steps=4\n[web]\nenabled=true')
        hub = self.hub
        hub.chat = chat = Chat(cfg, self.store, Budget(self.store), self.model, approval=hub.approval)
        runner = AutonomyController(chat, hub)
        hub.activity.set(True)
        manager = chat.mcp_services
        worker = Mock(retired=False, github_login='fixture')
        names = ('get_me', 'issue_write', 'browser_click')
        worker.tools = [SimpleNamespace(name=n, description=n, inputSchema={'type': 'object'},
                        annotations=SimpleNamespace(readOnlyHint=n == 'get_me')) for n in names]
        page = {'url': 'https://fixture.invalid/post', 'document': 12, 'epoch': 'e', 'tag': 'button',
                'label': 'publish', 'commit': True}
        dispatched = []
        def native(tool, args, **kw):
            if tool == 'browser_evaluate':
                return json.dumps(page)
            dispatched.append(tool)
            if action == 'compose-after':
                hub.input_coordinator.set_composing(True, 'phone')
                try:
                    self.assertFalse(kw['should_stop'](), 'typing must not abort an already dispatched approved call')
                finally:
                    hub.input_coordinator.set_composing(False, 'phone')
            return 'fixture result'
        worker.call.side_effect = native
        manager.config = {'enabled': True, 'services': [
            {'managed': sid, 'id': sid, 'enabled': True, 'permission': 'ask', 'command': 'fixture', 'args': []}
            for sid in ('github', 'chrome_bridge')]}
        for row in manager.config['services']:
            manager._link(row['id']).worker = worker
        with patch.object(manager, '_worker', return_value=worker), patch.object(manager, '_worker_status', return_value='connected'), patch.object(
                manager, '_catalog', side_effect=lambda svc, w: dict(manager._schema_entries(svc, w.tools))):
            for action, source in (('read', 'github'), ('y', 'github'), ('compose-after', 'github'), ('y', 'chrome_bridge'), ('n', 'github'),
                                   ('timeout', 'github'), ('stop', 'github'), ('input', 'github')):
                with self.subTest(action=action, source=source):
                    dispatched.clear()
                    tool = 'get_me' if action == 'read' else 'browser_click' if source == 'chrome_bridge' else 'issue_write'
                    name = 'mcp__' + source + '__' + tool
                    args = {'ref': 'e-e1'} if source == 'chrome_bridge' else {'owner': 'fixture', 'repo': 'fixture'}
                    msg = tool_response([_call(name, args)])
                    self.model.side_effect = [(msg, 80, 20, 0), (_text_message('Done.'), 80, 20, 0)]
                    cards = sum(e['kind'] == 'approval' for e in hub.events)
                    with patch('veil.server.web_agent.APPROVAL_WAIT_SECONDS', 0 if action == 'timeout' else 3):
                        thread = threading.Thread(target=runner.run)
                        thread.start()
                        if action not in ('timeout', 'read'):
                            self.assertTrue(self.wait(lambda: hub.pending is not None), runner.rows[-1:])
                            card = hub.pending
                            if action == 'stop':
                                self.assertEqual(self.call('/api/stop', {})[0], 200)
                            elif action == 'input':
                                self.assertEqual(self.call('/api/send', {'text':'Change of plan'})[0], 200)
                            else:
                                self.assertEqual(self.call('/api/approve', {'id': card, 'answer': 'y' if action == 'compose-after' else action})[0], 200)
                            thread.join(2)
                            self.assertEqual(self.call('/api/approve', {'id': card, 'answer': 'y'})[0], 409)
                        thread.join(4)
                        self.assertFalse(thread.is_alive())
                    self.assertEqual(dispatched, [tool] if action in ('y', 'read', 'compose-after') else [], runner.rows[-1:])
                    self.assertEqual(sum(e['kind'] == 'approval' for e in hub.events) - cards, int(action != 'read'))
                    self.assertIsNone(hub.pending)
                    if action == 'input':
                        hub.input_coordinator.take()
            self.assertFalse(chat.pending_approvals.list()['items'])

    def test_foreground_approval_never_receives_or_clears_the_wake_answer(self):
        answers, hub = {}, self.hub
        def ask(key, **options):
            answers[key] = hub.approval(key, **options)
        wake = threading.Thread(target=ask, args=('wake',), kwargs={'should_stop': lambda: False})
        front = threading.Thread(target=ask, args=('front',))
        wake.start()
        self.assertTrue(self.wait(lambda: hub.pending is not None))
        old = hub.pending
        front.start()
        self.assertTrue(self.wait(lambda: hub.pending not in (old, None)))
        self.assertEqual(self.call('/api/approve', {'id': old, 'answer': 'y'})[0], 409)
        self.assertEqual(hub.approval('late wake', should_stop=lambda: False), 'cancel')
        self.assertEqual(self.call('/api/approve', {'id': hub.pending, 'answer': 'y'})[0], 200)
        wake.join(2)
        front.join(2)
        self.assertEqual(answers, {'wake': 'cancel', 'front': 'y'})

        # The owner's next card can open after the click but before the old waiting thread runs.
        release = threading.Event()
        with patch('veil.server.settings_notices.publish_approval_request',
                   side_effect=lambda *_, live_id: release.wait(3) if hub.pending == live_id else None):
            first = threading.Thread(target=ask, args=('first',), kwargs={'should_stop': lambda: False})
            first.start()
            self.assertTrue(self.wait(lambda: hub.pending is not None))
            self.assertTrue(hub.answer(hub.pending, 'y'))
            next_card = threading.Thread(target=ask, args=('next',))
            next_card.start()
            self.assertTrue(self.wait(lambda: hub.pending is not None))
            self.assertTrue(hub.answer(hub.pending, 'n'))
            release.set()
            first.join(2)
            next_card.join(2)
        self.assertEqual((answers['first'], answers['next']), ('y', 'n'))

    def test_stopping_a_turn_marks_an_open_approval_as_cancelled(self):
        result = {}
        self.hub.busy = True
        self.hub.chat = SimpleNamespace(user_stop=threading.Event())
        thread = threading.Thread(target=lambda: result.update(a=self.hub.approval('approve me')))
        thread.start()
        self.assertTrue(self.wait(lambda: self.hub.pending is not None))
        self.assertTrue(self.hub.stop_turn())
        thread.join(5)
        self.assertEqual(result['a'], 'cancel')

    def test_open_approval_times_out_with_a_distinct_result(self):
        with patch('veil.server.web_agent.APPROVAL_WAIT_SECONDS', 0):
            self.assertEqual(self.hub.approval('approve me'), 'timeout')
        self.assertIsNone(self.hub.pending)
        self.assertTrue(any(e['kind'] == 'notice' and '超时' in e['text'] for e in self.hub.events))

    def test_multi_message_http_events_match_persisted_history(self):
        from tests.test_tools import ToolLoopTests
        fixture = ToolLoopTests()
        texts = ['Hello.', '你好。', 'See you，明天见。']
        calls = [fixture.tool_call('bubble_up', json.dumps({'text': text}), str(i))
                 for i, text in enumerate(texts)]
        self.cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 3})
        self.cfg.models.save({"builtin_overrides": {"fake": {"max_input_tokens": 12000}}})
        self.model.side_effect = [(fixture.message(calls), 100, 30, 0), (fixture.message(content=''), 120, 5, 0)]

        def scenario(result):
            self.assertTrue(self.wait(lambda: not self.call('/api/events')[1]['busy']))
            self.assertEqual(self.call('/api/send', {'text': 'hello'})[0], 200)
            self.assertTrue(self.wait(lambda: not self.call('/api/events')[1]['busy']))
            result['messages'] = [e['text'] for e in self.call('/api/events')[1]['events'] if e['kind'] == 'assistant']
            self.call('/api/send', {'text': '/cost'})
            self.assertTrue(self.wait(lambda: not self.call('/api/events')[1]['busy']))
            self.call('/api/send', {'text': '/quit'})

        self.assertEqual(self.run_loop(scenario)['messages'], texts)
        self.assertEqual([m['content'] for m in self.store.read('test/chat.jsonl')][1:], texts)
        self.assertEqual(self.model.call_count, 1)

    def test_dashboard_reads_recall_only_on_demand_and_only_when_the_source_changes(self):
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat.voice_style.path.write_text('Fixture voice style', encoding='utf-8')
        context_path = 'test/context-log.jsonl'
        recall_path = 'test/recall-diagnostics.jsonl'
        self.store.append(context_path, {'request_id': 'turn-a', 'kind': 'chat'})
        self.store.append(recall_path, {'request_id': 'turn-a', 'injected': ['old']})

        with patch.object(self.store, 'read_tail', wraps=self.store.read_tail) as tail:
            def recall_reads():
                return sum(call.args[0] == recall_path for call in tail.call_args_list)

            for _ in range(2):
                chat = self.call('/api/events?after=0&context=none')[1]
                self.assertNotIn('live_context', chat)
                self.assertNotIn('voice_style', chat)
                self.assertIn('pending', chat)
                self.assertIn('activity_enabled', chat)
                self.assertIn('active_background_jobs', chat)
                self.assertIn('tool_activity', chat)
            self.assertEqual(recall_reads(), 0)
            for _ in range(2):
                full = self.call('/api/events?after=0')[1]
                self.assertEqual(full['live_context']['voice_style']['text'], 'Fixture voice style')
                self.assertEqual(full['live_context']['turns'][0]['recall']['injected'], ['old'])
            self.assertEqual(recall_reads(), 1)
            self.store.append(recall_path, {'request_id': 'turn-a', 'injected': ['changed']})
            full = self.call('/api/events?after=0')[1]
            self.assertEqual(full['live_context']['turns'][0]['recall']['injected'], ['changed'])
            self.assertEqual(recall_reads(), 2)

    def test_diagnostics_trace_uses_only_requested_numbered_steps(self):
        from veil.system import request_snapshots
        self.hub.chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.data_root = self.store.root
        folder = request_snapshots.folder(self.store.root, self.cfg.id)
        folder.mkdir(parents=True, exist_ok=True)
        for name, row in [('request.v1.01.json', {'step': 1, 'blocks': []}),
                          ('request.v1.0002.json', {'step': 2, 'sent': False, 'blocks': [{}]}),
                          ('request.v1.other.03.json', {'step': 3, 'blocks': []})]:
            (folder / name).write_text(json.dumps({**row, 'raw': 'not part of the summary'}), encoding='utf-8')
        status, data = self.call('/api/diagnostics/trace?request_id=request.v1')
        self.assertEqual(status, 200)
        self.assertTrue(data['chain']['confirmed'])
        missing = self.call('/api/diagnostics/trace?request_id=request.missing')[1]
        self.assertFalse(missing['chain']['confirmed'])
        self.assertEqual([(row['step'], row['blocks']) for row in data['snapshots']], [(1, 0), (2, 1)])
        self.assertTrue(all('raw' not in row for row in data['snapshots']))

    def test_phone_push_suppresses_ordinary_chat_on_fresh_foreground_before_render(self):
        from http.client import HTTPConnection

        from tests.test_mobile_lan import KEY, MobileLanTest, serve
        from tests.test_phone_push import subscription
        from veil.autonomy import phone_push
        from veil.core.agent_types import SavedBubble
        from veil.server.local_http import save_endpoint
        from veil.server.mobile_gateway import create_server

        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        self.hub.ready = True
        save_endpoint(self.store.root / 'web_service.json', self.port, TOKEN,
                      self.server.gateway_token, role_id=self.cfg.id)
        gateway = create_server('127.0.0.1', 0, '127.0.0.0/24', self.store.root, KEY, self.cfg.id)
        gateway.scheme = 'https'

        def poll(port, after, view, binding, generation=None):
            started_at = self.hub.started_at if generation is None else generation
            receipt = f'{binding}:{view}' if generation is False else f'{binding}:{started_at}:{view}'
            connection = HTTPConnection('127.0.0.1', port, timeout=4)
            try:
                connection.request('GET', '/api/events?after=' + str(after),
                                   headers={'X-Token': KEY, 'X-Veil-Phone-View': receipt})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                return json.loads(response.read())
            finally:
                connection.close()

        completed = threading.Event()
        original = phone_push._deliver_web
        allow_delivery = threading.Event()
        allow_delivery.set()

        def deliver(*args):
            try:
                allow_delivery.wait(4)
                return original(*args)
            finally:
                completed.set()

        with serve(gateway) as port, patch.object(phone_push, '_deliver_web', side_effect=deliver), \
                patch.object(phone_push, '_send_web', return_value=201) as send:
            client = MobileLanTest()
            status, _, body = client.request(port, '/api/mobile/push', {'subscription': subscription()})
            self.assertEqual(status, 200)
            binding = json.loads(body)['binding']
            current = 0
            for key, stale in [('foreground', False), ('returning', True)]:
                with self.subTest(key=key):
                    if stale:
                        with self.hub.cond:
                            seen, mode, rendered, stamp, cursor = self.hub.phone_view
                            self.hub.phone_view = seen, mode, rendered, stamp - 3, cursor
                    completed.clear()
                    self.hub.output(SavedBubble('Test', {'content': f'{key}', 'message_id': key}))
                    self.assertFalse(completed.wait(0.2), 'allow the app to confirm delivery')
                    events = poll(port, current, 'chat', binding)['events']
                    current = next(row['id'] for row in events if row.get('message_id') == key)
                    self.assertTrue(completed.wait(3))
                    send.assert_not_called()

            for view in ('chat', 'live'):
                completed.clear()
                allow_delivery.clear()
                try:
                    key = f'already-seen-{view}'
                    self.hub.output(SavedBubble('Test', {'content': key, 'message_id': key}))
                    events = poll(port, current, 'other', binding)['events']
                    current = next(row['id'] for row in events if row.get('message_id') == key)
                    poll(port, current, f'chat:{current}' if view == 'chat' else 'live', binding)
                finally:
                    allow_delivery.set()
                self.assertTrue(completed.wait(3))
                send.assert_not_called()

            for view, token in [(None, binding), ('other', binding), ('chat', 'a' * 64)]:
                count = send.call_count
                completed.clear()
                if view is not None:
                    poll(port, current, view, token)
                self.hub.output(SavedBubble('Test', {'content': 'still push', 'message_id': token + str(view)}))
                self.assertTrue(completed.wait(3))
                self.assertEqual(send.call_count, count + 1)
                self.assertEqual(send.call_args.args[2], '给你发了一条新消息')

            from veil.server.settings_notices import publish_approval_request
            with patch('veil.windows.screen_pop.screen_state', return_value=(True, False, None)) as probe:
                for seen in (False, True):
                    probe.return_value = True, seen, None
                    completed.clear()
                    poll(port, current, 'chat', binding)
                    self.call('/api/screen-pop/next')
                    results = []
                    command = {'style': 'popup', 'text': 'fixture', 'count': 1}
                    worker = threading.Thread(target=lambda: results.append(self.hub.request_screen_pop(command)))
                    worker.start()
                    self.assertTrue(self.wait(lambda: self.call('/api/screen-pop/next')[1]['commands']))
                    pending = self.call('/api/screen-pop/next')[1]['commands'][0]
                    status, claim = self.call('/api/screen-pop/claim', pending)
                    self.assertEqual(status, 200)
                    style = 'danmaku' if seen else 'popup'
                    self.assertEqual(claim['command']['style'], style)
                    event = dict(pending, event='shown', total=1, style=style)
                    with patch('veil.server.web_agent.append_tool_receipt', side_effect=OSError):
                        self.assertEqual(self.call('/api/screen-pop/event', event)[0], 500)
                        self.assertFalse(results, 'failed receipt must not acknowledge display')
                    self.assertEqual(self.call('/api/screen-pop/event', event)[0], 200)
                    self.assertEqual(self.call('/api/screen-pop/event', event)[0], 200)
                    finish, invalid = ('finished', 'dismissed') if seen else ('dismissed', 'finished')
                    completion = dict(pending, event=finish, item=1)
                    self.assertEqual(self.call('/api/screen-pop/event', dict(completion, event=invalid))[0], 409)
                    self.assertEqual(self.call('/api/screen-pop/event', completion)[0], 200)
                    self.assertEqual(self.call('/api/screen-pop/event', completion)[0], 200)
                    rows = self.store.read(f'{self.cfg.id}/tools.jsonl')
                    self.assertEqual(sum(row.get('call_id') == pending['id'] for row in rows), 1)
                    self.assertEqual([row['screen_pop_event'] for row in rows[-2:]], ['shown', finish])
                    worker.join(3)
                    self.assertEqual(results[0]['state'], 'shown')
                    current = self.hub.last_event_id
                    poll(port, current, f'chat:{current}' if seen else 'other', binding)
                    self.assertTrue(completed.wait(3))
                    self.assertEqual(send.call_count, 4)

            for seen in (True, False):
                completed.clear()
                publish_approval_request(self.hub, {'message_id': f'approval:{seen}:request',
                                                    'content': 'fixture', 'time': datetime.now().isoformat()})
                event = self.hub.last_event_id
                poll(port, event, f'chat:{event if seen else current}', binding)
                self.assertTrue(completed.wait(3))
                self.assertEqual(send.call_count, 4 if seen else 5)

            # A matching number alone is not proof; neither stale generation nor old client counts.
            for label, generation, expected in (
                    ('prior generation', self.hub.started_at - 1, 6),
                    ('missing generation', False, 7),
                    ('current generation', None, 7)):
                with self.subTest(receipt=label):
                    completed.clear()
                    self.hub.output(SavedBubble('Test', {'content': f'{label}', 'message_id': label}))
                    current = self.hub.last_event_id
                    poll(port, current, f'chat:{current}', binding, generation=generation)
                    self.assertTrue(completed.wait(3))
                    self.assertEqual(send.call_count, expected)


    def test_screen_pop_keeps_probe_failure_distinct_from_locked(self):
        from veil.windows.screen_pop import screen_state
        from veil.windows.windows_desktop import (
            InputDesktopLocked,
            WindowsDesktopBackend,
        )

        for error, reason in [(RuntimeError('probe failed'), 'probe_failed'),
                              (InputDesktopLocked('secure desktop'), 'locked')]:
            with (patch('veil.windows.screen_pop.os.name', 'nt'),
                  patch.object(WindowsDesktopBackend, '_check_default_desktop', side_effect=error)):
                self.assertEqual(screen_state(), (False, False, reason))
                self.hub.screen_pop.requests = {'pending': {
                    'created': time.monotonic(), 'total': None, 'failure': None,
                }}
                self.assertEqual(self.hub.screen_pop.pending(), [])
                self.assertEqual(self.hub.screen_pop.requests['pending']['failure'], reason)
                self.hub.screen_pop.requests['pending']['created'] -= 61
                self.assertEqual(self.hub.screen_pop.pending(), [])
                self.assertFalse(self.hub.screen_pop.requests)

    def test_locked_desktop_screen_pop_can_send_phone_without_claiming_windows_display(self):
        from tests.test_phone_push import subscription
        from veil.autonomy import phone_push

        chat = Chat(self.cfg, self.store, Budget(self.store), self.model, output=self.hub.output)
        self.hub.chat = chat
        from veil.tools.tools_agent import invoke_screen_pop
        self.cfg.screen_pop = {'enabled': True}
        phone_push.web_push_settings(self.store.root, self.cfg.id, {'subscription': subscription()})
        with patch('veil.tools.tools_agent.screen_state', return_value=(False, False, 'locked')), \
                patch.object(phone_push, '_send_web', return_value=201) as send:
            for style in ('popup', 'danmaku'):
                result, state, _ = invoke_screen_pop(self.cfg, {'text': 'A private fixture', 'style': style},
                                                            handler=self.hub.request_screen_pop)
                self.assertEqual(state, '成功')
                self.assertIn('Nothing was displayed on Windows', result)
            self.assertEqual([c.args[1] for c in send.call_args_list], ['popup', 'danmaku'])
            self.assertFalse(self.hub.screen_pop.requests)
            self.assertEqual(len([e for e in self.hub.events if 'A private fixture' in e.get('text', '')]), 2)

    def _phone_gateway(self, folder, token):
        from veil.server.local_http import save_endpoint
        from veil.server.mobile_gateway import create_server
        save_endpoint(Path(folder) / 'web_service.json', self.port, TOKEN,
                      self.server.gateway_token, role_id='test')
        server = create_server('127.0.0.1', 0, '127.0.0.0/24', folder, token, 'test')
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 5)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def _phone_send(self, port, token, text, request_id, *, device=None, media=None):
        from http.client import HTTPConnection
        headers = {'X-Token': token, 'Content-Type': 'application/json'}
        if device is not None:
            headers['X-Veil-Gateway'] = device
        connection = HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            body = {'text': text, 'request_id': request_id}
            if media:
                body['media'] = {'id': media['id']}
            connection.request('POST', '/api/send', json.dumps(body), headers)
            with connection.getresponse() as response:
                return response.status
        finally:
            connection.close()

    def test_phone_screen_share_requires_one_live_request_and_explicit_picture(self):
        from PIL import Image

        from veil.phone_activity import activity
        from veil.tools.pending_approvals import request_screen_share
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self._attach_chat(chat)
        phone_token = 'phone-' * 5
        phone_port = self._phone_gateway(self.store.root, phone_token)
        key = activity(self.store.root / 'test', 'pair', device=phone_token)['key']
        path = '/api/mobile/screen-share'

        def share(body=None, token=key):
            req = urllib.request.Request(f'http://127.0.0.1:{phone_port}{path}',
                headers={'X-Token': token, 'Content-Type': 'application/json'},
                data=json.dumps(body).encode() if body is not None else None)
            try:
                with urllib.request.urlopen(req, timeout=5) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as error:
                return error.code, json.load(error)

        image = BytesIO()
        Image.new('RGB', (24, 24), 'blue').save(image, 'JPEG')
        picture = base64.encodebytes(image.getvalue()).decode()
        self.assertEqual(share(token=phone_token)[0], 403)
        self.assertEqual(share()[1]['request_id'], '')
        self.assertEqual(share({'request_id': 'none', 'data': picture})[0], 409)
        self.assertEqual(request_screen_share(chat, {'reason': 'No subscription'})[1], '被拒绝')
        self.assertFalse(chat.pending_approvals.screen_share_request())
        self.enterContext(patch('veil.autonomy.phone_push.has_subscription', return_value=True))
        with patch('veil.server.settings_notices.phone_push.notify') as notify:
            self.assertEqual(request_screen_share(chat, {'reason': 'How are you?'})[1], '成功')
        self.assertIn('想查看你的手机屏幕', notify.call_args.kwargs['body'])
        self.assertEqual(notify.call_args.args[1], 'screen_share')
        self.assertNotIn('approval', notify.call_args.kwargs)
        self.assertNotIn('view', notify.call_args.kwargs)
        request_id = share()[1]['request_id']
        self.assertTrue(request_id)
        request_screen_share(chat, {'reason': 'Again'})
        self.assertEqual(share()[1]['request_id'], request_id)
        self.assertEqual(self.call('/api/pending-approvals', {'id': request_id, 'decision': 'approved'})[0], 400)
        self.assertEqual(share({'request_id': 'wrong', 'data': picture})[0], 409)
        self.assertEqual(share({'request_id': request_id, 'data': 'invalid'})[0], 400)
        self.assertIsNone(self.hub._saved_user_row('phone-screen-' + request_id))
        self.assertEqual(share({'request_id': request_id, 'data': picture})[0], 200)
        row = next(r for r in self.store.read_incremental('test/incoming-submissions.jsonl')
                   if r.get('message_id') == 'phone-screen-' + request_id and r.get('state') == 'received')
        self.assertEqual(row['source'], 'phone')
        self.assertTrue(row['media']['id'])
        self.assertEqual(chat.pending_approvals.list()['items'][0]['status'], 'approved')
        self.assertEqual(chat.pending_approvals.list()['items'][0]['uses_left'], 0)
        self.assertEqual(share({'request_id': request_id, 'data': picture})[0], 409)
        request_screen_share(chat, {'reason': 'Another request'})
        request_id = share()[1]['request_id']
        self.assertEqual(self.call('/api/pending-approvals', {'id': request_id, 'decision': 'denied'})[0], 200)
        self.assertEqual(share({'request_id': request_id, 'data': picture})[0], 409)
        activity(self.store.root / 'test', 'pair', device=phone_token)
        self.assertEqual(share()[0], 403)
        self.model.assert_not_called()
        self.assertFalse(any(str(event.get('message_id', '')).startswith('approval:') for event in self.hub.events))
        self.assertFalse(chat.pending_approvals.timeline(''))
        self.assertEqual(chat.pending_approvals.wake_offer(), ('', ()))
        self.assertEqual(self.hub.input_coordinator.queued_message_ids(), [row['message_id']])
        self.assertFalse(self.hub.input_coordinator.has_action('system_notice'))
        self._run_one_chat_input(chat)
        saved = self.hub._saved_user_row(row['message_id'])
        self.assertEqual(saved['media']['id'], row['media']['id'])
        sent_images = [part for call in self.model.call_args_list for msg in call.args[0]
                       if isinstance(msg.get('content'), list) for part in msg['content']
                       if part.get('type') == 'image_url']
        self.assertTrue(sent_images)

    def test_phone_and_computer_sources_reach_the_model_and_the_next_wake(self):
        from veil.autonomy.autonomy import AutonomyController
        from veil.autonomy.wake_context import presence_text
        cfg = replace(self.cfg, autonomy={'interval_minutes': 1, 'daily_max_runs': 2,
                                          'daily_budget_cny': Decimal('2'), 'threads': False})
        chat = Chat(cfg, self.store, Budget(self.store), self.model)
        self.hub.chat = chat
        self.assertEqual(self.call('/api/send', {'text': 'from the computer',
                                                 'request_id': 'desktop-1'},
                                   origin=f'http://127.0.0.1:{self.port}', voice_wake=True)[0], 200)
        phone_token = 'phone-' * 5
        with tempfile.TemporaryDirectory() as folder:
            phone_port = self._phone_gateway(folder, phone_token)
            # The client header is ignored: only the gateway's own trusted entry marks the phone.
            self.assertEqual(self._phone_send(phone_port, phone_token, 'from the phone', 'phone-1',
                                              device='desktop'), 200)
        # Interleaved arrivals become one turn, and each message keeps its own entry.
        batch = self.hub._chat_batch(self.hub.input_coordinator.take())
        expected = [('from the computer', 'desktop'), ('from the phone', 'phone')]

        def contents(rows):
            return [(row['content'], row.get('source')) for row in rows]

        self.assertEqual(contents(batch.user_events), expected)
        chat.send(str(batch), user_events=batch.user_events)
        sent = next(m['content'] for m in self.model.call_args.args[0] if m['role'] == 'user')
        self.assertEqual(timeline_texts(sent), [f'[from {source}] {content}' for content, source in expected])
        rows = [row for row in self.store.read('test/chat.jsonl') if row['role'] == 'user']
        self.assertEqual(contents(rows), expected)
        reopened = Chat(cfg, self.store, Budget(self.store), self.model)
        self.assertEqual(contents(r for r in reopened.history_events if r.get('role') == 'user'), expected)
        # The next autonomous wake reuses that same record plus the computer facts.
        clock = SimpleNamespace(observed_idle_seconds=lambda: 47 * 60.0)
        controller = AutonomyController(reopened, self.hub)
        controller.glance = SimpleNamespace(_input_clock=clock)
        controller._desktop_lock_probe = lambda: 'desktop unlocked'
        self.hub.activity.set(True)
        self.model.reset_mock()
        controller.run()
        self.assertTrue(self.model.called, controller.rows[-1]['result_reason'])
        wake_request = self.model.call_args.args[0]
        wake = str(wake_request)
        self.assertIn('[from desktop] from the computer', wake)
        self.assertIn('[from phone] from the phone', wake)
        self.assertIn('last chat message from phone', wake)
        self.assertIn('last computer keyboard/mouse input', wake)
        self.assertIn('desktop unlocked', wake)
        with tempfile.TemporaryDirectory() as folder:
            phone_port = self._phone_gateway(folder, phone_token)
            photo = self.hub.media.save_media('image/png', b'\x89PNG\r\n\x1a\nfictional')
            self.hub.background_state.begin()
            self.assertEqual(self._phone_send(phone_port, phone_token, '[图片]', 'phone-steer',
                                              media=photo), 200)
        steer = self.hub.claim_steer(wait=False)
        self.assertIsNotNone(steer)
        self.hub.chat = reopened
        from veil.chat.request_context import accept_steer
        incoming, events = accept_steer(reopened, steer, 'current-autonomy')
        self.assertEqual(self.hub.input_coordinator.queued_message_ids(), ['phone-steer'])
        self.assertFalse(any(r.get('message_id') == 'phone-steer' for r in self.store.read(chat.path)))
        processing.commit_steer(reopened, events, 'current-autonomy', steer.complete, read_ids=('phone-steer',))
        self.assertTrue(self.hub.input_coordinator.is_empty())
        parts = incoming['content']
        self.assertEqual([part['text'] for part in parts if part['type'] == 'text'],
                         ['[from phone] [图片]'])
        last = self.store.read('test/chat.jsonl')[-1]
        self.assertEqual((last['request_id'], last['content'], last['source']),
                         ('current-autonomy', '[图片]', 'phone'))
        self.assertEqual(self._phone_send(self.port, TOKEN, 'unknown entrance', 'unknown-source'), 200)
        unknown = self.hub.input_coordinator.take()
        self.assertIsNone(unknown.source)
        index = next(i for i, row in enumerate(self.store.read('test/chat.jsonl'))
                     if row.get('message_id') == 'phone-steer')
        self.store.update_record('test/chat.jsonl', index, {'content': '[Message recalled]', 'recalled': True})
        # A recalled last message is not Lan's last message for the wake fact.
        index = next(i for i, row in enumerate(self.store.read('test/chat.jsonl'))
                     if row.get('message_id') == rows[-1]['message_id'])
        self.store.update_record('test/chat.jsonl', index,
                                 {'content': '[Message recalled]', 'recalled': True})
        presence = presence_text(controller, self.store.read('test/chat.jsonl'),
                                 datetime.now().astimezone())
        self.assertIn('last chat message from desktop', presence)

    def test_restart_keeps_the_source_of_a_phone_message_not_yet_processed(self):
        from veil.autonomy.wake_context import presence_text
        chat = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.hub.chat = chat
        phone_token = 'phone-' * 5
        voice = self.hub.media.save_voice('audio/webm', b'\x1a\x45\xdf\xa3fictional voice', duration=2)
        self.hub.media.record_voice_result(voice['id'], 'a voice message', None)
        with tempfile.TemporaryDirectory() as folder:
            phone_port = self._phone_gateway(folder, phone_token)
            self.assertEqual(self._phone_send(phone_port, phone_token, 'still queued',
                                              'phone-restart'), 200)
            self.assertEqual(self._phone_send(phone_port, phone_token, 'a voice message',
                                              'voice-restart', media=voice), 200)
        self.hub = self._restart_hub()
        self.assertIn('phone-restart', self.hub.input_coordinator.submissions)
        self.assertTrue(any(e.get('text') == 'still queued' for e in self.hub.events))
        self._run_one_chat_input(self.hub.chat)
        sent = str(self.model.call_args.args[0])
        self.assertIn('[from phone] still queued', sent)
        self.assertIn('[from phone] [voice message, 2s] a voice message', sent)
        rows = self.store.read('test/chat.jsonl')
        self.assertEqual([(row['message_id'], row['source']) for row in rows if row.get('role') == 'user'],
                         [('phone-restart', 'phone'), ('voice-restart', 'phone')])
        # An older record without a known entry must stay empty, not default to the computer.
        raw = {'role': 'user', 'content': 'an old message', 'time': datetime.now().astimezone().isoformat()}
        presence = presence_text(SimpleNamespace(glance=None, _desktop_lock_probe=lambda: ''),
                                 [raw], datetime.now().astimezone())
        self.assertNotIn('last chat message from', presence)

    def test_unknown_get_and_percent_encoded_post_return_404_and_listener_timeouts(self):
        import asyncio
        import os
        import socket
        import ssl
        import threading
        import time
        from http.client import HTTPConnection
        from types import SimpleNamespace
        from unittest.mock import patch

        from veil.server import http_transport, local_http

        # Unauthenticated GET to unknown path returns 404 (not 403).
        conn = HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('GET', '/api/no-such-route')
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 404)

            # A separately sent body must not lose the 404 to an early socket close on Windows.
            conn.putrequest('POST', '/api/no-such%2Froute')
            conn.putheader('X-Token', self.server.token)
            conn.putheader('Connection', 'close')
            conn.putheader('Content-Length', '8')
            conn.putheader('Content-Type', 'application/json')
            conn.endheaders()
            time.sleep(0.02)
            conn.send(b'not-json')
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 404)
        finally:
            conn.close()

        # Listener survives early shutdown() before serve_forever runs.
        early = http_transport.Listener(('127.0.0.1', 0), local_http.LocalRequestHandler)
        try:
            self.assertEqual(bool(early.socket.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR)),
                             os.name != 'nt')
            early.shutdown()
            t = threading.Thread(target=early.serve_forever, daemon=True)
            t.start()
            t.join(timeout=2)
            self.assertFalse(t.is_alive())
        finally:
            early.server_close()

        # Slow HTTP headers (Slowloris) are closed by _TimedH11Protocol timeout.
        with patch.object(http_transport, 'REQUEST_TIMEOUT', 0.25):
            slow = http_transport.Listener(('127.0.0.1', 0), local_http.LocalRequestHandler)
            slow.token = 'tok'
            slow.gateway_token = None
            slow.hub = self.hub
            st = threading.Thread(target=slow.serve_forever, daemon=True)
            st.start()
            try:
                with socket.create_connection(slow.server_address, timeout=2) as sock:
                    sock.sendall(b'GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n')
                    t0 = time.monotonic()
                    sock.settimeout(2)
                    data = sock.recv(1024)
                    self.assertEqual(data, b'')
                    self.assertLess(time.monotonic() - t0, 1.5)
            finally:
                slow.shutdown()
                slow.server_close()

        # _Server forwards ssl_handshake_timeout=15 to loop.create_server when TLS is enabled.
        captured = {}

        async def check_tls_timeout():
            cfg = SimpleNamespace(ssl=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER))
            srv = http_transport._Server.__new__(http_transport._Server)
            srv.config = cfg
            loop = asyncio.get_running_loop()
            orig = loop.create_server

            async def fake_create(*_a, **kw):
                captured.update(kw)
                return None

            with patch.object(http_transport.uvicorn.Server, 'startup',
                              new=lambda _self, _s=None: loop.create_server(None, ssl=cfg.ssl)):
                with patch.object(loop, 'create_server', side_effect=fake_create):
                    await srv.startup()

        asyncio.run(check_tls_timeout())
        self.assertEqual(captured.get('ssl_handshake_timeout'), http_transport.REQUEST_TIMEOUT)


class StartupErrorTests(unittest.TestCase):
    def test_service_environment_refreshes_stale_windows_path(self):
        from veil.server import web_launcher

        class RegistryKey:
            def __init__(self, path):
                self.path = path

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        values = {
            ('machine', r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment'):
                r'C:\Windows\System32;E:\Program Files',
            ('user', r'Environment'): r'C:\Users\test\AppData\Roaming\npm',
        }
        registry = SimpleNamespace(
            HKEY_LOCAL_MACHINE='machine', HKEY_CURRENT_USER='user',
            OpenKey=lambda hive, subkey: RegistryKey(values[(hive, subkey)]),
            QueryValueEx=lambda key, name: (key.path, 1),
        )
        with patch.dict(sys.modules, {'winreg': registry}):
            result = web_launcher._service_environment(
                {'PATH': r'C:\stale;E:\Program Files'}, platform_name='nt')

        self.assertEqual(result['PATH'],
                         r'C:\Windows\System32;E:\Program Files;C:\Users\test\AppData\Roaming\npm;C:\stale')

    def test_launcher_waits_until_chat_loop_is_ready(self):
        from veil.server import web_launcher
        with tempfile.TemporaryDirectory() as tmp:
            hub = Hub('Test', ActivityState(Path(tmp) / 'state.json'))
            port = free_port()
            server = start_server(hub, TOKEN, port)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            endpoint = Path(tmp) / 'web_service.json'
            endpoint.write_text(json.dumps({'port': port, 'token': TOKEN}), encoding='utf-8')
            with patch.object(web_launcher, 'ENDPOINT', endpoint):
                self.assertIsNone(web_launcher.read_endpoint(require_ready=True))
                self.assertIsNotNone(web_launcher.read_endpoint())
                waiter = threading.Thread(target=lambda: self.assertRaises(EOFError, hub.input_fn))
                waiter.start()
                self.assertTrue(self.wait_for(lambda: hub.snapshot(0)['ready']))
                self.assertIsNotNone(web_launcher.read_endpoint(require_ready=True))
                hub.stop()
                waiter.join(5)

    def test_explicit_role_launcher_requires_authenticated_matching_health(self):
        from io import BytesIO

        from veil.server import web_launcher

        with tempfile.TemporaryDirectory() as tmp:
            endpoint = Path(tmp) / 'web_service.json'
            endpoint.write_text(json.dumps({'port': 12345, 'token': TOKEN, 'role_id': 'nova'}), encoding='utf-8')
            def health(role):
                return BytesIO(json.dumps({'ready': True, 'stopped': False, 'role_id': role}).encode())
            with patch.object(web_launcher, 'ENDPOINT', endpoint), patch.object(web_launcher, 'urlopen', side_effect=lambda *a, **k: health('ghost')):
                with self.assertRaisesRegex(UserError, '当前|电脑正在运行其他角色'):
                    web_launcher.read_endpoint(require_ready=True, character='nova')
                self.assertIsNotNone(web_launcher.read_endpoint(require_ready=True, character='ghost'))
            with patch.object(web_launcher, 'ENDPOINT', endpoint), patch.object(web_launcher, 'urlopen', side_effect=lambda *a, **k: health('nova')):
                self.assertIsNotNone(web_launcher.read_endpoint(require_ready=True, character='nova'))

    def test_launcher_does_not_fall_back_when_health_endpoint_is_missing(self):
        from veil.server import web_launcher

        with tempfile.TemporaryDirectory() as tmp:
            endpoint = Path(tmp) / 'web_service.json'
            endpoint.write_text(json.dumps({'port': 12345, 'token': TOKEN}), encoding='utf-8')
            missing = urllib.error.HTTPError('http://127.0.0.1:12345/api/health', 404, 'not found', {}, None)
            with patch.object(web_launcher, 'ENDPOINT', endpoint), \
                 patch.object(web_launcher, 'urlopen', side_effect=missing) as request:
                self.assertIsNone(web_launcher.read_endpoint(require_ready=True))
                request.assert_called_once()
                self.assertTrue(request.call_args.args[0].full_url.endswith('/api/health'))

    def wait_for(self, condition):
        import time
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.05)
        return False

    def test_detached_service_leaves_startup_reason_for_launcher(self):
        from veil.server import web_agent, web_launcher
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(web_agent, 'ROOT', root):
                self.assertEqual(web_agent.main(['--character', 'missing']), 1)
            error = root / 'data' / 'web_service_error.txt'
            self.assertTrue(error.read_text(encoding='utf-8').strip())
            with patch.object(web_launcher, 'STARTUP_ERROR', error):
                message = web_launcher.startup_error()
            self.assertIn(error.read_text(encoding='utf-8').strip(), message)
            self.assertTrue(message.startswith(web_launcher.FAILED))
            with patch('veil.system.diagnostics.redact_text', side_effect=ValueError('private detail')), self.assertLogs(web_agent.logger) as warning:
                web_agent.save_crash_traceback(root / 'trace.txt', 'private detail')
            self.assertIn('ValueError', warning.output[0])
            self.assertNotIn('private detail', warning.output[0])
            self.assertFalse((root / 'trace.txt').exists())


if __name__ == '__main__':
    unittest.main()
