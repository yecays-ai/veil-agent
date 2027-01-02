"""Ticket 355: the local "how I talk" file reaches every model the same way, and Lan can switch and edit it."""
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tests.chat_fixture import write_character
from veil import prompts
from veil.core.agent_types import UserError
from veil.core.veil_agent import Budget, Chat, Store
from veil.persona.voice_style import (
    MAX_CHARS,
    VoiceStyle,
    clean,
    sample_count,
    voice_path,
)
from veil.system.request_snapshots import for_request

SAMPLE = '# Rules\n\n- Short answers.\n\n# Samples\n\n> hello\nPeter: hi\nPeter： what now?\n\n\n\n> Lan: bye\nokay\n'


class FileTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / 'persona').mkdir()
        self.path = voice_path(root / 'persona' / 'fake.md')
        self.store = Store(root / 'data')
        self.voice = VoiceStyle(self.store, 'fake', self.path, 'Peter', 'Lan')

    def test_speaker_labels_are_removed_and_bubbles_stay_one_per_line(self):
        text = clean(SAMPLE, ('Peter', 'Lan'))
        self.assertNotIn('Peter', text)
        self.assertNotIn('Lan:', text)
        self.assertIn('> hello\nhi\nwhat now?\n\n> bye\nokay', text)
        self.assertEqual(sample_count(text), 2)

    def test_save_and_read_use_the_current_pair_without_stripping_other_names(self):
        ghost = VoiceStyle(self.store, 'ghost', self.path, 'Ghost', 'Mira')
        source = '# Mira: heading\n\n> Mira: hey\nGhost: yep\nLan: historical note\n例子：正文'
        ghost.save(source, previous_text='')
        self.assertEqual(ghost.status(with_text=True)['text'],
                         '# Mira: heading\n\n> hey\nyep\nLan: historical note\n例子：正文')

    def test_save_keeps_the_replaced_version_and_refuses_an_oversized_text(self):
        self.path.write_text('old text\n', encoding='utf-8')
        status = self.voice.save('Peter: new text', previous_text='old text')
        self.assertEqual(self.path.read_text(encoding='utf-8'), 'new text\n')
        self.assertEqual(status['characters'], 8)
        kept = list((self.path.parent / 'versions').iterdir())
        self.assertEqual([item.read_text(encoding='utf-8') for item in kept], ['old text\n'])
        with self.assertRaises(UserError):
            self.voice.save('x' * (MAX_CHARS + 1), previous_text='new text')
        self.assertEqual(self.path.read_text(encoding='utf-8'), 'new text\n')


class ChatTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = root
        self.seen = []

        def model(messages, **kwargs):
            self.seen.append([dict(item) for item in messages])
            return 'ok', 10, 2, 0
        cfg = write_character(root, character='user_name = "Mira"')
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
        row = self.chat.store.read('test/context-log.jsonl')[-1]
        self.assertNotIn('voice_style_chars', row)
        self.assertNotIn('what now?', str(row))
        self.chat.voice_style.set_enabled(False)
        self.chat.send('and again')
        self.assertFalse(any(m['content'].startswith(prompts.text('voice.frame')) for m in self.seen[-1] if m['role'] == 'system'))


    def test_snapshot_sizes_follow_surviving_labels_not_position_or_prose(self):
        from types import SimpleNamespace
        user = {'role':'system','content':'Personal note for this run.'}
        voice = {'role':'system','content':'Edited voice heading.\nAn actual example.'}
        experiences = {'role':'system','content':'Edited experience heading.\nFictional note.'}
        self.chat.user_persona=SimpleNamespace(context=lambda:user, path=self.root / 'persona/test.user.md')
        self.chat.voice_style.context=lambda:voice
        self.chat.experience=SimpleNamespace(context=lambda **kwargs:experiences)
        self.chat.send('hello')
        sent=self.seen[-1]
        row=self.chat.store.read('test/context-log.jsonl')[-1]
        self.assertEqual([msg for msg in sent if msg in (user,voice,experiences)],[user,voice,experiences])
        sizes = for_request(self.chat.store.root, 'test', row['request_id'])['steps'][0]['module_chars']
        for label, message in (('identity.user', user), ('voice.frame', voice), ('memory.experience', experiences)):
            self.assertEqual(sizes[label], len(message['content']))
        self.chat.user_persona.context=lambda:None
        self.chat.voice_style.context=lambda:None
        self.chat.experience.context=lambda **kwargs:None
        self.chat.send('again')
        row=self.chat.store.read('test/context-log.jsonl')[-1]
        sizes = for_request(self.chat.store.root, 'test', row['request_id'])['steps'][0]['module_chars']
        self.assertTrue({'identity.user', 'voice.frame', 'memory.experience'}.isdisjoint(sizes))


    def test_phone_save_updates_the_desktop_context_and_next_chat(self):
        from test_mobile_lan import KEY, LOCAL_KEY, MobileLanTest, serve

        from veil.core.budget import ActivityState
        from veil.server.mobile_gateway import create_server
        from veil.server.web_agent import Hub, create_local_server

        data = self.root / 'data'
        self.chat.voice_style.path.write_text('Old sample\n', encoding='utf-8')
        hub = Hub('Test', ActivityState(data / 'test' / 'resident-state.json'))
        hub.chat = self.chat
        request = MobileLanTest().request
        desktop = create_local_server(hub, LOCAL_KEY, 0)
        with serve(desktop) as desktop_port:
            (data / 'web_service.json').write_text(
                json.dumps({'port': desktop_port, 'token': LOCAL_KEY, 'role_id': 'test'}), encoding='utf-8')
            with serve(create_server('127.0.0.1', 0, '127.0.0.0/24', data, KEY, 'test')) as phone_port:
                status, _, body = request(phone_port, '/api/voice-style', {'text': '> hi\nhey you', 'previous_text': 'Old sample'})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)['voice_style']['text'], '> hi\nhey you')
            status, _, body = request(desktop_port, '/api/events', key=LOCAL_KEY)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['live_context']['voice_style']['text'], '> hi\nhey you')
        self.chat.send('hello')
        self.assertIn('> hi\nhey you', self.seen[-1][1]['content'])

    def test_concurrent_voice_style_saves_return_one_200_and_one_409(self):
        from test_mobile_lan import LOCAL_KEY, MobileLanTest, serve

        from veil.core.budget import ActivityState
        from veil.server.web_agent import Hub, create_local_server

        data = self.root / 'data'
        self.chat.voice_style.path.write_text('Old sample\n', encoding='utf-8')
        hub = Hub('Test', ActivityState(data / 'test' / 'resident-state.json'))
        hub.chat = self.chat
        request = MobileLanTest().request
        with serve(create_local_server(hub, LOCAL_KEY, 0)) as port:
            status_bad, _, _ = request(port, '/api/voice-style', {'text': 'Bad', 'previous_text': None}, key=LOCAL_KEY)
            self.assertEqual(status_bad, 400)
            barrier = threading.Barrier(2)
            def post(new_text):
                barrier.wait(timeout=5)
                status, _, _ = request(port, '/api/voice-style',
                                       {'text': new_text, 'previous_text': 'Old sample'}, key=LOCAL_KEY)
                return status, new_text
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [f.result(timeout=5) for f in (pool.submit(post, '> hi\nfirst'), pool.submit(post, '> hi\nsecond'))]
            self.assertEqual(sorted(status for status, _ in results), [200, 409])
            winner = next(text for status, text in results if status == 200)
            self.assertEqual(self.chat.voice_style.text(), winner)


if __name__ == '__main__':
    unittest.main()
