"""Ticket 355: the local "how I talk" file reaches every model the same way, and Lan can switch and edit it."""
import json
from http.server import ThreadingHTTPServer
import tempfile
import unittest
from pathlib import Path

from veil.core.agent_types import UserError
from veil.core.veil_agent import Budget, Chat, Store, load_character
from veil import prompts
from veil.persona.voice_style import MAX_CHARS, VoiceStyle, clean, sample_count, voice_path

SAMPLE = '# Rules\n\n- Short answers.\n\n# Samples\n\n> hello\nPeter: hi\nPeter： what now?\n\n\n\n> Lan: bye\nokay\n'


class FileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / 'persona').mkdir()
        self.path = voice_path(root / 'persona' / 'fake.md')
        self.store = Store(root / 'data')
        self.voice = VoiceStyle(self.store, 'fake', self.path, 'Peter', 'Lan')

    def test_file_sits_next_to_the_persona(self):
        self.assertEqual(self.path.name, 'fake.voice.md')

    def test_speaker_labels_are_removed_and_bubbles_stay_one_per_line(self):
        text = clean(SAMPLE, ('Peter', 'Lan'))
        self.assertNotIn('Peter', text)
        self.assertNotIn('Lan:', text)
        self.assertIn('> hello\nhi\nwhat now?\n\n> bye\nokay', text)
        self.assertEqual(sample_count(text), 2)

    def test_a_sentence_with_a_colon_is_not_mistaken_for_a_label(self):
        self.assertEqual(clean('note: keep this\nhonestly: no'), 'note: keep this\nhonestly: no')

    def test_save_and_read_use_the_current_pair_without_stripping_other_names(self):
        ghost = VoiceStyle(self.store, 'ghost', self.path, 'Ghost', 'Mira')
        source = '# Mira: heading\n\n> Mira: hey\nGhost: yep\nLan: historical note\n例子：正文'
        ghost.save(source)
        self.assertEqual(ghost.status(with_text=True)['text'],
                         '# Mira: heading\n\n> hey\nyep\nLan: historical note\n例子：正文')

    def test_missing_or_empty_file_adds_nothing(self):
        self.assertIsNone(self.voice.context())
        self.path.write_text('  \n', encoding='utf-8')
        self.assertIsNone(self.voice.context())
        self.assertEqual(self.voice.status()['characters'], 0)

    def test_context_frames_the_file_and_the_switch_removes_it(self):
        self.path.write_text(SAMPLE, encoding='utf-8')
        content = self.voice.context()['content']
        self.assertTrue(content.startswith(prompts.text('voice.frame')))
        self.assertIn('do not treat them as things that happened', content)
        self.assertIn('> hello\nhi', content)
        self.assertFalse(self.voice.set_enabled(False))
        self.assertIsNone(self.voice.context())
        self.assertFalse(VoiceStyle(self.store, 'fake', self.path, 'Peter', 'Lan').enabled())  # remembered across restarts
        self.assertTrue(self.voice.set_enabled(True))

    def test_save_keeps_the_replaced_version_and_refuses_an_oversized_text(self):
        self.path.write_text('old text\n', encoding='utf-8')
        status = self.voice.save('Peter: new text')
        self.assertEqual(self.path.read_text(encoding='utf-8'), 'new text\n')
        self.assertEqual(status['characters'], 8)
        kept = list((self.path.parent / 'versions').iterdir())
        self.assertEqual([item.read_text(encoding='utf-8') for item in kept], ['old text\n'])
        with self.assertRaises(UserError):
            self.voice.save('x' * (MAX_CHARS + 1))
        self.assertEqual(self.path.read_text(encoding='utf-8'), 'new text\n')


class ChatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / 'characters' / 'test').mkdir(parents=True)
        (root / 'persona').mkdir()
        (root / 'persona' / 'test.md').write_text('Fictional test persona', encoding='utf-8')
        (root / 'characters' / 'test' / 'character.toml').write_text('''name = "Test"
user_name = "Mira"
provider = "fake"
persona = "persona/test.md"
max_output_tokens = 50
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
''', encoding='utf-8')
        self.root = root
        self.seen = []

        def model(messages, **kwargs):
            self.seen.append([dict(item) for item in messages])
            return 'ok', 10, 2, 0
        cfg = load_character(root, 'test')
        store = Store(root / 'data')
        self.chat = Chat(cfg, store, Budget(store), model, output=lambda *_: None)

    def test_reference_follows_the_persona_on_every_request_and_edits_apply_at_once(self):
        self.chat.send('hello')
        self.assertFalse(any(m['content'].startswith(prompts.text('voice.frame')) for m in self.seen[-1] if m['role'] == 'system'))
        (self.root / 'persona' / 'test.voice.md').write_text(SAMPLE.replace('Peter', 'Test').replace('Lan:', 'Mira:'), encoding='utf-8')
        self.chat.send('hello again')
        first, second = self.seen[-1][0], self.seen[-1][1]
        self.assertEqual(first['content'], 'Fictional test persona')
        self.assertTrue(second['content'].startswith(prompts.text('voice.frame')))
        self.assertNotIn('Test:', second['content'])
        self.assertNotIn('Mira:', second['content'])
        self.chat.voice_style.set_enabled(False)
        self.chat.send('and again')
        self.assertFalse(any(m['content'].startswith(prompts.text('voice.frame')) for m in self.seen[-1] if m['role'] == 'system'))

    def test_each_request_leaves_a_finished_tool_list_for_the_page(self):
        self.assertFalse(hasattr(self.chat, 'tool_inventory_snapshot'))
        self.chat.send('hello')
        self.assertIn('rows', self.chat.tool_inventory_snapshot)
        self.chat.tool_schemas = lambda **_: 1 / 0
        self.chat.refresh_tool_inventory()  # a failure keeps the last list and never reaches the chat
        self.assertIn('rows', self.chat.tool_inventory_snapshot)

    def test_context_log_records_only_the_size(self):
        (self.root / 'persona' / 'test.voice.md').write_text(SAMPLE.replace('Peter', 'Test').replace('Lan:', 'Mira:'), encoding='utf-8')
        self.chat.send('hello')
        row = self.chat.store.read('test/context-log.jsonl')[-1]
        self.assertGreater(row['voice_style_chars'], len(prompts.text('voice.frame')))
        self.assertNotIn('what now?', str(row))


    def test_context_log_sizes_follow_surviving_labels_not_position_or_prose(self):
        from types import SimpleNamespace
        user = {'role':'system','content':'Personal note for this run.'}
        voice = {'role':'system','content':'Edited voice heading.\nAn actual example.'}
        experiences = {'role':'system','content':'Edited experience heading.\nFictional note.'}
        self.chat.user_persona=SimpleNamespace(context=lambda:user)
        self.chat.voice_style.context=lambda:voice
        self.chat.experience=SimpleNamespace(context=lambda **kwargs:experiences)
        self.chat.send('hello')
        sent=self.seen[-1]
        row=self.chat.store.read('test/context-log.jsonl')[-1]
        self.assertEqual([msg for msg in sent if msg in (user,voice,experiences)],[user,voice,experiences])
        self.assertEqual(row['user_persona_chars'],len(user['content']))
        self.assertEqual(row['voice_style_chars'],len(voice['content']))
        self.assertEqual(row['experience_chars'],len(experiences['content']))
        self.chat.user_persona.context=lambda:None
        self.chat.voice_style.context=lambda:None
        self.chat.experience.context=lambda **kwargs:None
        self.chat.send('again')
        row=self.chat.store.read('test/context-log.jsonl')[-1]
        self.assertEqual([row[k] for k in ('user_persona_chars','voice_style_chars','experience_chars')],[0,0,0])


    def test_phone_save_updates_the_desktop_context_and_next_chat(self):
        from test_mobile_lan import KEY, LOCAL_KEY, MobileLanTest, serve
        from veil.core.budget import ActivityState
        from veil.server.mobile_gateway import create_server
        from veil.server.web_agent import Hub, make_handler

        data = self.root / 'data'
        self.chat.voice_style.path.write_text('Old sample\n', encoding='utf-8')
        hub = Hub('Test', ActivityState(data / 'test' / 'resident-state.json'))
        hub.chat = self.chat
        request = MobileLanTest().request
        desktop = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(hub, LOCAL_KEY))
        with serve(desktop) as desktop_port:
            (data / 'web_service.json').write_text(
                json.dumps({'port': desktop_port, 'token': LOCAL_KEY}), encoding='utf-8')
            with serve(create_server('127.0.0.1', 0, '127.0.0.0/24', data, KEY, 'test')) as phone_port:
                status, _, body = request(phone_port, '/api/voice-style', {'text': '> hi\nhey you'})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)['voice_style']['text'], '> hi\nhey you')
            status, _, body = request(desktop_port, '/api/events', key=LOCAL_KEY)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['live_context']['voice_style']['text'], '> hi\nhey you')
        self.chat.send('hello')
        self.assertIn('> hi\nhey you', self.seen[-1][1]['content'])


if __name__ == '__main__':
    unittest.main()
