import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from tests.test_wake_control import write_wake_character

from veil.core.veil_agent import Budget, Chat, Store


def system_text(messages):
    return '\n'.join(item['content'] for item in messages
                     if item.get('role') == 'system' and isinstance(item.get('content'), str))


class WorkCheckpointChatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = write_wake_character(self.root, character='history_rounds = 20')
        self.store = Store(self.root / 'data')
        self.budget = Budget(self.store)
        self.model = Mock(return_value=('A fictional reply', 100, 20, 10))
        self.chat = Chat(self.cfg, self.store, self.budget, self.model)
        self.chat.session_path.parent.mkdir(parents=True, exist_ok=True)
        self.chat.session_path.write_text(json.dumps({'start': 0}), encoding='utf-8')
        checkpoint = self.chat.investigation
        checkpoint.record('build the page', 'r1', 'scribble', {'path': 'lab/a.html'},
                          '成功', 'lab/a.html', 'saved')
        checkpoint.complete('r1')
        self.work_id = checkpoint.capture_work()['id']

    def test_damaged_checkpoint_does_not_cancel_a_saved_edit_or_relationship_review(self):
        from veil.chat.interactions import edit_message

        self.store.append(self.chat.path, {'role': 'user', 'content': 'Old', 'message_id': 'u1', 'request_id': 'r1'})
        self.chat.investigation.path.write_text('{"evidence":[]}', encoding='utf8')
        self.chat.output = Mock()
        self.chat.profile = Mock(lock=self.store.mutex)
        self.assertEqual(edit_message(self.chat, 'u1', 'New')['content'], 'New')
        self.chat.profile.reverify_relationship_evidence.assert_called_once()
        self.assertIn('检查点', self.chat.output.call_args.args[0])
        self.assertEqual(self.chat.investigation.path.read_text(encoding='utf8'), '{"evidence":[]}')

    def test_the_checkpoint_is_offered_on_the_first_request_and_not_again(self):
        self.chat.send('first')
        context = system_text(self.model.call_args.args[0])
        self.assertIn('Work checkpoint:', context)
        self.assertIn('next step: not recorded', context)
        self.assertNotIn('or ask Lan', context)
        self.chat.send('second')
        self.assertNotIn('Work checkpoint:', system_text(self.model.call_args.args[0]))
        self.chat.start_new_conversation()
        self.chat.send('fresh topic')
        self.assertIn('build the page', system_text(self.model.call_args.args[0]))
        row = self.store.read('test/context-log.jsonl')[-1]
        self.assertEqual(row['history_dropped_rounds'], row['history_total_rounds'] - row['history_rounds'])

    def test_open_checkpoint_keeps_each_unconfirmed_operation(self):
        checkpoint = self.chat.investigation
        for i in range(6):
            path = f'lab/fixture-{i}.md'
            checkpoint.record('build the page', 'r1', 'scribble', {'path': path}, '结果未知', path, '')
        checkpoint.capture_work()
        self.chat.send('where were we?')
        context = system_text(self.model.call_args.args[0])
        for i in range(6):
            self.assertIn(f'lab/fixture-{i}.md', context)

    def test_closed_checkpoint_does_not_reinject_interrupted_facts(self):
        checkpoint = self.chat.investigation
        checkpoint.record('build the page', 'r1', 'read_notes', {'path': 'lab/info.txt'},
                          '成功', 'lab/info.txt', 'fixture evidence')
        checkpoint.interrupt('user_stop', 'r1')
        self.chat.send('before closing')
        self.assertIn('fixture evidence', system_text(self.model.call_args.args[0]))
        checkpoint.close_work(self.work_id)
        self.chat.send('normal conversation afterward')
        self.assertNotIn('fixture evidence', system_text(self.model.call_args.args[0]))
        self.assertNotIn('Work checkpoint:', system_text(self.model.call_args.args[0]))

    def test_lan_can_switch_the_feature_off(self):
        chat = Chat(replace(self.cfg, context={'work_checkpoint': False}), self.store, self.budget, self.model)
        chat.session_path.parent.mkdir(parents=True, exist_ok=True)
        chat.session_path.write_text(json.dumps({'start': 0}), encoding='utf-8')
        chat.send('hello')
        self.assertNotIn('Work checkpoint:', system_text(self.model.call_args.args[0]))

if __name__ == '__main__':
    unittest.main()
