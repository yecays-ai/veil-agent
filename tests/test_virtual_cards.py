from veil.chat.delivery import BackgroundContext
from veil.chat import delivery as chat_delivery
from veil.chat import tool_schemas as chat_tools
from veil.chat import interactions as chat_interactions
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.core.veil_agent import Chat, Budget, Store, UserError, load_character
from veil.chat.tool_schemas import send_message_schema
from veil.life import wallet
from veil.life.virtual_cards import VirtualCardError, normalize_amount, normalize_gift, normalize_icon, normalize_note


class VirtualCardRuleTests(unittest.TestCase):
    def test_amount_note_icon_and_gift_limits(self):
        self.assertEqual(normalize_amount('12.5'), '12.50')
        self.assertEqual(normalize_amount(8), '8.00')
        self.assertEqual(normalize_amount('1000000000000'), '1000000000000.00')
        for bad in (0, -1, '0.00', '1e2', '1000000000000.01', True, None, 'abc'):
            with self.assertRaises(VirtualCardError):
                normalize_amount(bad)
        self.assertEqual(normalize_note(None), '')
        self.assertEqual(normalize_note('  hello '), 'hello')
        with self.assertRaises(VirtualCardError):
            normalize_note('x' * 241)
        self.assertEqual(normalize_icon(None), '🎁')
        self.assertEqual(normalize_icon(''), '🎁')
        with self.assertRaises(VirtualCardError):
            normalize_icon('花' * 25)
        with self.assertRaises(VirtualCardError):
            normalize_gift('   ')
        with self.assertRaises(VirtualCardError):
            normalize_gift('礼' * 501)


class VirtualCardChatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('Fictional test persona', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text('''name = "Test"
user_name = "Lan"
provider = "fake"
persona = "persona/test.md"
history_rounds = 20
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
        self.cfg = load_character(self.root, 'test')
        self.store = Store(self.root / 'data')
        self.budget = Budget(self.store)
        self.model = Mock(return_value=('A fictional reply', 100, 20, 10))
        self.outputs = []
        self.chat = Chat(self.cfg, self.store, self.budget, self.model, output=self.outputs.append)

    def rows(self):
        return self.store.read('test/chat.jsonl')

    def test_schema_offers_cards_and_card_action_with_messaging_tools(self):
        properties = send_message_schema()['function']['parameters']['properties']
        self.assertIn('transfer', properties)
        self.assertIn('gift', properties)
        self.assertEqual(send_message_schema()['function']['parameters']['required'], [])
        names = [schema['function']['name'] for schema in chat_tools.tool_schemas(self.chat)]
        self.assertNotIn('card_action', names)
        enabled = Chat(replace(self.cfg, tools={'enabled': True, 'max_steps': 2}), self.store, self.budget,
                       self.model, tools=SimpleNamespace(
                           tools=[], description='Tools. ', startup_notice=None,
                           capability_event=None, capability_event_model=None, capability_record=None,
                           consume_capability_event=Mock()))
        names = [schema['function']['name'] for schema in chat_tools.tool_schemas(enabled)]
        self.assertIn('bubble_up', names)
        self.assertIn('card_action', names)

    def test_blocked_card_cannot_enter_character_prompt_or_be_received(self):
        chat_interactions.relationship_action(self.chat, 'character', {'action': 'block', 'blocked': True})
        row, created = chat_delivery.create_virtual_card(self.chat, 'user', 'gift', {'content': 'hidden gift'})
        self.assertTrue(created)
        self.assertEqual(row['delivery_rejected'], 'blocked')
        self.assertIn('hidden gift', str(self.rows()))
        self.assertIsNone(chat_delivery.virtual_card_context(self.chat))
        chat_interactions.relationship_action(self.chat, 'character', {'action': 'block', 'blocked': False})
        self.assertIsNone(chat_delivery.virtual_card_context(self.chat))
        with self.assertRaises(VirtualCardError):
            chat_delivery.act_on_virtual_card(self.chat, 'character', row['message_id'], 'accept')

    def test_user_and_peter_can_send_and_only_the_recipient_can_act(self):
        row, created = chat_delivery.create_virtual_card(self.chat,
            'user', 'transfer', {'amount': '12.5', 'note': 'tea'}, client_action_id='clientid1')
        self.assertTrue(created)
        card = row['virtual_card']
        self.assertEqual(card['sender'], 'user')
        self.assertEqual(card['recipient'], 'character')
        self.assertEqual(card['status'], 'pending')
        self.assertEqual(card['amount'], '12.50')
        self.assertIn(f'[VEIL虚拟转账 {row["message_id"]}]', row['content'])
        self.assertIn('Lan', row['content'])
        self.assertIn('Test', row['content'])
        with self.assertRaises(VirtualCardError):
            chat_delivery.create_virtual_card(self.chat,
                'user', 'transfer', {'amount': '99', 'note': 'other'}, client_action_id='clientid1')
        again, created_again = chat_delivery.create_virtual_card(self.chat,
            'user', 'transfer', {'amount': '12.50', 'note': 'tea'}, client_action_id='clientid1')
        self.assertFalse(created_again)
        self.assertEqual(again['message_id'], row['message_id'])
        self.assertEqual(len(self.rows()), 1)

        context = chat_delivery.virtual_card_context(self.chat)
        self.assertIn(row['message_id'], context)
        self.assertIn('receive', context)

        with self.assertRaises(VirtualCardError):
            chat_delivery.act_on_virtual_card(self.chat, 'user', row['message_id'], 'receive')
        with self.assertRaises(VirtualCardError):
            chat_delivery.act_on_virtual_card(self.chat, 'assistant', row['message_id'], 'return')
        self.assertEqual(self.rows()[0]['virtual_card']['status'], 'pending')

        with patch('veil.system.ledger_recovery.os.replace', side_effect=OSError('commit interrupted')):
            with self.assertRaisesRegex(UserError, '已入账'):
                chat_delivery.act_on_virtual_card(self.chat, 'assistant', row['message_id'], 'receive')
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]['virtual_card']['status'], 'pending')
        self.assertEqual(wallet.snapshot(self.chat)['pocket_cents'], 1250)
        with self.assertRaisesRegex(UserError, 'already recorded'):
            chat_delivery.act_on_virtual_card(self.chat, 'assistant', row['message_id'], 'decline')

        updated, event, content = chat_delivery.act_on_virtual_card(self.chat, 'assistant', row['message_id'], 'receive')
        self.assertEqual(updated['status'], 'received')
        self.assertIn('已接收', content)
        self.assertEqual(wallet.snapshot(self.chat)['pocket_cents'], 1250)
        self.assertEqual(len(wallet.snapshot(self.chat)['transactions']), 1)
        self.assertEqual(event['virtual_card_event']['action'], 'receive')
        self.assertEqual(event['virtual_card_event']['actor'], 'character')
        self.assertIn('[VEIL转账结果', event['content'])
        self.assertIsNone(chat_delivery.virtual_card_context(self.chat))

        with self.assertRaises(VirtualCardError):
            chat_delivery.act_on_virtual_card(self.chat, 'user', row['message_id'], 'return')
        with self.assertRaises(VirtualCardError):
            chat_delivery.act_on_virtual_card(self.chat, 'assistant', row['message_id'], 'return')
        self.assertIsNone(chat_delivery.virtual_card_context(self.chat))

        result, state, _ = chat_delivery.card_action(self.chat, json.dumps({'message_id': row['message_id'], 'action': 'receive'}))
        self.assertEqual(state, '被拒绝')
        self.assertIn('Nothing was changed', result)

    def test_transfers_settle_only_on_receipt_in_both_directions(self):
        result, status, _ = chat_delivery.send_message(self.chat, {'transfer': {'amount': 3}}, 'no-funds')
        self.assertEqual(status, '被拒绝')
        self.assertIn('余额不足', result)
        self.assertFalse(self.rows())
        wallet.update(self.chat, {'action':'reward','amount_cents':300}, actor='user')
        result, status, _ = chat_delivery.send_message(self.chat, {'transfer': {'amount': 1.005}}, 'sub-cent')
        self.assertEqual(status, '被拒绝')
        self.assertIn('two decimal places', result)
        self.assertFalse(self.rows())
        for amount, action, balance in ((3, 'decline', 300), (2.7, 'receive', 30)):
            card, _ = chat_delivery.create_virtual_card(self.chat, 'character', 'transfer', {'amount': amount})
            self.assertEqual(wallet.snapshot(self.chat)['pocket_cents'], 300)
            chat_delivery.act_on_virtual_card(self.chat, 'user', card['message_id'], action)
            self.assertEqual(wallet.snapshot(self.chat)['pocket_cents'], balance)
        card, _ = chat_delivery.create_virtual_card(self.chat, 'character', 'transfer', {'amount': .3})
        wallet.update(self.chat, {'action':'expense','amount_cents':20}, actor='character')
        with self.assertRaisesRegex(UserError, '余额不足'):
            chat_delivery.act_on_virtual_card(self.chat, 'user', card['message_id'], 'receive')
        self.assertEqual(wallet.snapshot(self.chat)['pocket_cents'], 10)
        self.assertEqual(len(wallet.snapshot(self.chat)['transactions']), 3)
        self.assertTrue(any('余额不足' in i['text'] for i in chat_interactions.recent_interaction_activity(self.chat,include_character=True)))

    def test_peter_sends_a_card_and_lan_is_the_only_one_who_can_answer(self):
        rejected, state, _ = chat_delivery.send_message(self.chat, json.dumps({
            'transfer': {'amount': 3, 'note': 'no'}, 'gift': {'content': 'no'},
        }), 'request-both')
        self.assertEqual(state, '被拒绝')
        self.assertEqual(self.rows(), [])

        rejected, state, _ = chat_delivery.send_message(self.chat, json.dumps({
            'gift': {'icon': '🌷', 'content': '一枝'}, 'sticker': 'pack/name',
        }), 'request-sticker')
        self.assertEqual(state, '被拒绝')
        self.assertEqual(self.rows(), [])

        result, state, _ = chat_delivery.send_message(self.chat, json.dumps({
            'gift': {'icon': '🌷', 'content': '一枝'}, 'text': '给你', 'done': True,
        }), 'request-gift')
        self.assertEqual(state, '成功')
        self.assertTrue(self.chat.turn.turn_done)
        gift, words = self.rows()
        self.assertEqual(gift['role'], 'assistant')
        self.assertEqual(gift['virtual_card']['sender'], 'character')
        self.assertEqual(gift['virtual_card']['recipient'], 'user')
        self.assertEqual(gift['virtual_card']['icon'], '🌷')
        self.assertEqual(words['content'], '给你')
        self.assertTrue(self.chat.turn.turn_done)
        self.assertEqual(self.outputs[0].row['virtual_card']['type'], 'gift')
        self.assertIsNone(chat_delivery.virtual_card_context(self.chat))

        with self.assertRaises(VirtualCardError):
            chat_delivery.act_on_virtual_card(self.chat, 'assistant', gift['message_id'], 'accept')
        updated, event, _ = chat_delivery.act_on_virtual_card(self.chat, 'user', gift['message_id'], 'accept')
        self.assertEqual(updated['status'], 'accepted')
        self.assertEqual(event['role'], 'user')
        self.assertIn('已收下', self.rows()[0]['content'])

        with self.assertRaises(UserError) as caught:
            chat_interactions.edit_message(self.chat, gift['message_id'], '改掉这张卡片')
        self.assertIn('虚拟卡片不能编辑', str(caught.exception))
        with self.assertRaises(UserError):
            chat_interactions.edit_message(self.chat, event['message_id'], '改掉结果')

    def test_autonomy_holds_text_and_cards_in_one_delivery_order(self):
        self.chat.turn.autonomy = True
        self.chat.bg = BackgroundContext(run_id='wake-cards', composing_active=lambda: True)

        def send(payload, call_id):
            return chat_delivery.send_message(self.chat, json.dumps(payload), 'wake', call_id)[1]

        self.assertEqual(send({'text': 'first'}, 'first'), '已暂缓')
        receipt, state, _ = chat_delivery.send_message(self.chat,
            json.dumps({'gift': {'content': 'second'}, 'text': 'third'}), 'wake', 'second')
        self.assertEqual(state, '已暂缓')
        self.assertIn('not saved or delivered yet', receipt)
        self.chat.bg.composing_active = lambda: False
        self.assertEqual(send({'gift': {'content': 'fourth'}}, 'fourth'), '已暂缓')
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.outputs, [])
        chat_delivery.flush_autonomy_messages(self.chat)
        chat_delivery.flush_autonomy_messages(self.chat)
        rows = self.rows()
        self.assertEqual([r['virtual_card']['content'] if 'virtual_card' in r else r['content']
                          for r in rows], ['first', 'second', 'third', 'fourth'])
        self.assertEqual([output.row['message_id'] for output in self.outputs], [r['message_id'] for r in rows])
        self.assertEqual([o.row['virtual_card']['content'] for o in self.outputs if o.row.get('virtual_card')], ['second', 'fourth'])
        self.model.assert_not_called()

    def test_card_only_send_can_end_the_turn_and_a_declined_gift_is_final(self):
        wallet.update(self.chat, {'action':'reward','amount_cents':100}, actor='user')
        result, state, _ = chat_delivery.send_message(self.chat, json.dumps({
            'transfer': {'amount': 1, 'note': ''}, 'done': True,
        }), 'request-card-only')
        self.assertEqual(state, '成功')
        self.assertIn('turn ends', result)
        self.assertTrue(self.chat.turn.turn_done)
        row = self.rows()[0]
        self.assertEqual(row['virtual_card']['note'], '')
        self.assertEqual(len(self.rows()), 1)

        fresh, _ = chat_delivery.create_virtual_card(self.chat, 'user', 'gift', {'content': '先撤回'})
        chat_interactions.recall_message(self.chat, fresh['message_id'])
        stored = next(item for item in self.rows() if item['message_id'] == fresh['message_id'])
        self.assertIsNone(stored['virtual_card'])
        self.assertEqual(stored['content'], '[Message recalled]')

        gift, _ = chat_delivery.create_virtual_card(self.chat, 'user', 'gift', {'content': '星星'})
        declined, event, _ = chat_delivery.act_on_virtual_card(self.chat, 'assistant', gift['message_id'], 'decline')
        self.assertEqual(declined['status'], 'declined')
        self.assertEqual(event['virtual_card_event']['type'], 'gift')
        with self.assertRaises(VirtualCardError):
            chat_delivery.act_on_virtual_card(self.chat, 'assistant', gift['message_id'], 'accept')


if __name__ == '__main__':
    unittest.main()
