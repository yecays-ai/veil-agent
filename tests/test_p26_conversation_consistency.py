import copy
import json
import unittest
from dataclasses import replace
from threading import Event, Thread
from unittest.mock import Mock, patch

from veil.chat import request_context
from tests import test_free_reply as helpers
from tests.timeline_support import timeline_texts, without_time
from tests.test_free_reply import _text_message, _tool_message
from veil.core.veil_agent import ActivityState, Budget, Chat, RequestFailed, run_chat
from veil.server.web_agent import ChatAction, Hub


def _fact_edit(text):
    return {'section': 'facts', 'ops': [{'op': 'add', 'text': text}]}


class ConversationConsistencyTests(unittest.TestCase):
    setUp = helpers.FreeReplyTests.setUp

    def make_chat(self, model):
        shown = []
        chat = Chat(self.cfg, self.store, Budget(self.store), model, output=shown.append)
        hub = Hub('Test', ActivityState(self.store.root / 'test/state.json'),
                  media_root=self.store.root / 'test/media')
        hub.chat = chat
        chat.claim_steer = hub.claim_steer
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
        original = request_context.background_context
        queued = False

        def preparing(*args, **kwargs):
            nonlocal queued
            if not queued:
                queued = True
                hub.submit('[sticker: fictional/hello]', 'second')
                hub.submit('last line', 'third')
            return original(*args, **kwargs)

        with patch.object(request_context, 'background_context', side_effect=preparing):
            self.assertEqual(chat.send(str(initial), user_events=initial.user_events), 'complete')
        self.assertEqual(len(prompts), 1)
        content = prompts[0][-1]['content']
        self.assertEqual(timeline_texts(content),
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

    def test_plain_followup_refits_old_history_before_next_dispatch(self):
        self.cfg = replace(self.cfg, tools={'enabled': False})
        self.cfg.provider['max_input_tokens'] = 6000
        for index in range(8):
            self.store.append('test/chat.jsonl', {'role':'user','content':f'Old round {index}: ' + 'x' * 1200})
            self.store.append('test/chat.jsonl', {'role':'assistant','content':'Old answer '+str(index)})
        prompts = []
        def reply(messages, **kwargs):
            prompts.append(copy.deepcopy(messages))
            if len(prompts)==1:
                self.assertEqual(hub.submit('A new detail: ' + 'y' * 4500, 'second'),'accepted')
                return 'Obsolete draft', 120, 10, 0
            return 'Updated reply', 150, 10, 0

        chat, hub, _ = self.make_chat(reply)
        self.assertFalse(chat.tool_mode)
        self.assertEqual(chat.send('First message', message_id='first'), 'Updated reply')
        first, second = prompts
        self.assertIn('First message',str(second[-1]['content']))
        self.assertIn('A new detail',str(second[-1]['content']))
        self.assertLess(sum('Old round' in str(m.get('content')) for m in second),
                        sum('Old round' in str(m.get('content')) for m in first))
        self.assertFalse(any(row['content']=='Obsolete draft' for row in self.store.read('test/chat.jsonl')))

    def test_both_submission_paths_persist_only_one_row_per_id(self):
        prompts = []
        chat, hub, _ = self.make_chat(lambda messages, **kw:
            (prompts.append(copy.deepcopy(messages)) or _text_message('done'), 10, 2, 0))
        hub.submit('First line', 'first')
        initial=hub._chat_batch(hub.inbox.get_nowait())
        first=initial.user_events[0]
        self.assertEqual(chat.send(str(initial), user_events=[first, dict(first)]), 'done')
        self.assertEqual(timeline_texts(prompts[0][-1]['content']), 'First line')
        hub.submit('Second line', 'second')
        steer=hub._chat_batch(hub.inbox.get_nowait())
        steer.user_events.append(dict(steer.user_events[0]))
        chat.accept_steer(steer, 'owner-request')
        users=[row for row in self.store.read('test/chat.jsonl') if row['role']=='user']
        self.assertEqual([row['message_id'] for row in users], ['first','second'])
        receipts=self.store.read('test/incoming-submissions.jsonl')
        for mid in ('first','second'):
            self.assertEqual([row['state'] for row in receipts if row.get('message_id')==mid],
                             ['received','processing','committed'])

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

    def test_input_during_refreshed_context_still_joins_first_dispatch(self):
        for tools_enabled in (True, False):
            with self.subTest(tools_enabled=tools_enabled):
                self.cfg = replace(self.cfg, tools={'enabled': tools_enabled, 'max_steps': 20 if tools_enabled else 1})
                prompts = []
                chat, hub, shown = self.make_chat(
                    lambda messages, **kw: (prompts.append(copy.deepcopy(messages))
                                          or (_text_message('complete') if tools_enabled else 'complete'), 10, 2, 0))
                self.assertEqual(chat.tool_mode, tools_enabled)
                original = request_context.background_context
                queries = []

                def background(config, text, history):
                    queries.append(text)
                    if len(queries) < 3:
                        hub.submit('second' if len(queries) == 1 else 'third',
                                   'second' if len(queries) == 1 else 'third')
                    return original(config, text, history)

                with patch.object(request_context, 'background_context', side_effect=background):
                    chat.send('first')
                self.assertEqual(len(prompts), 1)
                self.assertEqual(queries, ['first', 'first\nsecond', 'first\nsecond\nthird'])
                self.assertIn('third', str(prompts[0][-1]['content']))
                self.assertTrue(hub.inbox.empty())

    def test_composing_without_queued_message_waits_before_dispatch_or_delivery(self):
        for phase in ('preparing', 'generating'):
            for state in ('composing', 'transcribing'):
                with self.subTest(phase=phase, state=state):
                    prompts, seen_while_active = [], []
                    finished = Event()
                    active = [False]

                    def signal(value):
                        active[0] = value
                        if state == 'composing':
                            hub.set_composing(value)
                        else:
                            with hub.cond:
                                hub.transcribing_voice = value
                                hub.cond.notify_all()

                    def model(messages, **kwargs):
                        prompts.append(copy.deepcopy(messages))
                        if phase == 'generating' and len(prompts) == 1:
                            signal(True)
                        else:
                            seen_while_active.append(active[0])
                        return _text_message('obsolete' if len(prompts) == 1 and phase == 'generating' else 'complete'), 10, 2, 0

                    chat, hub, shown = self.make_chat(model)
                    original = request_context.background_context
                    signaled = False

                    def prepare(*args, **kwargs):
                        nonlocal signaled
                        if phase == 'preparing' and not signaled:
                            signaled = True
                            signal(True)
                        return original(*args, **kwargs)

                    def complete_input():
                        hub.submit('supplement', 'supplement-' + phase + '-' + state)
                        signal(False)
                        finished.set()

                    worker = Thread(target=complete_input)

                    def wait(**kwargs):
                        if worker.ident is None:
                            worker.start()
                        return Hub._wait_for_complete_expression(hub, **kwargs)

                    hub._wait_for_complete_expression.side_effect = wait
                    try:
                        with patch.object(request_context, 'background_context', side_effect=prepare):
                            self.assertEqual(chat.send('first'), 'complete')
                    finally:
                        if worker.ident is not None:
                            worker.join(3)
                    self.assertTrue(finished.is_set())
                    self.assertFalse(worker.is_alive())
                    self.assertFalse(any(seen_while_active))
                    self.assertIn('supplement', str(prompts[-1][-1]['content']))
                    self.assertEqual(len(prompts), 1 if phase == 'preparing' else 2)
                    self.assertFalse(any(r.get('content') == 'obsolete' for r in self.store.read(chat.path)))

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
        self.assertEqual(without_time(prompts[1][-1]['content']), 'hello\nactually just talk')
        self.assertFalse(any(row.get('tool') == 'send_message' for row in self.store.read('test/tools.jsonl')))
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl') if r['role'] == 'assistant'],
                         ['answer to both'])

    def test_relationship_capture_gets_the_real_supplement_source(self):
        self.cfg = replace(self.cfg, profile={'file': 'learned-context.json', 'learned': True},
                           tool_aliases={'profile_edit': 'jot_about_lan'})
        self.cfg.provider['max_input_tokens'] = 32000
        sources = []

        def model(messages, **kwargs):
            self.assertIn('jot_about_lan', {tool['function']['name'] for tool in kwargs['tools']})
            sources.append([m['content'].splitlines()[-1] for m in messages
                            if m['role'] == 'system' and 'Current user message references' in m['content']])
            if len(sources) == 1:
                hub.submit('以后别猜我的心情，直接问。', 'source-later')
            return _text_message('好。'), 10, 2, 0

        chat, hub, _shown = self.make_chat(model)
        chat.send('早。', message_id='source-first')
        self.assertEqual(sources, [
            ['Current user message references, earliest first: chat:source-first'],
            ['Current user message references, earliest first: chat:source-first, chat:source-later'],
        ])
        self.assertEqual([r['message_id'] for r in self.store.read(chat.path) if r['role'] == 'user'],
                         ['source-first', 'source-later'])

    def test_supplement_at_last_tool_step_keeps_input_but_never_publishes_old_draft(self):
        self.cfg = replace(self.cfg, tools={'enabled': True, 'max_steps': 1})

        def model(*args, **kwargs):
            hub.submit('actually just talk', 'supplement')
            return _text_message('obsolete'), 10, 2, 0

        chat, hub, shown = self.make_chat(model)
        with self.assertRaisesRegex(RequestFailed, '已保留补充'):
            chat.send('hello', message_id='first')
        self.assertEqual([(row['role'], row['content']) for row in self.store.read(chat.path)],
                         [('user', 'hello'), ('user', 'actually just talk')])
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'failed')

    def test_supplement_keeps_user_input_when_private_context_no_longer_fits(self):
        self.cfg = replace(self.cfg, tools={'enabled': False})
        calls = []

        def model(messages, **kwargs):
            calls.append(copy.deepcopy(messages))
            if len(calls) == 1:
                return 'Sure.<heart>Still thinking about the blue paint.</heart>', 120, 12, 0
            if len(calls) == 2:
                hub.submit('One more thing: bring a brush.', 'brush')
                return 'Old draft.', 120, 12, 0
            return 'Brush, got it.', 120, 12, 0

        chat, hub, _ = self.make_chat(model)
        chat.send('Help with a painting.')
        estimate = request_context.estimate_request_tokens

        def limited(messages, *args, **kwargs):
            text = str(messages)
            if 'bring a brush' in text and (
                'Still thinking about the blue paint.' in text
                or 'A new message changes the conversation' in text
            ):
                return self.cfg.provider['max_input_tokens'] + 1
            return estimate(messages, *args, **kwargs)

        with patch.object(request_context, 'estimate_request_tokens', side_effect=limited):
            self.assertEqual(chat.send('Before we start.', message_id='first'), 'Brush, got it.')
        self.assertIn('Still thinking about the blue paint.', str(calls[1]))
        self.assertIn('bring a brush', str(calls[2]))
        self.assertNotIn('Still thinking about the blue paint.', str(calls[2]))
        self.assertNotIn('Old draft.', str(self.store.read(chat.path)))

    def test_plain_chat_second_supplement_never_publishes_either_old_draft(self):
        self.cfg = replace(self.cfg, tools={'enabled': False})
        prompts = []

        def model(messages, **kwargs):
            self.assertIsNone(kwargs.get('tools'))
            prompts.append(copy.deepcopy(messages))
            if len(prompts) <= 2:
                hub.submit(f'supplement {len(prompts)}', f'input-{len(prompts)}')
                return 'obsolete', 10, 2, 0
            return 'all caught up', 10, 2, 0

        chat, hub, shown = self.make_chat(model)
        self.assertFalse(chat.tool_mode)
        self.assertEqual(chat.send('hello', message_id='first'), 'all caught up')
        self.assertEqual(len(prompts), 3)
        for extra in ('supplement 1', 'supplement 2'):
            self.assertIn(extra, str(prompts[-1][-1]))
        self.assertNotIn('obsolete', str(prompts[-1]))
        self.assertEqual([(row['role'], row['content']) for row in self.store.read(chat.path)],
                         [('user', 'hello'), ('user', 'supplement 1'), ('user', 'supplement 2'),
                          ('assistant', 'all caught up')])
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'replied')
        charges = self.store.read('costs.jsonl')
        dispatched = [row['id'] for row in charges if row['type'] == 'dispatch']
        self.assertEqual(len(set(dispatched)), 3)
        self.assertEqual([row['id'] for row in charges if row['type'] == 'settle'], dispatched)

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
        chat.steer_pending = lambda: True

        def stop_in_wait():
            chat.user_stop.set()
            return None

        attempts=iter((False,True))
        chat.claim_steer = lambda: stop_in_wait() if next(attempts,True) else None
        with self.assertRaises(RequestFailed):
            chat.send('hello')
        self.assertFalse(any(r['role'] == 'assistant' for r in self.store.read('test/chat.jsonl')))

    def test_preparation_does_not_consume_control_actions(self):
        chat, hub, shown = self.make_chat(lambda *a, **k: (_text_message('ok'), 10, 2, 0))
        action = ChatAction('request_reply', {})
        hub.inbox.put(action)
        self.assertIsNone(hub.claim_steer())
        self.assertIs(hub.inbox.get_nowait(), action)
        hub.request_reply()
        hub.request_reply()
        self.assertEqual(hub.inbox.qsize(), 1)

    def test_retry_resumes_checkpoint_without_replaying_confirmed_side_effect(self):
        from veil.core.agent_types import _ToolExecution
        prompts = []
        execute = Mock(return_value=_ToolExecution('saved', '成功', 'file'))
        calls = iter([
            _tool_message(('write', 'profile_edit', _fact_edit('fictional fact'))),
            RuntimeError('provider unavailable'),
            _tool_message(('write-again', 'profile_edit', _fact_edit('fictional fact'))),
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

    def test_request_reply_rechecks_stickers_without_saving_twice(self):
        from veil.chat.stickers import StickerLibrary

        svg = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><circle r="4"/></svg>'
        save = {'pack': 'demo', 'add': 'dot', 'svg': svg}
        listing = {'pack': 'demo'}
        look = {'pack': 'demo', 'look': 'dot'}
        calls = iter([
            _tool_message(('save', 'stickers', save), ('list', 'stickers', listing), ('look', 'stickers', look)),
            RuntimeError('provider unavailable'),
            _tool_message(('retry-save', 'stickers', save),
                          ('retry-list', 'stickers', listing), ('retry-look', 'stickers', look)),
            _text_message('I checked the pack'),
        ])
        prompts = []

        def model(messages, **kwargs):
            prompts.append(copy.deepcopy(messages))
            result = next(calls)
            if isinstance(result, Exception):
                raise result
            return result, 10, 2, 0

        chat, _, shown = self.make_chat(model)
        chat.sticker_library = StickerLibrary(self.root / 'stickers')
        inputs = iter(['check my stickers', ChatAction('request_reply', {}), '/quit'])
        run_chat(chat, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)

        results = {row['tool_call_id']: row['content'] for row in prompts[-1] if row['role'] == 'tool'}
        self.assertIn('Pack demo, 1 stickers.', results['retry-list'])
        self.assertIn('SVG source of demo/dot:', results['retry-look'])
        self.assertIn('side effect was already completed', results['retry-save'])
        self.assertEqual(chat.sticker_library.names('demo'), ('demo', ['dot']))
        successful = [row['side_effect'] for row in self.store.read('test/tools.jsonl')
                      if row.get('tool') == 'stickers' and row.get('state') == '成功']
        self.assertEqual(successful, [True, False, False, False, False])

    def test_reopened_request_reply_does_not_replay_when_old_checkpoint_is_unrelated(self):
        from veil.core.agent_types import _ToolExecution
        execute = Mock(return_value=_ToolExecution('saved', '\u6210\u529f', 'file'))
        args = _fact_edit('fictional record')
        initial = iter([_tool_message(('write', 'profile_edit', args)),
                        RuntimeError('provider unavailable')])

        def model(messages, **kwargs):
            result = next(initial)
            if isinstance(result, Exception):
                raise result
            return result, 10, 2, 0

        chat, _, _ = self.make_chat(model)
        chat._execute_tool_call = execute
        chat.investigation.record('separate unfinished task', 'old-request', 'profile_edit',
                                  _fact_edit('unrelated'), '\u6210\u529f', 'other file', 'saved')
        chat.investigation.interrupt('tool_failure', 'old-request')
        with self.assertRaises(RequestFailed):
            chat.send('save the current fact')
        self.assertEqual(chat.investigation.read()['request_id'], 'old-request')

        actions = iter([_tool_message(('again', 'profile_edit', args)),
                        _text_message('the current fact was already saved')])
        reopened, _, shown = self.make_chat(lambda *a, **k: (next(actions), 10, 2, 0))
        reopened._execute_tool_call = execute
        inputs = iter([ChatAction('request_reply', {}), '/quit'])
        run_chat(reopened, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'replied')
        self.assertEqual(reopened.investigation.read()['request_id'], 'old-request')

    def test_failed_retry_updates_only_matching_investigation(self):
        def failing_model(*_args, **_kwargs):
            raise RuntimeError('fictional provider failure')

        chat, _, _ = self.make_chat(failing_model)
        checkpoint = chat.investigation
        checkpoint.record('unfinished fixture', 'original-request', 'read_text_file',
                          {'path': 'fixture.txt'}, '成功', 'fixture.txt', 'fixture evidence')
        with self.assertRaises(RequestFailed):
            chat.send('someone else', persist_user=False, force_reply=True,
                      retry_of_request_id='different-request')
        self.assertEqual(checkpoint.read()['status'], 'active')
        with self.assertRaises(RequestFailed):
            chat.send('requested continuation', persist_user=False, force_reply=True,
                      retry_of_request_id='original-request')
        stored = checkpoint.read()
        self.assertEqual(stored['request_id'], 'original-request')
        self.assertEqual(stored['status'], 'interrupted')
        self.assertEqual(stored['reason'], 'tool_failure')

    def test_regeneration_keeps_old_execution_fact_without_repeating_it(self):
        from veil.core.agent_types import _ToolExecution
        execute = Mock(return_value=_ToolExecution('saved', '成功', 'file'))
        calls = iter([
            _tool_message(('write', 'profile_edit', _fact_edit('fictional fact'))),
            _text_message('old wording'),
            _tool_message(('repeat', 'profile_edit', _fact_edit('fictional fact'))),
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

    def test_request_reply_after_new_conversation_does_not_resume_or_close_old_failure(self):
        from veil.core.agent_types import _ToolExecution
        calls = iter([
            _tool_message(('write', 'profile_edit', _fact_edit('old failed task'))),
            RuntimeError('fictional provider failure'),
            _text_message('a fresh reply'),
        ])
        prompts = []

        def model(messages, **kwargs):
            prompts.append(copy.deepcopy(messages))
            result = next(calls)
            if isinstance(result, Exception):
                raise result
            return result, 10, 2, 0

        chat, hub, shown = self.make_chat(model)
        chat._execute_tool_call = Mock(return_value=_ToolExecution('saved', '成功', 'file'))
        inputs = iter(['old failed task', '/new', ChatAction('request_reply', {}), '/quit'])
        run_chat(chat, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
        self.assertNotIn('continue investigation', str(prompts[-1]))
        self.assertIn('Lan pressed Request Reply.', str(prompts[-1]))
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'failed')
        self.assertEqual(chat.investigation.read()['goal'], 'old failed task')

    def test_repeated_regeneration_checks_all_versions_even_after_restart(self):
        from veil.core.agent_types import _ToolExecution
        execute = Mock(return_value=_ToolExecution('saved', '成功', 'file'))
        calls = iter([
            _tool_message(('a', 'profile_edit', _fact_edit('fact A'))), _text_message('version one'),
            _tool_message(('b', 'profile_edit', _fact_edit('fact B'))), _text_message('version two'),
            _tool_message(('a-again', 'profile_edit', _fact_edit('fact A'))), _text_message('version three'),
        ])
        model = lambda *a, **k: (next(calls), 10, 2, 0)
        chat, hub, shown = self.make_chat(model)
        chat._execute_tool_call = execute
        chat.send('save facts')
        for _ in range(2):
            chat, hub, shown = self.make_chat(model)
            chat._execute_tool_call = execute
            parent, removed = chat.prepare_regeneration(chat.history_events[-1]['message_id'])
            inputs = iter([ChatAction('regenerate', {'user': parent, 'remove_ids': removed}), '/quit'])
            run_chat(chat, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
        self.assertEqual(execute.call_count, 2)
        self.assertEqual([json.loads(c.args[0].function.arguments)['ops'][0]['text'] for c in execute.call_args_list],
                         ['fact A', 'fact B'])
        self.assertNotIn('version one', str(chat.history))
        self.assertNotIn('version two', str(chat.history))
        self.assertIn('version three', str(chat.history))

    def test_regeneration_restores_all_text_sticker_and_image_parts(self):
        self.cfg.provider['input_modalities'] = ['text', 'image']
        self.cfg.provider['max_input_tokens'] = 20000
        prompts = []
        chat, hub, shown = self.make_chat(
            lambda messages, **kw: (prompts.append(copy.deepcopy(messages)) or _text_message('answer'), 10, 2, 0))
        media_dir = self.store.root / 'test/media'
        media_dir.mkdir(parents=True, exist_ok=True)
        (media_dir / 'fake.png').write_bytes(b'fictional image')
        events = [
            {'content': 'compare this', 'message_id': 'one',
             'media': {'id': 'photo', 'filename': 'fake.png', 'mime': 'image/png'}},
            {'content': '[sticker: fictional/hello]', 'message_id': 'two'},
            {'content': 'and the lower right corner', 'message_id': 'three'},
        ]
        chat.send('compare this\n[sticker: fictional/hello]\nand the lower right corner', user_events=events)
        original_parts = prompts[0][-1]['content']
        for _ in range(2):
            parent, removed = chat.prepare_regeneration(chat.last_reply_message_id)
            inputs = iter([ChatAction('regenerate', {'user': parent, 'remove_ids': removed}), '/quit'])
            run_chat(chat, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
            self.assertEqual(prompts[-1][-1]['content'], original_parts)
            self.assertEqual(sum(m['role'] == 'user' for m in prompts[-1]), 1)
        self.assertEqual([r['message_id'] for r in self.store.read(chat.path) if r['role'] == 'user'],
                         ['one', 'two', 'three'])

    def test_regeneration_keeps_photo_blocks_after_a_print_proof_and_read_receipt(self):
        from pathlib import Path
        from types import SimpleNamespace
        from veil.core.agent_types import now

        self.cfg.provider.update(input_modalities=['text', 'image'], max_input_tokens=24000)
        prompts = []

        def model(messages, **_kwargs):
            prompts.append(copy.deepcopy(messages))
            for msg in messages:
                if isinstance(msg.get('content'), list):
                    self.assertTrue(all(isinstance(block, dict) and 'type' in block for block in msg['content']))
            return _text_message('Fictional assistant reply'), 10, 2, 0

        chat, _, shown = self.make_chat(model)
        lab = Path(self.store.root) / 'fixture-lab'
        chat.tools = SimpleNamespace(lab=lab, tools=[], description='', capability_event=None)
        chat.mcp_services = Mock(config={'services': [
            {'id': 'printer', 'args': ['veil_printer_mcp.py', str(lab / 'prints')]}]})
        chat.mcp_services.schemas.return_value = []
        chat.attachment_reader = Mock(return_value={'mime': 'text/plain', 'data': b'Fictional print text'})
        media_dir = self.store.root / 'test/media'
        media_dir.mkdir(parents=True, exist_ok=True)
        (media_dir / 'fixture.png').write_bytes(b'fictional image')
        self.store.append('test/chat.jsonl', {'role': 'assistant', 'origin': 'tool_receipt',
                          'content': 'Fictional print receipt', 'print_receipt': True,
                          'print_proof_id': 'a' * 32, 'message_id': 'receipt', 'time': now()})
        chat.send('Fictional historical photo',
                  media={'id': 'fixture', 'filename': 'fixture.png', 'mime': 'image/png'})
        self.store.append('test/message-processing.jsonl',
                          {'viewed_message_ids': [chat.last_reply_message_id], 'time': now()})
        chat.send('Fictional turn to regenerate')
        parent, removed = chat.prepare_regeneration(chat.last_reply_message_id)
        inputs = iter([ChatAction('regenerate', {'user': parent, 'remove_ids': removed}), '/quit'])
        run_chat(chat, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
        sent = prompts[-1]
        self.assertIn('Private print original', str(sent))
        image = next(m for m in sent if isinstance(m.get('content'), list)
                     and any(b.get('type') == 'image_url' for b in m['content']))
        self.assertEqual(image['role'], 'user')
        self.assertNotIn('Read by', str(image))
        self.assertTrue(any(m['role'] == 'assistant' and 'Read by' in str(m.get('content')) for m in sent))

    def test_regeneration_checks_durable_unknown_operations_without_a_matching_checkpoint(self):
        from veil.autonomy.investigation_checkpoint import tool_arguments_hash
        for state in ('进行中', '结果未知', '结果不确定', '结果未确认'):
            with self.subTest(state=state):
                arguments = _fact_edit('unconfirmed fact')
                calls = iter([_text_message('old wording'),
                              _tool_message(('repeat', 'profile_edit', arguments)),
                              _text_message('check the earlier result first')])
                chat, hub, shown = self.make_chat(lambda *a, **k: (next(calls), 10, 2, 0))
                execute = Mock()
                chat._execute_tool_call = execute
                chat.send('save a fact')
                self.store.append('test/tools.jsonl', {
                    'request_id': chat.last_reply_request_id, 'call_id': 'uncertain',
                    'tool': 'profile_edit', 'state': '进行中',
                    'arguments_hash': tool_arguments_hash(json.dumps(arguments))})
                if state != '进行中':
                    self.store.append('test/tools.jsonl', {
                        'request_id': chat.last_reply_request_id, 'call_id': 'uncertain',
                        'tool': 'profile_edit', 'state': state, 'detail': 'interrupted during execution'})
                parent, removed = chat.prepare_regeneration(chat.last_reply_message_id)
                inputs = iter([ChatAction('regenerate', {'user': parent, 'remove_ids': removed}), '/quit'])
                run_chat(chat, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
                execute.assert_not_called()
                self.assertIn('check the earlier result first', str(chat.history))


if __name__ == '__main__':
    unittest.main()
