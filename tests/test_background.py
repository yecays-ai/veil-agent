import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from veil.chat.turn import BackgroundContext
from veil.core.veil_agent import Budget, Character, Chat, Store
from veil.persona.background import (
    LIMITS,
    append_context_log,
    chunk_paragraph,
    select_background,
    split_background,
)

LIBRARY = '''Queens is home. Small apartment, broken radiator, rent that's always a little overdue.
Keywords: Queens, 皇后区, apartment

May raised me. Her wheatcakes are the best food in New York.
关键词：May、梅姨、wheatcakes

I make games nobody asked for. Find the Bug reshuffles every round.
Keywords: game, 小游戏

[常驻] Lately I'm obsessed with a desktop pet.

Tardigrades are tiny vacuum-proof bears and I love them.
'''


class SelectionTests(unittest.TestCase):
    def pick(self, current, recent=''):
        _, retrievable = split_background(LIBRARY)
        chosen, _ = select_background(retrievable, current, recent)
        return [(item['chunk']['paragraph'], item['via']) for item in chosen]

    def test_keyword_lines_are_removed_and_core_is_separate(self):
        core, retrievable = split_background(LIBRARY)
        self.assertEqual([item['text'] for item in core], ["Lately I'm obsessed with a desktop pet."])
        self.assertTrue(all('Keywords' not in item['text'] and '关键词' not in item['text'] for item in retrievable))
        self.assertEqual(retrievable[1]['keywords'], ['May', '梅姨', 'wheatcakes'])

    def test_matches_real_keywords_and_body_text_without_false_substrings(self):
        for current, recent, expected in (
            ("how's May doing?", '', [(2, 'keyword')]),
            ('her wheatcakes are great', '', [(2, 'keyword+text')]),
            ('this game looks fun', '', [(3, 'keyword')]),
            ('the gamer tag is weird', '', []),
            ('Maybe later', '', []),
            ('你想梅姨吗', '', [(2, 'keyword')]),
            ('is your radiator still broken?', '', [(1, 'text')]),
            ('I read about tardigrades today', '', [(5, 'text')]),
            ('ok', 'the radiator', []),
            ('ok', 'broken radiator again', [(1, 'text')]),
        ):
            with self.subTest(current=current, recent=recent):
                self.assertEqual(self.pick(current, recent), expected)
        self.assertEqual(select_background([{'index': 1, 'text': 'I may fix the roof.', 'keywords': []}], 'You may want to rest.', '')[0], [])

    def test_background_preserves_english_inflection_without_generic_matches(self):
        for passage, query, expected in (
            ('I taught biology at Columbia.', 'How did you teach?', True),
            ('I slept on a rooftop.', 'Did you sleep well?', True),
            ('Today I visited Queens.', 'How are you today?', False),
            ('I feel happy when I see birds.', 'Do you feel happy?', False),
        ):
            with self.subTest(query=query):
                _, rows = split_background(passage)
                self.assertEqual(bool(select_background(rows, query, '')[0]), expected)

    def test_matching_passages_share_the_character_budget(self):
        library = '\n\n'.join(f'Paragraph {i} about pizza.' for i in range(6))
        _, retrievable = split_background(library)
        chosen, _ = select_background(retrievable, 'pizza', '')
        self.assertEqual(len(chosen), 6)
        long = {'index': 1, 'text': ('A sentence about pizza. ' * 100).strip(), 'keywords': ['pizza']}
        chunks, skipped = chunk_paragraph(long)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk['text']) <= LIMITS['chunk'] for chunk in chunks))
        self.assertEqual(skipped, 0)
        chosen, _ = select_background([long], 'pizza', '')
        self.assertLessEqual(sum(len(item['chunk']['text']) for item in chosen), LIMITS['characters'])


class InjectionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(root / 'data')
        self.library = root / 'peter.background.md'
        self.library.write_text(LIBRARY, encoding='utf-8')
        provider = {'model': 'fake', 'max_input_tokens': 60000, 'input_cny_per_million': 2,
                    'output_cny_per_million': 8, 'cached_input_cny_per_million': 1}
        self.cfg = Character('fake', 'Example', 'fictional persona', 20, 1024, provider, 'fake',
                             background=str(self.library))
        self.budget = Budget(self.store, clock=lambda: '2026-10-25T09:00:00+08:00')
        self.sent = []

        def model(messages, **kwargs):
            self.sent.append([dict(m) for m in messages])
            return 'reply', 1000, 20, 800
        self.model = model

    def contents(self, request):
        return [m['content'] for m in request]

    def test_leaving_a_studio_does_not_invent_a_job_change(self):
        self.library.write_text('[core] A quiet studio.\n\nI resigned from my job.', encoding='utf-8')
        chat = Chat(self.cfg, self.store, self.budget, self.model)
        chat.send('他昨晚决定离开工作室，去吃夜宵。')
        self.assertIn('A quiet studio.', str(self.sent[-1]))
        self.assertNotIn('resigned', str(self.sent[-1]))
        self.library.write_text('I resigned from my job.\nKeywords: 辞职', encoding='utf-8')
        chat.send('还记得辞职那天吗？')
        self.assertIn('resigned', str(self.sent[-1]))

    def test_chat_uses_current_background_but_only_logs_metadata(self):
        memory = Mock()
        memory.context.return_value = [{'role': 'system', 'content': 'recalled: blue'}]
        memory.last_context_refs = ['m1']
        chat = Chat(self.cfg, self.store, self.budget, self.model, memory)
        path = 'fake/context-log.jsonl'
        chat.send('what should we name the cat')
        self.assertIn('desktop pet', str(self.sent[-1]))
        self.assertEqual(self.store.read(path)[-1]['background']['paragraphs'], [])
        chat.send('is your radiator still broken?')
        row = self.store.read(path)[-1]
        self.assertEqual(row['kind'], 'chat')
        self.assertEqual(row['memory_ids'], ['m1'])
        self.assertEqual(row['background']['paragraphs'], [{'n': 1, 'via': 'text', 'keywords': []}])
        self.assertEqual(row['background']['core'], [4])
        self.assertGreater(row['estimated_input_tokens'], 0)
        raw = (self.store.root / path).read_text(encoding='utf-8')
        self.assertNotIn('radiator', raw)
        self.assertNotIn('fictional persona', raw)

        chat.send("how's May doing?")
        request = self.contents(self.sent[-1])
        history_end = max(i for i, content in enumerate(request) if content.endswith('reply'))
        background = next(i for i, content in enumerate(request) if content.startswith('[background]'))
        self.assertLess(history_end, background)
        self.assertLess(background, request.index('recalled: blue'))
        self.assertIn('wheatcakes', request[background])
        self.assertIn('desktop pet', request[background])
        self.assertNotIn('关键词', request[background])

        self.library.write_text('May taught me to bake.\nKeywords: May', encoding='utf-8')
        chat.send("how's May doing?")
        self.assertIn('taught me to bake', str(self.sent[-1]))
        self.library.unlink()
        self.assertEqual(chat.send("how's May doing?"), 'reply')
        self.assertFalse(any(c.startswith('[background]') for c in self.contents(self.sent[-1])))

    def test_opening_memory_once_per_new_conversation_and_not_on_autonomy(self):
        memory = Mock()
        memory.last_context_refs = []
        memory.context.side_effect = lambda text, include_opening, recent=None, direct_only=False: ([
            {'role': 'system', 'content': 'OPENING_MEMORY'}] if include_opening else [])
        chat = Chat(self.cfg, self.store, self.budget, self.model, memory)
        chat.send('wake up', autonomy=True)
        self.assertEqual(self.store.read('fake/context-log.jsonl')[-1]['kind'], 'autonomy')
        self.assertNotIn('OPENING_MEMORY', self.contents(self.sent[-1]))
        chat.send('hello')
        self.assertIn('OPENING_MEMORY', self.contents(self.sent[-1]))
        chat.send('again')
        self.assertNotIn('OPENING_MEMORY', self.contents(self.sent[-1]))
        restarted = Chat(self.cfg, self.store, self.budget, self.model, memory)
        restarted.send('after restart')
        self.assertNotIn('OPENING_MEMORY', self.contents(self.sent[-1]))
        restarted.start_new_conversation()
        restarted.send('new conversation')
        self.assertIn('OPENING_MEMORY', self.contents(self.sent[-1]))
        memory.refresh_opening.assert_called_once()

    def test_old_channel_prefix_does_not_trigger_background_recall(self):
        self.library.write_text('Lan made a drawing.\nKeywords: Lan', encoding='utf-8')
        old = '[Lan sent this on QQ; she is away from the computer.]\nhello'
        self.store.append('fake/chat.jsonl', {'role': 'user', 'content': old,
                                            'time': '2026-10-25T08:30:00+08:00'})
        chat = Chat(self.cfg, self.store, self.budget, self.model)
        chat.send('hi')
        sent = self.contents(self.sent[-1])
        self.assertTrue(any(line.endswith('] hello') for line in sent))
        self.assertFalse(any('sent this on QQ' in line for line in sent))
        self.assertFalse(self.store.read('fake/context-log.jsonl')[-1]['background']['paragraphs'])
        self.assertEqual(self.store.read('fake/chat.jsonl')[0]['content'], old)
        chat.send('Lan')
        self.assertTrue(self.store.read('fake/context-log.jsonl')[-1]['background']['paragraphs'])

    def test_glance_does_not_recall_long_term_memory(self):
        memory = Mock()
        memory.last_context_refs = ['m1']
        memory.context.return_value = [{'role': 'system', 'content': 'RECALLED_MEMORY'}]
        chat = Chat(self.cfg, self.store, self.budget, self.model, memory)
        chat.bg = BackgroundContext(glance_steps=4)
        chat.send('Take a brief look at what Lan is doing now.', autonomy=True)
        memory.context.assert_not_called()
        self.assertNotIn('RECALLED_MEMORY', self.contents(self.sent[-1]))
        self.assertEqual(self.store.read('fake/context-log.jsonl')[-1]['memory_ids'], [])
        chat.bg = None
        chat.send('hello')
        self.assertIn('RECALLED_MEMORY', self.contents(self.sent[-1]))

    def test_context_log_keeps_only_the_newest_rows(self):
        for n in range(30):
            append_context_log(self.store, 'fake', {'n': n}, keep=10)
        rows = self.store.read('fake/context-log.jsonl')
        self.assertLessEqual(len(rows), 12)
        self.assertEqual(rows[-1]['n'], 29)

if __name__ == '__main__':
    unittest.main()
