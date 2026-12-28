from tests.chat_fixture import write_character
from veil.chat import delivery as chat_delivery
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from veil.core.veil_agent import Budget, Chat, Store, UserError


class RegenerationTests(unittest.TestCase):
    """Ticket 137: regeneration finds the original user turn and never borrows another one."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.cfg = write_character(root, character='history_rounds = 20')
        self.store = Store(root / 'data')

    def chat(self, rows):
        for row in rows:
            self.store.append(f'{self.cfg.id}/chat.jsonl', row)
        return Chat(self.cfg, self.store, Budget(self.store), Mock())

    def test_deleted_parent_does_not_fall_back_to_an_older_turn(self):
        chat = self.chat([
            {'role': 'user', 'content': 'older', 'request_id': 'r0', 'message_id': 'u0'},
            {'role': 'assistant', 'content': 'a0', 'request_id': 'r0', 'message_id': 'a0'},
            {'role': 'assistant', 'content': 'again', 'request_id': 'r2', 'message_id': 'a2',
             'regeneration_parent_message_id': 'u1'}])
        with self.assertRaises(UserError):
            chat_delivery.prepare_regeneration(chat, 'a2')

    def test_deleted_original_question_never_uses_the_previous_request(self):
        chat = self.chat([
            {'role': 'user', 'content': 'older', 'request_id': 'r0', 'message_id': 'u0'},
            {'role': 'assistant', 'content': 'newer', 'request_id': 'r1', 'message_id': 'a1'}])
        with self.assertRaises(UserError):
            chat_delivery.prepare_regeneration(chat, 'a1')
        chat.model.assert_not_called()

    def test_autonomous_message_is_not_tied_to_an_older_user_turn(self):
        chat = self.chat([
            {'role': 'user', 'content': 'older', 'request_id': 'r0', 'message_id': 'u0'},
            {'role': 'assistant', 'content': 'a0', 'request_id': 'r0', 'message_id': 'a0'},
            {'role': 'assistant', 'content': 'woke up', 'request_id': 'w1', 'message_id': 'a1',
             'autonomy_run_id': 'run1', 'origin': 'autonomy'}])
        with self.assertRaises(UserError):
            chat_delivery.prepare_regeneration(chat, 'a1')

    def test_regeneration_collects_the_memories_the_replaced_reply_was_given(self):
        chat = self.chat([
            {'role': 'user', 'content': 'q', 'request_id': 'r1', 'message_id': 'u1'},
            {'role': 'assistant', 'content': 'a', 'request_id': 'r1', 'message_id': 'a1',
             'memory_refs': ['m1', 'm2']}])
        chat.memory = MagicMock(context=Mock(return_value=[]))
        chat.model.return_value = ('replacement', 100, 10, 0)
        chat.send(**chat_delivery.prepare_regeneration(chat, 'a1'))
        chat.memory.release_recall.assert_called_once_with(['m1', 'm2'])

    def test_failed_replacement_keeps_the_original_and_allows_another_attempt(self):
        chat = self.chat([])
        chat.model.side_effect = [('original', 100, 10, 0), ('lost', 100, 10, 0), ('new', 100, 10, 0)]
        chat.send('question', message_id='parent')
        old = chat_delivery.latest_reply_message_id(chat)
        with patch.object(self.store, 'remove_records', side_effect=OSError('disk full')), self.assertRaises(UserError):
            chat.send(**chat_delivery.prepare_regeneration(chat, old))
        self.assertFalse(chat.turn.regeneration_replaced_ids)
        self.assertEqual(self.store.read(chat.path)[-1]['content'], 'original')
        chat.send(**chat_delivery.prepare_regeneration(chat, old))
        self.assertEqual([row['content'] for row in self.store.read(chat.path)], ['question', 'new'])

    def test_a_turn_that_delivers_nothing_gives_back_its_recall_cooldown(self):
        chat = self.chat([])
        chat.memory = MagicMock(context=Mock(return_value=[]))
        chat.model.side_effect = [UserError('boom'), ('ok', 100, 10, 0)]
        with self.assertRaises(UserError):
            chat.send('hi')
        chat.memory.rollback_recall.assert_called_once()
        chat.send('hi')
        chat.memory.confirm_delivery.assert_called_once()
        chat.memory.rollback_recall.assert_called_once()


if __name__ == '__main__':
    unittest.main()
