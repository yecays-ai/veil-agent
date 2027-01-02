
import base64
import json
import os
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import test_mobile_lan as phone_test

from tests.chat_fixture import write_character
from veil.core.veil_agent import Budget, Chat, Store, UserError
from veil.persona import persona_versions
from veil.server.mobile_gateway import create_server
from veil.server.web_agent import Hub, create_local_server


class PeterPageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'lan.md').write_text('Lan is a designer.', encoding='utf-8')
        cfg = write_character(self.root, persona='Old persona',
                              config='[profile]\nfile = "learned-context.json"\n[user_persona]\nfile = "lan.md"\n')
        store = Store(self.root / 'data')
        (self.root / 'data' / 'test').mkdir(parents=True, exist_ok=True)
        chat = Chat(cfg, store, Budget(store), Mock(return_value=('ok', 1, 1, 0)), output=lambda _: None)
        self.hub = Hub.__new__(Hub)
        self.hub.chat = chat

    def test_page_data_and_edits(self):
        data = persona_versions.peter_page(self.hub.chat)
        self.assertEqual(data['persona']['text'], 'Old persona')
        self.assertEqual(data['user_persona']['text'], 'Lan is a designer.')
        self.assertNotIn('learned', data)
        self.assertFalse(self.hub.chat.profile.path.exists())
        saved = persona_versions.save_peter_page(self.hub.chat, {'action': 'save_learned', 'section': 'growth',
                                               'text': 'Repair first, explain later.'})
        self.assertEqual(saved, {'ok': True})
        self.assertIn('Repair first', self.hub.chat.profile.read()['growth']['text'])
        saved = persona_versions.save_peter_page(self.hub.chat, {'action': 'save_persona', 'text': 'New persona', 'previous_text': 'Old persona'})
        self.assertEqual(saved['persona']['text'], 'New persona')
        self.assertEqual(self.hub.chat.cfg.persona, 'New persona')
        saved = persona_versions.save_peter_page(self.hub.chat, {'action': 'save_user_persona', 'text': 'Lan is a painter.', 'previous_text': 'Lan is a designer.'})
        self.assertEqual(saved['user_persona']['text'], 'Lan is a painter.')

    def test_phone_profile_edit_is_visible_on_desktop_and_can_restore(self):
        request = phone_test.MobileLanTest().request
        with phone_test.serve(create_local_server(self.hub, phone_test.LOCAL_KEY, 0)) as desktop:
            data = self.root / 'data'
            (data / 'web_service.json').write_text(
                json.dumps({'port': desktop, 'token': phone_test.LOCAL_KEY, 'role_id': 'test'}), encoding='utf8')
            server = create_server('127.0.0.1', 0, '127.0.0.0/24', data, phone_test.KEY, 'test')
            with phone_test.serve(server) as phone:
                path = '/api/character-page'
                status, _, raw = request(phone, path, {'action': 'load'})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(raw)['persona']['text'], 'Old persona')
                status, _, raw = request(phone, path, {'action': 'save_persona', 'text': 'Edited on phone', 'previous_text': 'Old persona'})
                self.assertEqual(status, 200)
                self.assertEqual(self.hub.chat.cfg.persona, 'Edited on phone')
                self.assertEqual((self.root / 'persona' / 'test.md').read_text(
                    encoding='utf8').strip(), 'Edited on phone')
                status, _, raw = request(desktop, path, key=phone_test.LOCAL_KEY)
                self.assertEqual(status, 200)
                page = json.loads(raw)
                self.assertEqual(page['persona']['text'], 'Edited on phone')
                self.assertNotIn('learned', page)
                self.assertEqual(request(phone, '/api/peter-page', {'action': 'load'})[0], 404)
                status, _, raw = request(phone, path, {'action': 'save_user_persona', 'text': 'New user note', 'previous_text': 'Lan is a designer.'})
                self.assertEqual(status, 200)
                original = json.loads(raw)['user_persona']['versions'][0]['name']
                status, _, raw = request(desktop, path, {'action': 'restore', 'section': 'user_persona',
                                                         'version': original, 'previous_text': 'New user note'}, key=phone_test.LOCAL_KEY)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(raw)['user_persona']['text'], 'Lan is a designer.')
                versions = page['persona']['versions']
                version = next(row['name'] for row in versions
                               if (self.root / 'persona' / 'versions' / row['name']).read_text(
                                   encoding='utf8').strip() == 'Old persona')
                status, _, raw = request(phone, path, {
                    'action': 'restore', 'section': 'persona', 'version': version, 'previous_text': 'Edited on phone',
                })
                self.assertEqual(status, 200)
                self.assertEqual(self.hub.chat.cfg.persona, 'Old persona')

                for invalid in ({'action': 'save_response_directive', 'text': 42},
                                {'action': 'save_response_directive', 'text': 'x' * (persona_versions.DIRECTIVE_BYTES + 1)},
                                {'action': 'save_response_directive', 'text': 'x', 'role': 'other'}):
                    self.assertEqual(request(phone, path, {**invalid, 'previous_text': ''})[0], 400)
                self.assertEqual(request(phone, path, {'action': 'save_response_directive', 'text': 'x'}, key=None)[0], 403)

    def test_response_directive_is_role_specific_and_reaches_only_live_turns(self):
        from dataclasses import replace
        from types import SimpleNamespace

        from tests.chat_fixture import _model_script, _text_message, _tool_message

        base = self.hub.chat
        cfg = replace(base.cfg, tools={'enabled': True, 'max_steps': 6})
        cfg.models.save({'builtin_overrides': {'fake': {'max_input_tokens': 32000, 'requires_user_wake': True}}})

        text = 'Think independently. Choose your own tools.'
        self.assertEqual(persona_versions.save_peter_page(base, {'action': 'load_response_directive'}), {'text': '', 'max_bytes': persona_versions.DIRECTIVE_BYTES})
        persona_versions.save_peter_page(base, {'action': 'save_response_directive', 'text': text, 'previous_text': ''})
        other = SimpleNamespace(store=base.store, cfg=SimpleNamespace(id='another'))
        self.assertEqual(persona_versions.read_response_directive(other), '')
        original = base.cfg.persona
        with self.assertRaises(UserError):
            persona_versions.save_peter_page(base, {'action': 'save_response_directive', 'text': '中' * (persona_versions.DIRECTIVE_BYTES // 3 + 1), 'previous_text': text})
        with self.assertRaises(UserError):
            persona_versions.save_peter_page(base, {'action': 'save_response_directive', 'text': 'No', 'role': 'another', 'previous_text': text})
        self.assertEqual(persona_versions.read_response_directive(base), text)

        responses, captured = _model_script(
            _tool_message(('lookup', 'my_log', {'view': 'capabilities'})),
            _tool_message(('reply', 'bubble_up', {'text': 'A fictional reply', 'done': True})),
        )
        chat = Chat(cfg, base.store, base.budget, responses, output=lambda _: None)

        chat.send('A fictional user message')
        self.assertEqual(len(captured), 2)
        for payload, _ in captured:
            rows = [row for row in payload if text in str(row.get('content', ''))]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['role'], 'system')
        first = captured[0][0]
        self.assertIn(text, first[-2]['content'])
        self.assertEqual(first[-1]['role'], 'user')
        self.assertNotIn(text, str(chat.store.read(chat.path)))
        self.assertEqual(chat.cfg.persona, original)

        updated = 'Speak English. Follow your curiosity.'
        persona_versions.save_peter_page(base, {'action': 'save_response_directive', 'text': updated, 'previous_text': text})
        responses, captured = _model_script(
            _tool_message(('awake-lookup', 'my_log', {'view': 'capabilities'})),
            _text_message('An autonomous thought.'),
        )
        chat.model = responses
        with chat.background_turn('directive-wake'):
            chat.send('Fictional wake', autonomy=True, persist_user=False, system_event=True)
        self.assertEqual(len(captured), 2)
        for payload, _ in captured:
            self.assertEqual(sum(updated in str(row.get('content', '')) for row in payload), 1)
            self.assertNotIn(text, str(payload))
            self.assertEqual(sum(row['role'] == 'user' and 'VEIL runtime wake' in str(row['content']) for row in payload), 1)
        self.assertNotIn(updated, str(chat.store.read(chat.path)))
        responses, captured = _model_script(_text_message('A separate observation.'))
        chat.model = responses
        with chat.background_turn('directive-glance', glance_steps=1):
            chat.send('Fictional glance', autonomy=True, persist_user=False, system_event=True)
        self.assertEqual(len(captured), 1)
        self.assertNotIn(updated, str(captured[0][0]))

        persona_versions.save_peter_page(base, {'action': 'save_response_directive', 'text': '', 'previous_text': updated})
        reopened = Chat(cfg, base.store, base.budget, Mock(return_value=(_text_message('after reset'), 100, 20, 0)), output=lambda _: None)

        reopened.send('After reset')
        self.assertNotIn(updated, str(reopened.model.call_args.args[0]))
        self.assertNotIn('Response Directive (style and initiative', str(reopened.model.call_args.args[0]))

    def test_directive_edits_reach_next_tool_request_without_breaking_the_exchange(self):
        from dataclasses import replace

        from tests.chat_fixture import _text_message, _tool_message

        base = self.hub.chat
        cfg = replace(base.cfg, tools={'enabled': True, 'max_steps': 6})
        cfg.models.save({'builtin_overrides': {'fake': {'max_input_tokens': 32000}}})
        changes = ['', 'First directive.', 'New directive.', '']
        calls = []

        def model(messages, **_):
            step = len(calls)
            calls.append([m['content'] for m in messages if str(m.get('content')).startswith('Response Directive (')])
            if step:
                self.assertEqual([m['role'] for m in messages[-2:]], ['assistant', 'tool'])
            if step == len(changes) - 1:
                return _text_message('Done.'), 100, 20, 0
            persona_versions.save_peter_page(base, {'action': 'save_response_directive',
                'previous_text': changes[step], 'text': changes[step + 1]})
            return _tool_message((f'lookup-{step}', 'my_log', {'view': 'capabilities'})), 100, 20, 0

        chat = Chat(cfg, base.store, base.budget, model, output=lambda _: None)

        chat.send('One long conversation turn.')
        self.assertEqual([[item.splitlines()[-1] for item in rows] for rows in calls],
                         [[], ['First directive.'], ['New directive.'], []])

    def test_unreadable_directive_does_not_look_blank_in_editor(self):
        chat = self.hub.chat
        path = persona_versions.response_directive_path(chat)
        path.write_bytes(b'\xff\xfe')
        self.assertEqual(persona_versions.read_response_directive(chat), '')
        with self.assertRaises(UserError):
            persona_versions.save_peter_page(chat, {'action': 'load_response_directive'})
        with self.assertRaises(UserError):
            persona_versions.save_peter_page(chat, {'action': 'save_response_directive', 'previous_text': '', 'text': 'draft'})
        self.assertEqual(path.read_bytes(), b'\xff\xfe')

    def test_over_budget_and_empty_persona_are_rejected(self):
        with self.assertRaises(UserError):
            persona_versions.save_peter_page(self.hub.chat, {'action': 'save_learned', 'section': 'facts', 'text': 'x' * 5000})
        with self.assertRaises(UserError):
            persona_versions.save_peter_page(self.hub.chat, {'action': 'save_persona', 'text': '   ', 'previous_text': 'Old persona'})

    def test_phone_can_save_a_large_identity_reference(self):
        from PIL import Image

        request = phone_test.MobileLanTest().request
        with phone_test.serve(create_local_server(self.hub, phone_test.LOCAL_KEY, 0)) as desktop:
            data = self.root / 'data'
            (data / 'web_service.json').write_text(
                json.dumps({'port': desktop, 'token': phone_test.LOCAL_KEY, 'role_id': 'test'}), encoding='utf8')
            server = create_server('127.0.0.1', 0, '127.0.0.0/24', data, phone_test.KEY, 'test')
            with phone_test.serve(server) as phone:
                buffer = BytesIO()
                Image.frombytes('RGB', (400, 400), os.urandom(400 * 400 * 3)).save(buffer, format='PNG')
                raw = buffer.getvalue()
                self.assertGreater(len(raw), 250_000)
                status, _, body = request(phone, '/api/character-page', {
                    'action': 'save_identity_reference',
                    'description': 'short dark hair, warm eyes' * 25,
                    'image_data_uri': 'data:image/png;base64,' + base64.b64encode(raw).decode('ascii'),
                })
                self.assertEqual(status, 200)
                saved = json.loads(body)['identity_reference']
                self.assertTrue(saved['has_image'])
                self.assertEqual(saved['description'], 'short dark hair, warm eyes' * 25)

    def test_profile_text_saves_keep_the_old_json_bound(self):
        request = phone_test.MobileLanTest().request
        with phone_test.serve(create_local_server(self.hub, phone_test.LOCAL_KEY, 0)) as desktop:
            status, _, body = request(desktop, '/api/character-page', {
                'action': 'save_persona', 'text': 'x' * 210_000,
            }, key=phone_test.LOCAL_KEY)
            self.assertEqual(status, 400)
            self.assertIn('过大', json.loads(body)['error'])
            old = 'background ' * 10000
            (self.root / 'persona/test.background.md').write_text(old, encoding='utf-8')
            status, _, _ = request(desktop, '/api/character-page', {
                'action': 'save_background', 'text': old + 'updated', 'previous_text': old,
            }, key=phone_test.LOCAL_KEY)
            self.assertEqual(status, 200)
        self.assertEqual(self.hub.chat.cfg.persona, 'Old persona')

    def test_stale_page_edits_and_restores_return_409_and_external_persona_edit_syncs(self):
        request = phone_test.MobileLanTest().request
        with phone_test.serve(create_local_server(self.hub, phone_test.LOCAL_KEY, 0)) as desktop:
            path = '/api/character-page'
            # No legacy write path without a comparison baseline.
            self.assertEqual(request(desktop, path, {'action': 'save_persona', 'text': 'NO_BASE'}, key=phone_test.LOCAL_KEY)[0], 400)
            # Stale persona edit returns 409 and preserves newer text.
            self.assertEqual(request(desktop, path, {'action': 'save_persona', 'text': 'NEW_PERSONA', 'previous_text': 'Old persona'}, key=phone_test.LOCAL_KEY)[0], 200)
            self.assertEqual(request(desktop, path, {'action': 'save_persona', 'text': 'STALE_PERSONA', 'previous_text': 'Old persona'}, key=phone_test.LOCAL_KEY)[0], 409)
            self.assertEqual(self.hub.chat.cfg.persona, 'NEW_PERSONA')
            # Stale background and user_persona edits return 409.
            self.assertEqual(request(desktop, path, {'action': 'save_background', 'text': 'BG_NEW', 'previous_text': ''}, key=phone_test.LOCAL_KEY)[0], 200)
            self.assertEqual(request(desktop, path, {'action': 'save_background', 'text': 'BG_STALE', 'previous_text': ''}, key=phone_test.LOCAL_KEY)[0], 409)
            self.assertEqual(request(desktop, path, {'action': 'save_user_persona', 'text': 'U_NEW', 'previous_text': 'Lan is a designer.'}, key=phone_test.LOCAL_KEY)[0], 200)
            self.assertEqual(request(desktop, path, {'action': 'save_user_persona', 'text': 'U_STALE', 'previous_text': 'Lan is a designer.'}, key=phone_test.LOCAL_KEY)[0], 409)
            # Stale restore returns 409.
            page = persona_versions.peter_page(self.hub.chat)
            ver = page['persona']['versions'][0]['name']
            self.assertEqual(request(desktop, path, {'action': 'restore', 'section': 'persona', 'version': ver, 'previous_text': 'Old persona'}, key=phone_test.LOCAL_KEY)[0], 409)
            # External disk edit to persona syncs chat.cfg, live chat, and Dream without visiting peter_page first.
            (self.root / 'persona' / 'test.md').write_text('EXTERNAL_DISK_EDIT', encoding='utf-8')
            self.hub.chat.send('Check live persona')
            self.assertEqual(self.hub.chat.model.call_args.args[0][0]['content'], 'EXTERNAL_DISK_EDIT')
            self.assertEqual(self.hub.chat.cfg.persona, 'EXTERNAL_DISK_EDIT')
            self.assertEqual(persona_versions.peter_page(self.hub.chat)['persona']['text'], 'EXTERNAL_DISK_EDIT')
            (self.root / 'persona' / 'test.md').write_text('DREAM_EXTERNAL_EDIT', encoding='utf-8')
            dream_msgs = self.hub.chat.consolidation._build_messages(
                {'last_success_at': '', 'counts': {}, 'new_memories': [], 'autonomy_items': []}, 8000, 0.4, [], self.hub.chat.cfg.provider)
            self.assertEqual(dream_msgs[0]['content'], 'DREAM_EXTERNAL_EDIT')
            (self.root / 'persona' / 'test.md').unlink()
            with self.assertRaises(UserError):
                persona_versions.sync_persona(self.hub.chat.cfg)
