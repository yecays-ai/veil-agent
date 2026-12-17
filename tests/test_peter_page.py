
from veil.persona import persona_versions
import json
import tempfile
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

from veil.core.veil_agent import Budget, Chat, Store, UserError, load_character
from veil.server.mobile_gateway import create_server
from veil.server.web_agent import Hub, make_handler

import test_mobile_lan as phone_test


CONFIG = '''name = "Test"
provider = "fake"
persona = "persona/test.md"
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[profile]
file = "learned-context.json"
learned = true
legacy_file = "about-lan.md"
max_bytes = 4000
[user_persona]
file = "lan.md"
max_bytes = 4000
'''


class PeterPageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('Old persona', encoding='utf-8')
        (self.root / 'persona' / 'lan.md').write_text('Lan is a designer.', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text(CONFIG, encoding='utf-8')
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        (self.root / 'data' / 'test').mkdir(parents=True, exist_ok=True)
        (self.root / 'data' / 'test' / 'about-lan.md').write_text('Lan likes blue.\n', encoding='utf-8')
        chat = Chat(cfg, store, Budget(store), Mock(return_value=('ok', 1, 1, 0)), output=lambda _: None)
        self.hub = Hub.__new__(Hub)
        self.hub.chat = chat

    def test_page_data_and_edits(self):
        data = persona_versions.peter_page(self.hub.chat)
        self.assertEqual(data['persona']['text'], 'Old persona')
        self.assertEqual(data['user_persona']['text'], 'Lan is a designer.')
        self.assertEqual(data['learned']['sections']['facts']['text'], 'Lan likes blue.\n')
        saved = persona_versions.save_peter_page(self.hub.chat, {'action': 'save_learned', 'section': 'growth',
                                               'text': 'Repair first, explain later.'})
        self.assertIn('Repair first', saved['learned']['sections']['growth']['text'])
        saved = persona_versions.save_peter_page(self.hub.chat, {'action': 'save_persona', 'text': 'New persona'})
        self.assertEqual(saved['persona']['text'], 'New persona')
        self.assertEqual(self.hub.chat.cfg.persona, 'New persona')
        saved = persona_versions.save_peter_page(self.hub.chat, {'action': 'save_user_persona', 'text': 'Lan is a painter.'})
        self.assertEqual(saved['user_persona']['text'], 'Lan is a painter.')

    def test_phone_profile_edit_is_visible_on_desktop_and_can_restore(self):
        handler = make_handler(self.hub, phone_test.LOCAL_KEY)
        request = phone_test.MobileLanTest().request
        with phone_test.serve(ThreadingHTTPServer(('127.0.0.1', 0), handler)) as desktop:
            data = self.root / 'data'
            (data / 'web_service.json').write_text(
                json.dumps({'port': desktop, 'token': phone_test.LOCAL_KEY}), encoding='utf8')
            server = create_server('127.0.0.1', 0, '127.0.0.0/24', data, phone_test.KEY, 'test')
            with phone_test.serve(server) as phone:
                path = '/api/peter-page'
                status, _, raw = request(phone, path, {'action': 'load'})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(raw)['persona']['text'], 'Old persona')
                status, _, raw = request(phone, path, {'action': 'save_persona', 'text': 'Edited on phone'})
                self.assertEqual(status, 200)
                self.assertEqual(self.hub.chat.cfg.persona, 'Edited on phone')
                self.assertEqual((self.root / 'persona' / 'test.md').read_text(
                    encoding='utf8').strip(), 'Edited on phone')
                status, _, raw = request(desktop, path, key=phone_test.LOCAL_KEY)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(raw)['persona']['text'], 'Edited on phone')
                versions = json.loads(raw)['persona']['versions']
                version = next(row['name'] for row in versions
                               if (self.root / 'persona' / 'versions' / row['name']).read_text(
                                   encoding='utf8').strip() == 'Old persona')
                status, _, raw = request(phone, path, {
                    'action': 'restore', 'section': 'persona', 'version': version,
                })
                self.assertEqual(status, 200)
                self.assertEqual(self.hub.chat.cfg.persona, 'Old persona')

    def test_over_budget_and_empty_persona_are_rejected(self):
        with self.assertRaises(UserError):
            persona_versions.save_peter_page(self.hub.chat, {'action': 'save_learned', 'section': 'facts', 'text': 'x' * 5000})
        with self.assertRaises(UserError):
            persona_versions.save_peter_page(self.hub.chat, {'action': 'save_persona', 'text': '   '})

    def test_restore_persona_version(self):
        persona_versions.save_peter_page(self.hub.chat, {'action': 'save_persona', 'text': 'Second persona'})
        data = persona_versions.peter_page(self.hub.chat)
        version = data['persona']['versions'][0]['name']
        restored = persona_versions.save_peter_page(self.hub.chat, {'action': 'restore', 'section': 'persona', 'version': version})
        self.assertIn(restored['persona']['text'], ('Old persona', 'Second persona'))
