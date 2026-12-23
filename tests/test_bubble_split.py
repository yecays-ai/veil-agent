from veil.chat.delivery import BackgroundContext
"""Ticket 355 + P2-1: every line of a normal reply is its own bubble, with no cap and no merging."""
from veil.chat import delivery as chat_delivery
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path

from veil.core.veil_agent import Budget, Chat, Store, load_character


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
                         output=lambda out, *_: self.shown.append(getattr(out, 'text', str(out))))

    def send(self, args, tool_call_id='call-1'):
        return chat_delivery.send_message(self.chat, json.dumps(args), 'req-1', tool_call_id)

    def test_switch_off_sends_the_message_whole(self):
        self.chat.cfg = replace(self.chat.cfg, tools={'split_bubbles': False})
        self.send({'text': 'first\nsecond'})
        self.assertEqual(self.chat.turn.sent_messages, ['first\nsecond'])

    def test_awake_message_splits_under_one_composing_gate(self):
        self.chat.turn.autonomy = True
        gate = threading.Condition()
        self.chat.bg = BackgroundContext(run_id='wake-1', message_lock=gate)
        text = 'first paragraph\n\nsecond paragraph'

        self.chat.bg.composing_active = lambda: True
        self.assertEqual(self.send({'text': text})[1], '已暂缓')
        self.assertEqual(self.shown, [])

        self.chat.bg.composing_active = lambda: False
        with gate:
            chat_delivery.flush_autonomy_messages(self.chat)
        self.assertEqual(self.shown, ['Test: first paragraph', 'Test: second paragraph'])
        self.assertEqual(self.send({'text': text})[1], '已存在')
        self.assertEqual(len(self.shown), 2)

    def test_chat_and_wake_tool_sends_keep_every_line(self):
        lines = ['a', 'b', 'one long line ' * 30 + 'end', 'd', 'e', 'f']
        self.send({'text': '\n'.join(lines)})
        self.assertEqual(self.chat.turn.sent_messages, lines)

        self.chat.turn.sent_messages.clear()
        self.chat.turn.autonomy = True
        self.chat.bg = BackgroundContext(run_id='wake-lines')
        self.send({'text': '\n'.join(lines)})
        self.assertEqual(self.chat.turn.sent_messages, lines)

        self.chat.turn.sent_messages.clear()
        self.chat.bg = BackgroundContext(run_id='long-wake-lines')
        long = [str(i) for i in range(12)]
        self.send({'text': '\n'.join(long)})
        self.assertEqual(self.chat.turn.sent_messages, long)

    def test_card_and_text_use_the_same_split_as_plain_text(self):
        from veil.life.wallet import update
        update(self.chat, {"action": "reward", "amount_cents": 100}, actor="user")
        result = self.send({'transfer': {'amount': 1}, 'text': 'first\nsecond'})
        self.assertEqual(result[1], '成功')
        self.assertEqual(self.chat.turn.sent_messages[-2:], ['first', 'second'])
        self.assertEqual(len(self.shown), 3)

    def test_bad_done_is_refused_before_anything_is_sent(self):
        result = self.send({'text': 'first\nsecond', 'done': 'true'})
        self.assertEqual(result[1], '被拒绝')
        self.assertEqual(self.chat.turn.sent_messages, [])

    def test_plain_assistant_reply_splits_every_line_and_survives_reload(self):
        lines = [f'line {index}' for index in range(1, 11)]
        reply_text = '\n'.join(lines)
        self.chat.model = lambda *a, **k: (reply_text, 10, 2, 0)
        out = self.chat.send('hello')
        self.assertEqual(out, reply_text)
        self.assertFalse(self.chat.turn.reply_displayed)
        rows = [r['content'] for r in self.chat.store.read(self.chat.path) if r.get('role') == 'assistant']
        self.assertEqual(rows, lines)
        emitted = []
        chat_delivery.emit_reply_bubbles(self.chat, emitted.append)
        self.assertEqual([getattr(x, 'text', str(x)) for x in emitted], [f'Test: {line}' for line in lines])
        reopened = Chat(self.chat.cfg, self.chat.store, self.budget, lambda *a, **k: ('ok', 10, 2, 0))
        self.assertEqual([r['content'] for r in reopened.history if r['role'] == 'assistant'], lines)
        self.assertEqual(reopened.rounds, 1)
        seen = []
        reopened.model = lambda messages, **_: (seen.extend(messages) or ('next reply', 10, 2, 0))
        self.assertEqual(reopened.send('next message'), 'next reply')
        self.assertTrue(all(any(line in m['content'] for m in seen if m['role'] == 'assistant') for line in lines))

    def test_plain_reply_keeps_code_and_quote_blocks_whole(self):
        intro = '看 [文档](https://example.com/v1/chat.json) 和 `foo. bar`，版本号 3.14。'
        reply = intro + '\n```\nx = 1\n\ny = 2\n```\n> 引用一句\n> 引用第二句\n收尾'
        self.chat.model = lambda *a, **k: (reply, 10, 2, 0)
        out = self.chat.send('hello')
        rows = [r['content'] for r in self.chat.store.read(self.chat.path) if r.get('role') == 'assistant']
        self.assertEqual(rows, [intro, '```\nx = 1\n\ny = 2\n```', '> 引用一句\n> 引用第二句', '收尾'])
        self.assertEqual(out, reply)




if __name__ == '__main__':
    unittest.main()
