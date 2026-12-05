"""Ticket 355 + P2-1: every line of a normal reply is its own bubble, with no cap and no merging."""
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path

from veil.chat.bubble_split import split_bubbles
from veil.core.veil_agent import Budget, Chat, Store, load_character


class SplitTests(unittest.TestCase):
    def test_each_line_is_its_own_bubble(self):
        self.assertEqual(split_bubbles('one\n\ntwo\n\n\nthree'), ['one', 'two', 'three'])
        self.assertEqual(split_bubbles('one\n \t\ntwo'), ['one', 'two'])

    def test_two_six_and_ten_lines_are_never_capped_or_merged(self):
        for count in (2, 6, 10):
            lines = [f'第{index}句话' for index in range(1, count + 1)]
            self.assertEqual(split_bubbles('\n'.join(lines)), lines)

    def test_short_and_long_lines_each_keep_their_own_bubble(self):
        parts = split_bubbles('嗯\n好的\n' + '这是一句很长的话，' * 30 + '结束')
        self.assertEqual(len(parts), 3)
        self.assertEqual(parts[:2], ['嗯', '好的'])
        self.assertTrue(parts[2].endswith('结束'))

    def test_blank_lines_never_create_empty_bubbles(self):
        self.assertEqual(split_bubbles('\n\nfirst\n\n\nsecond\n\n'), ['first', 'second'])

    def test_code_fence_stays_whole_while_other_lines_still_split(self):
        text = 'look here\n```python\na = 1\n\nb = 2\n```\ndone'
        self.assertEqual(split_bubbles(text), ['look here', '```python\na = 1\n\nb = 2\n```', 'done'])

    def test_unclosed_code_fence_stays_whole(self):
        text = 'note\n~~~\nx = 1\n\n y = 2'
        self.assertEqual(split_bubbles(text), ['note', '~~~\nx = 1\n\n y = 2'])

    def test_quote_block_stays_together_and_next_line_still_splits(self):
        text = '> 引用第一行\n> 引用第二行\n普通回复在下一行'
        self.assertEqual(split_bubbles(text), ['> 引用第一行\n> 引用第二行', '普通回复在下一行'])

    def test_links_inline_code_and_numbers_are_never_cut(self):
        line = ('看 [文档](https://example.com/a.html?v=1.2) 和 `foo. bar`，版本号 3.14，'
                '地址 https://example.com/v1/chat.json。')
        self.assertEqual(split_bubbles(line), [line])
        self.assertEqual(split_bubbles(line + '\n下一行。'), [line, '下一行。'])

    def test_non_text_is_returned_as_is(self):
        self.assertEqual(split_bubbles(None), [None])


class ChatSplitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / 'characters' / 'test').mkdir(parents=True)
        (root / 'persona').mkdir()
        (root / 'persona' / 'test.md').write_text('Fictional test persona', encoding='utf-8')
        (root / 'characters' / 'test' / 'character.toml').write_text('''name = "Test"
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
        self.shown = []
        cfg = load_character(root, 'test')
        store = Store(root / 'data')
        self.budget = Budget(store)
        self.chat = Chat(cfg, store, self.budget, lambda *a, **k: ('ok', 10, 2, 0),
                         output=lambda out, *_: self.shown.append(getattr(out, 'text', out)))

    def send(self, args, tool_call_id='call-1'):
        return self.chat.send_message(json.dumps(args), 'req-1', tool_call_id)

    def test_three_lines_are_three_messages_and_done_ends_the_turn_on_the_last(self):
        result = self.send({'text': 'first\n\nsecond\n\nthird', 'done': True})
        self.assertEqual(self.chat.sent_messages, ['first', 'second', 'third'])
        self.assertEqual(result[1], '成功')
        self.assertTrue(self.chat.turn_done)
        self.assertEqual(self.chat.send_message_count, 3)

    def test_done_false_or_missing_does_not_end_the_turn(self):
        self.send({'text': 'first\nsecond'})
        self.assertEqual(self.chat.sent_messages, ['first', 'second'])
        self.assertFalse(self.chat.turn_done)

    def test_one_line_is_one_message(self):
        self.send({'text': 'just this'})
        self.assertEqual(self.chat.sent_messages, ['just this'])

    def test_switch_off_sends_the_message_whole(self):
        self.chat.cfg = replace(self.chat.cfg, tools={'split_bubbles': False})
        self.send({'text': 'first\nsecond'})
        self.assertEqual(self.chat.sent_messages, ['first\nsecond'])

    def test_a_message_with_a_file_or_voice_is_not_split(self):
        # Extra keys mean attachments or voice, which belong to one message; the call is refused or sent whole,
        # never cut into pieces.
        self.send({'text': 'first\nsecond', 'voice': True})
        self.assertNotEqual(self.chat.sent_messages[:2], ['first', 'second'])

    def test_awake_message_splits_under_one_composing_gate(self):
        self.chat.autonomy_mode = True
        self.chat.autonomy_run_id = 'wake-1'
        gate = self.chat.autonomy_message_lock = threading.Condition()
        text = 'first paragraph\n\nsecond paragraph'

        self.chat.autonomy_composing_active = lambda: True
        self.assertEqual(self.send({'text': text})[1], '已暂缓')
        self.assertEqual(self.chat.autonomy_deferred_thoughts, [text])
        self.assertEqual(self.shown, [])

        lock_available = []
        original_delivery = self.chat._deliver_message

        def deliver(*args, **kwargs):
            outcome = original_delivery(*args, **kwargs)
            if len(self.shown) == 1:
                def try_composing():
                    acquired = gate.acquire(False)
                    lock_available.append(acquired)
                    if acquired:
                        gate.release()

                typing_thread = threading.Thread(target=try_composing)
                typing_thread.start()
                typing_thread.join()
            return outcome

        self.chat._deliver_message = deliver
        self.chat.autonomy_composing_active = lambda: False
        self.assertEqual(self.send({'text': text})[1], '成功')
        self.assertEqual(self.shown, ['Test: first paragraph', 'Test: second paragraph'])
        self.assertEqual(lock_available, [False])
        self.assertEqual(self.send({'text': text})[1], '已存在')
        self.assertEqual(len(self.shown), 2)

    def test_chat_and_wake_tool_sends_keep_every_line(self):
        lines = ['a', 'b', 'c', 'd', 'e', 'f']
        self.send({'text': '\n'.join(lines)})
        self.assertEqual(self.chat.sent_messages, lines)

        self.chat.sent_messages.clear()
        self.chat.autonomy_mode = True
        self.chat.autonomy_run_id = 'wake-lines'
        self.send({'text': '\n'.join(lines)})
        self.assertEqual(self.chat.sent_messages, lines)

        self.chat.sent_messages.clear()
        self.chat.autonomy_run_id = 'long-wake-lines'
        long = [str(i) for i in range(12)]
        self.send({'text': '\n'.join(long)})
        self.assertEqual(self.chat.sent_messages, long[:9] + ['\n\n'.join(long[9:])])

    def test_card_and_text_use_the_same_split_as_plain_text(self):
        result = self.send({'transfer': {'amount': 1}, 'text': 'first\nsecond'})
        self.assertEqual(result[1], '成功')
        self.assertEqual(self.chat.sent_messages[-2:], ['first', 'second'])
        self.assertEqual(len(self.shown), 3)

    def test_split_fits_in_the_send_limit_left(self):
        self.chat.send_message_count = 8
        self.send({'text': 'a\nb\nc\nd', 'done': True})
        self.assertEqual(self.chat.sent_messages, ['a', 'b\n\nc\n\nd'])
        self.assertTrue(self.chat.turn_done)

    def test_bad_done_is_refused_before_anything_is_sent(self):
        result = self.send({'text': 'first\nsecond', 'done': 'true'})
        self.assertEqual(result[1], '被拒绝')
        self.assertEqual(self.chat.sent_messages, [])

    def test_plain_assistant_reply_splits_every_line_and_survives_reload(self):
        lines = [f'line {index}' for index in range(1, 11)]
        reply_text = '\n'.join(lines)
        self.chat.model = lambda *a, **k: (reply_text, 10, 2, 0)
        out = self.chat.send('hello')
        self.assertEqual(out, reply_text)
        self.assertFalse(self.chat.reply_displayed)
        rows = [r['content'] for r in self.chat.store.read(self.chat.path) if r.get('role') == 'assistant']
        self.assertEqual(rows, lines)
        emitted = []
        self.chat.emit_reply_bubbles(emitted.append, out)
        self.assertEqual([getattr(x, 'text', str(x)) for x in emitted], [f'Test: {line}' for line in lines])
        reopened = Chat(self.chat.cfg, self.chat.store, self.budget, lambda *a, **k: ('ok', 10, 2, 0))
        self.assertEqual([r['content'] for r in reopened.history if r['role'] == 'assistant'], lines)

    def test_plain_reply_keeps_code_and_quote_blocks_whole(self):
        reply = '说明\n```\nx = 1\ny = 2\n```\n> 引用一句\n收尾'
        self.chat.model = lambda *a, **k: (reply, 10, 2, 0)
        out = self.chat.send('hello')
        rows = [r['content'] for r in self.chat.store.read(self.chat.path) if r.get('role') == 'assistant']
        self.assertEqual(rows, ['说明', '```\nx = 1\ny = 2\n```', '> 引用一句', '收尾'])
        self.assertEqual(out, reply)


if __name__ == '__main__':
    unittest.main()
