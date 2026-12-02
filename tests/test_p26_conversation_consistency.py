import copy
import json
import unittest
from unittest.mock import Mock, patch

from tests import test_free_reply as helpers
from tests.test_free_reply import _text_message, _tool_message
from veil.core.veil_agent import ActivityState, Budget, Chat, RequestFailed, run_chat
from veil.server.web_agent import ChatAction, Hub


class ConversationConsistencyTests(unittest.TestCase):
    setUp = helpers.FreeReplyTests.setUp

    def make_chat(self, model):
        shown = []
        chat = Chat(self.cfg, self.store, Budget(self.store), model, output=shown.append)
        hub = Hub('Test', ActivityState(self.store.root / 'test/state.json'),
                  media_root=self.store.root / 'test/media')
        hub.chat = chat
        chat.claim_steer = hub.claim_steer
        chat.claim_prepared_input = hub.claim_prepared_input
        chat.steer_pending = hub.steer_pending
        self.addCleanup(patch.stopall)
        patch.object(hub, '_wait_for_complete_expression').start()
        return chat, hub, shown

    def test_input_arriving_during_preparation_joins_one_real_request(self):
        prompts = []
        model = lambda messages, **kw: (prompts.append(copy.deepcopy(messages)) or _text_message('complete'), 10, 2, 0)
        chat, hub, shown = self.make_chat(model)
        hub.submit('first', 'first')
        initial = hub._chat_batch(hub.inbox.get_nowait())
        original = chat.p7_experience_hints_context

        def preparing(*args, **kwargs):
            hub.submit('[sticker: fictional/hello]', 'second')
            hub.submit('last line', 'third')
            return original(*args, **kwargs)

        chat.p7_experience_hints_context = preparing
        self.assertEqual(chat.send(str(initial), user_events=initial.user_events), 'complete')
        self.assertEqual(len(prompts), 1)
        content = prompts[0][-1]['content']
        self.assertEqual([part['text'] for part in content],
                         ['first', '[sticker: fictional/hello]', 'last line'])
        users = [row for row in self.store.read('test/chat.jsonl') if row['role'] == 'user']
        self.assertEqual([row['message_id'] for row in users], ['first', 'second', 'third'])
        received = {row['message_id']: row['time'] for row in self.store.read('test/incoming-submissions.jsonl')
                    if row['state'] == 'received'}
        self.assertEqual([row['time'] for row in users], [received[row['message_id']] for row in users])
        snapshots = [json.loads(p.read_text(encoding='utf-8'))
                     for p in (self.store.root / 'test/request-snapshots').glob('*.json')]
        sent = [row for row in snapshots if row['sent']]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['message_ids'], ['first', 'second', 'third'])

    def test_picture_received_before_dispatch_keeps_native_image_and_text_order(self):
        self.cfg.provider['input_modalities'] = ['text', 'image']
        self.cfg.provider['max_input_tokens'] = 20000
        prompts = []
        model = lambda messages, **kw: (prompts.append(copy.deepcopy(messages)) or _text_message('seen'), 10, 2, 0)
        chat, hub, shown = self.make_chat(model)
        media_dir = self.store.root / 'test/media'
        media_dir.mkdir(parents=True, exist_ok=True)
        (media_dir / 'fake.png').write_bytes(b'fictional image')
        media = {'id': 'photo', 'filename': 'fake.png', 'mime': 'image/png'}
        hub.inbox.put(('second picture', media, None, 'picture', False))
        hub.inbox.put(('compare these', None, None, 'caption', False))
        chat.send('first picture')
        parts = prompts[0][-1]['content']
        self.assertEqual([part['type'] for part in parts], ['text', 'text', 'image_url', 'text'])
        self.assertEqual(parts[-1]['text'], 'compare these')

    def test_generation_time_supplement_discards_old_draft_and_unexecuted_tool(self):
        prompts = []

        def model(messages, **kwargs):
            prompts.append(copy.deepcopy(messages))
            if len(prompts) == 1:
                hub.submit('actually just talk', 'supplement')
                return _tool_message(('old', 'send_message', {'text': 'obsolete', 'done': True})), 10, 2, 0
            return _text_message('answer to both'), 10, 2, 0

        chat, hub, shown = self.make_chat(model)
        self.assertEqual(chat.send('hello'), 'answer to both')
        self.assertEqual(len(prompts), 2)
        self.assertNotIn('obsolete', str(prompts[1]))
        self.assertEqual(prompts[1][-1]['content'], 'hello\nactually just talk')
        self.assertFalse(any(row.get('tool') == 'send_message' for row in self.store.read('test/tools.jsonl')))
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl') if r['role'] == 'assistant'],
                         ['answer to both'])

    def test_interruption_after_delivered_bubble_preserves_it(self):
        prompts = []

        def model(messages, **kwargs):
            prompts.append(copy.deepcopy(messages))
            return ((_tool_message(('first', 'send_message', {'text': 'delivered', 'done': False}))
                     if len(prompts) == 1 else _text_message('new answer')), 10, 2, 0)

        chat, hub, shown = self.make_chat(model)

        def output(value):
            shown.append(value)
            if str(value).startswith('Test: delivered'):
                hub.submit('my interruption', 'interrupt')

        chat.output = output
        self.assertEqual(chat.send('hello'), 'new answer')
        self.assertIn('delivered', str(prompts[1]))
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl') if r['role'] == 'assistant'],
                         ['delivered', 'new answer'])

    def test_stop_during_model_call_prevents_its_tool_execution(self):
        def model(messages, **kwargs):
            chat.user_stop.set()
            return _tool_message(('old', 'send_message', {'text': 'must not send'})), 10, 2, 0

        chat, hub, shown = self.make_chat(model)
        with self.assertRaises(RequestFailed):
            chat.send('hello')
        self.assertFalse(any(r['role'] == 'assistant' for r in self.store.read('test/chat.jsonl')))
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'failed')

    def test_stop_while_waiting_for_supplement_does_not_publish_old_draft(self):
        chat, hub, shown = self.make_chat(lambda *a, **k: (_text_message('obsolete'), 10, 2, 0))
        chat.claim_prepared_input = lambda: None
        chat.steer_pending = lambda: True

        def stop_in_wait():
            chat.user_stop.set()
            return None

        chat.claim_steer = stop_in_wait
        with self.assertRaises(RequestFailed):
            chat.send('hello')
        self.assertFalse(any(r['role'] == 'assistant' for r in self.store.read('test/chat.jsonl')))

    def test_preparation_does_not_consume_control_actions(self):
        chat, hub, shown = self.make_chat(lambda *a, **k: (_text_message('ok'), 10, 2, 0))
        action = ChatAction('request_reply', {})
        hub.inbox.put(action)
        self.assertIsNone(hub.claim_prepared_input())
        self.assertIs(hub.inbox.get_nowait(), action)
        hub.request_reply()
        hub.request_reply()
        self.assertEqual(hub.inbox.qsize(), 1)

    def test_retry_resumes_checkpoint_without_replaying_confirmed_side_effect(self):
        from veil.core.veil_agent import _ToolExecution
        prompts = []
        execute = Mock(return_value=_ToolExecution('saved', '成功', 'file'))
        calls = iter([
            _tool_message(('write', 'profile_append', {'text': 'fictional fact'})),
            RuntimeError('provider unavailable'),
            _tool_message(('write-again', 'profile_append', {'text': 'fictional fact'})),
            _text_message('the file was already saved'),
        ])

        def model(messages, **kwargs):
            prompts.append(copy.deepcopy(messages))
            result = next(calls)
            if isinstance(result, Exception):
                raise result
            return result, 10, 2, 0

        chat, hub, shown = self.make_chat(model)
        chat._execute_tool_call = execute
        inputs = iter(['save a fact', ChatAction('request_reply', {}), '/quit'])
        run_chat(chat, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
        self.assertEqual(execute.call_count, 1)
        self.assertTrue(any('already completed' in str(message) for message in prompts[-1]))
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl') if r['role'] == 'user'],
                         ['save a fact'])
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'replied')

    def test_regeneration_keeps_old_execution_fact_without_repeating_it(self):
        from veil.core.veil_agent import _ToolExecution
        execute = Mock(return_value=_ToolExecution('saved', '成功', 'file'))
        calls = iter([
            _tool_message(('write', 'profile_append', {'text': 'fictional fact'})),
            _text_message('old wording'),
            _tool_message(('repeat', 'profile_append', {'text': 'fictional fact'})),
            _text_message('new wording about the same saved fact'),
        ])
        chat, hub, shown = self.make_chat(lambda *a, **k: (next(calls), 10, 2, 0))
        chat._execute_tool_call = execute
        chat.send('save a fact')
        parent, removed = chat.prepare_regeneration(chat.last_reply_message_id)
        chat.send(parent['content'], persist_user=False,
                  regeneration_parent_message_id=parent['message_id'], force_reply=True)
        chat.finish_regeneration(removed)
        self.assertEqual(execute.call_count, 1)
        reopened = Chat(self.cfg, self.store, Budget(self.store), Mock())
        self.assertNotIn('old wording', str(reopened.history))
        self.assertIn('new wording', str(reopened.history))


if __name__ == '__main__':
    unittest.main()
