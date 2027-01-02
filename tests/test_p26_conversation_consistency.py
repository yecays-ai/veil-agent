import copy
import json
import unittest
from dataclasses import replace
from threading import Event, Thread
from unittest.mock import Mock, patch

from tests.chat_fixture import ChatTestCase, _model_script, _text_message, _tool_message
from tests.timeline_support import timeline_texts, without_time
from veil.chat import delivery as chat_delivery
from veil.chat import processing, request_context
from veil.chat import tool_dispatch as chat_dispatch
from veil.core.veil_agent import ActivityState, Budget, Chat, RequestFailed, run_chat
from veil.server.web_agent import ChatAction, ChatInput, Hub


def _fact_edit(text):
    return {'section': 'facts', 'ops': [{'op': 'add', 'text': text}]}


class ConversationConsistencyTests(ChatTestCase):
    def make_chat(self, model, **tool_options):
        shown = []
        chat = Chat(self.cfg, self.store, Budget(self.store), model, output=shown.append, **tool_options)
        hub = Hub('Test', ActivityState(self.store.root / 'test/state.json'),
                  media_root=self.store.root / 'test/media')
        hub.chat = chat
        chat.claim_steer = hub.claim_steer
        chat.steer_pending = hub.input_coordinator.steer_pending
        self.addCleanup(patch.stopall)
        patch.object(hub.input_coordinator, 'wait_for_complete_expression').start()
        return chat, hub, shown

    def test_input_arriving_during_preparation_joins_one_real_request(self):
        prompts = []
        model = lambda messages, **kw: (prompts.append(copy.deepcopy(messages)) or _text_message('complete'), 10, 2, 0)
        chat, hub, shown = self.make_chat(model)
        hub.submit('first', 'first')
        initial = hub._chat_batch(hub.input_coordinator.take())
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

    def test_unsent_attempt_is_neither_read_nor_counted(self):
        from veil.core.agent_types import RequestNotSent
        from veil.system import request_snapshots

        for enabled in (True, False):
            with self.subTest(tools=enabled):
                self.cfg = replace(self.cfg, tools={'enabled': enabled})
                chat, _, _ = self.make_chat(Mock(side_effect=RequestNotSent('offline')))
                with self.assertRaises(RequestNotSent):
                    chat.send('Try again later', message_id=f'input-{enabled}')
                reopened = Chat(self.cfg, self.store, Budget(self.store), Mock())
                self.assertFalse(processing.latest_read_message_id(reopened))
                self.assertFalse(request_snapshots.recent(self.store.root, 'test'))
                latest = request_snapshots.recent(self.store.root, 'test', include_unsent=True)[0]
                self.assertEqual((latest['steps'], latest['unsent']), (0, 1))
                self.assertFalse(any(row['sent'] for row in self.store.read('test/context-log.jsonl')))

    def test_stop_while_model_call_is_inflight_records_unknown_send_state(self):
        from concurrent.futures import Future

        from veil.system import request_snapshots

        self.cfg = replace(self.cfg, tools={'enabled': False})
        pending = Future()

        def stopped_call(messages):
            chat.user_stop.set()
            return pending

        chat, _, _ = self.make_chat(stopped_call)
        with self.assertRaises(RequestFailed):
            chat.send('Stop this request', message_id='stopped-input')
        self.assertGreater(chat.budget.totals()[2], 0)
        pending.set_result(('too late', 10, 2, 0))
        self.assertEqual(chat.budget.totals()[2], 0)
        latest = request_snapshots.recent(self.store.root, 'test', include_unsent=True)[0]
        self.assertEqual((latest['steps'], latest['unsent'], latest['unknown']), (0, 0, 1))
        self.assertIsNone(self.store.read('test/context-log.jsonl')[-1]['sent'])
        self.assertFalse(processing.latest_read_message_id(chat))

    def test_optional_background_cannot_block_a_tool_before_execution(self):
        from veil.core.facts import request_byte_size

        library = self.root / 'background.md'
        library.write_text('[core] ' + '蓝' * 150, encoding='utf-8')
        self.cfg = replace(self.cfg, background=str(library))
        prompts = []

        def model(messages, **kwargs):
            prompts.append(copy.deepcopy(messages))
            if len(prompts) == 1:
                self.assertIn('my_log', [tool['function']['name'] for tool in kwargs['tools']])
                reply = _tool_message(('lookup', 'my_log', {'view': 'capabilities'}))
                reply.content = 'x' * 300
            else:
                reply = _text_message('Done')
            return reply, request_byte_size(messages, kwargs.get('tools')) * 4 // 10, 10, 0

        chat, _, _ = self.make_chat(model)
        self.assertEqual(chat.send('first', message_id='first'), 'Done')
        first, second = prompts
        self.assertIn('[background]', str(first))
        self.assertNotIn('[background]', str(second))
        receipt, = [m for m in second if m.get('tool_call_id') == 'lookup']
        self.assertEqual(receipt['content'], 'No capability changes are recorded yet.')

    def test_tool_followup_can_drop_background_without_losing_the_receipt(self):
        from veil.core.facts import request_byte_size
        from veil.system.request_snapshots import for_request

        library = self.root / 'background.md'
        library.write_text('[core] ' + '蓝' * 700, encoding='utf-8')
        self.cfg = replace(self.cfg, background=str(library))
        prompts = []

        def model(messages, **kwargs):
            prompts.append(copy.deepcopy(messages))
            if len(prompts) == 2:
                hub.submit('Actually, send it Friday.', 'second')
            reply = _tool_message(('lookup', 'my_log', {'view': 'capabilities'})) if len(prompts) == 1 else _text_message('Updated')
            return reply, request_byte_size(messages, kwargs.get('tools')) * 4 // 10, 10, 0

        chat, hub, _ = self.make_chat(model)
        self.assertEqual(chat.send('First question', message_id='first'), 'Updated')
        _, before, after = prompts
        self.assertNotIn('[background]', str(after))
        self.assertIn('First question', str(after))
        self.assertIn('Actually, send it Friday.', str(after[-1]))
        self.assertIn(next(row for row in before if row['role'] == 'tool'), after)
        self.assertEqual(processing.latest_read_message_id(chat), 'second')
        steps = for_request(self.store.root, 'test', chat.turn.request_id)['steps']
        log = self.store.read('test/context-log.jsonl')
        self.assertEqual([row['estimated_tokens'] for row in steps],
                         [row['estimated_input_tokens'] for row in log if row['sent']])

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
                self.assertEqual(hub.submit('A new detail: ' + 'y' * 4500, 'second').status,'accepted')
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
        initial=hub._chat_batch(hub.input_coordinator.take())
        first=initial.user_events[0]
        self.assertEqual(chat.send(str(initial), user_events=[first, dict(first)]), 'done')
        self.assertEqual(timeline_texts(prompts[0][-1]['content']), 'First line')
        hub.submit('Second line', 'second')
        steer=hub._chat_batch(hub.input_coordinator.take())
        steer.user_events.append(dict(steer.user_events[0]))
        request_context.accept_steer(chat, steer, 'owner-request')
        users=[row for row in self.store.read('test/chat.jsonl') if row['role']=='user']
        self.assertEqual([row['message_id'] for row in users], ['first','second'])
        receipts=self.store.read('test/incoming-submissions.jsonl')
        for mid in ('first','second'):
            self.assertEqual([row['state'] for row in receipts if row.get('message_id')==mid],
                             ['received', 'committed'])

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
        hub.input_coordinator.enqueue(ChatInput('second picture', media, None, 'picture', persisted=False))
        hub.input_coordinator.enqueue(ChatInput('compare these', None, None, 'caption', persisted=False))
        chat.send('first picture')
        parts = prompts[0][-1]['content']
        self.assertEqual([part['type'] for part in parts], ['text', 'text', 'image_url', 'text'])
        self.assertEqual(parts[-1]['text'], 'compare these')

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
                            hub.input_coordinator.set_composing(value)
                        else:
                            with hub.cond:
                                hub.input_coordinator.set_transcribing(value)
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
                        return type(hub.input_coordinator).wait_for_complete_expression(hub.input_coordinator, **kwargs)

                    hub.input_coordinator.wait_for_complete_expression.side_effect = wait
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

    def test_response_directive_stays_before_latest_input_across_tool_and_steer(self):
        from veil.persona.persona_versions import save_peter_page

        self.cfg.models.save({'builtin_overrides': {'fake': {'max_input_tokens': 32000}}})
        directive = 'Choose words and actions independently.'
        prompts = []

        def model(messages, **kwargs):
            prompts.append(copy.deepcopy(messages))
            if len(prompts) == 1:
                return _tool_message(('lookup', 'my_log', {'view': 'capabilities'})), 100, 20, 0
            if len(prompts) == 2:
                hub.submit('A new detail', 'new-detail')
                return _text_message('obsolete answer'), 100, 20, 0
            return _text_message('Final reply'), 100, 20, 0

        chat, hub, _ = self.make_chat(model)
        save_peter_page(chat, {'action': 'save_response_directive', 'text': directive, 'previous_text': ''})
        self.assertEqual(chat.send('First question', message_id='first'), 'Final reply')
        self.assertEqual(len(prompts), 3)
        self.assertTrue(any(row['role'] == 'tool' for row in prompts[1]))
        for payload in prompts:
            self.assertEqual(sum(directive in str(row.get('content', '')) for row in payload), 1)
        self.assertIn(directive, prompts[-1][-2]['content'])
        self.assertIn('A new detail', prompts[-1][-1]['content'])
        self.assertNotIn(directive, str(self.store.read(chat.path)))

    def test_generation_time_supplement_discards_old_draft_and_unexecuted_tool(self):
        prompts = []

        def model(messages, **kwargs):
            prompts.append(copy.deepcopy(messages))
            if len(prompts) == 1:
                hub.submit('actually just talk', 'supplement')
                return _tool_message(('old', 'bubble_up', {'text': 'obsolete', 'done': True})), 10, 2, 0
            return _text_message('answer to both'), 10, 2, 0

        chat, hub, shown = self.make_chat(model)
        self.assertEqual(chat.send('hello'), 'answer to both')
        self.assertEqual(len(prompts), 2)
        self.assertNotIn('obsolete', str(prompts[1]))
        self.assertEqual(without_time(prompts[1][-1]['content']), 'hello\nactually just talk')
        self.assertFalse(any(row.get('tool') == 'bubble_up' for row in self.store.read('test/tools.jsonl')))
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl') if r['role'] == 'assistant'],
                         ['answer to both'])

    def test_relationship_capture_gets_the_real_supplement_source(self):
        self.cfg = replace(self.cfg, profile={'file': 'learned-context.json', 'learned': True})
        self.cfg.provider['max_input_tokens'] = 32000
        sources = []

        def model(messages, **kwargs):
            self.assertIn('profile_edit', {tool['function']['name'] for tool in kwargs['tools']})
            sources.append([m['content'].splitlines()[-1] for m in messages
                            if m['role'] == 'system' and 'chat:source-first' in m['content']])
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

    def test_interruption_in_a_tool_batch_preserves_only_finished_calls(self):
        planned = _tool_message(('first', 'bubble_up', {'text': 'delivered', 'done': False}),
                                ('save', 'pocket', {'action': 'owe', 'amount_cents': 150, 'reason': 'fictional'}),
                                ('last', 'bubble_up', {'text': 'old answer', 'done': True}))
        model, prompts = _model_script(planned, _text_message('new answer'))
        chat, hub, _ = self.make_chat(model)
        chat.output = lambda line: hub.submit('my interruption', 'interrupt') if str(line).startswith('Test: delivered') else None
        self.assertEqual(chat.send('hello'), 'new answer')
        messages, _ = prompts[1]
        results = {r['tool_call_id']: r['content'] for r in messages if r['role'] == 'tool'}
        self.assertIn('Sent', results['first'])
        self.assertIn('Not run', results['save'])
        self.assertIn('Not run', results['last'])
        self.assertIn('my interruption', str(messages[-1]['content']))
        self.assertFalse(any(r['tool'] == 'pocket' for r in self.store.read('test/tools.jsonl')))
        self.assertEqual([r['content'] for r in self.store.read(chat.path)], ['hello', 'delivered', 'my interruption', 'new answer'])

    def test_supplement_during_second_request_stops_old_tools_but_keeps_first_bubble(self):
        def model(messages, **kwargs):
            if not chat.turn.sent_messages:
                return _tool_message(('first', 'bubble_up', {'text': 'sent', 'done': False})), 10, 2, 0
            if 'chat:extra' not in str(messages):
                hub.submit('changed my mind', 'extra')
                return _tool_message(('fav', 'nudge', {'action': 'favorite', 'favorite': True, 'message_id': 'chat:first'}),
                                     ('old', 'bubble_up', {'text': 'obsolete', 'done': True})), 10, 2, 0
            self.assertNotIn('obsolete', str(messages))
            return _text_message('updated'), 10, 2, 0

        chat, hub, _ = self.make_chat(model)
        chat.send('first', message_id='first')
        replies = [r for r in self.store.read(chat.path) if r['role'] == 'assistant']
        self.assertEqual([(r['content'], r['input_message_ids']) for r in replies], [('sent', ['first']), ('updated', ['extra'])])
        self.assertEqual({r['tool'] for r in self.store.read('test/tools.jsonl')}, {'bubble_up'})

    def test_regenerate_only_the_group_answered_after_interruption(self):
        from veil.chat import message_actions
        from veil.core.agent_types import UserError

        model, prompts = _model_script(_tool_message(('a', 'bubble_up', {'text': 'first answer', 'done': False})),
                                       _text_message('second answer\nsecond part'), _text_message('replacement'))
        chat, hub, _ = self.make_chat(model)
        chat.output = lambda line: hub.submit('extra', 'extra') if str(line).startswith('Test: first answer') else None
        chat.send('first', message_id='first')
        reopened, _, _ = self.make_chat(model)
        first, second, last = [r for r in reopened.history_events if r['role'] == 'assistant']
        with self.assertRaises(UserError):
            processing.prepare_regeneration(reopened, first['message_id'])
        request = processing.prepare_regeneration(reopened, second['message_id'])
        self.assertEqual([r['message_id'] for r in request['replaced_replies']], [second['message_id'], last['message_id']])
        reopened.send(**request)
        self.assertIn('first answer', str(prompts[-1]))
        self.assertNotIn('second answer', str(prompts[-1]))
        self.assertEqual([r['content'] for r in self.store.read(chat.path)], ['first', 'first answer', 'extra', 'replacement'])
        message_actions.delete_messages(reopened, ['first'])
        latest = self.store.read(chat.path)[-1]
        self.assertEqual(processing.prepare_regeneration(reopened, latest['message_id'])['text'], 'extra')

    def test_reaction_to_the_first_message_cannot_hide_an_empty_reply_to_the_next(self):
        reaction = {'action': 'react', 'message_id': 'chat:first', 'emoji': '✨'}
        model, requests = _model_script(_tool_message(('react', 'nudge', reaction)), _text_message(''))
        chat, hub, _ = self.make_chat(model)
        chat.interaction_updated = lambda _: hub.submit('new question', 'extra')
        with self.assertRaisesRegex(RequestFailed, '空内容'):
            chat.send('first', message_id='first')
        self.assertIn('new question', str(requests[-1][0]))
        reopened, _, _ = self.make_chat(model)
        batches = processing.processing_batches(reopened)
        self.assertEqual((batches['first']['state'], batches['extra']['state']), ('replied', 'failed'))
        self.assertEqual(processing.latest_read_message_id(reopened), 'extra')

    def test_stopping_between_plain_bubbles_keeps_only_the_committed_prefix(self):
        model, _ = _model_script(_text_message('one\ntwo\nthree'))
        chat, hub, _ = self.make_chat(model)
        save = chat_delivery.save_message

        def stop_after_save(*args):
            save(*args)
            chat.user_stop.set()

        with patch.object(chat_delivery, 'save_message', stop_after_save):
            self.assertEqual(chat.send('start'), 'one')
        chat_delivery.emit_reply_bubbles(chat, hub.output)
        self.assertEqual([r['text'] for r in hub.events if r['kind'] == 'assistant'], ['one'])
        self.assertEqual([r['content'] for r in self.store.read(chat.path)], ['start', 'one'])

    def test_withdrawn_bubble_cannot_suppress_a_new_identical_reply(self):
        def respond(messages, **kwargs):
            results = [r['content'] for r in messages if r['role'] == 'tool']
            if not results:
                return _tool_message(('post', 'bubble_up', {'text': 'Same line', 'done': False})), 10, 2, 0
            if len(results) == 1:
                mid = results[0].split('message_id=')[1].split()[0]
                return _tool_message(('undo', 'unsend', {'message_id': mid})), 10, 2, 0
            self.assertIn('Message withdrawn', results[-1])
            return _text_message('Same line'), 10, 2, 0

        chat, _, _ = self.make_chat(respond)
        chat.send('start')
        _, old, new = self.store.read(chat.path)
        self.assertTrue(old['recalled'])
        self.assertNotEqual(old['message_id'], new['message_id'])
        self.assertEqual(new['content'], 'Same line')

    def test_multiline_tool_reply_is_not_published_again_as_final_text(self):
        text = 'first bubble\nsecond bubble'
        self.check_bubbles_after_restart(text, text, text.splitlines())

    def test_streamed_and_deferred_bubbles_keep_their_ids_after_restart(self):
        self.check_bubbles_after_restart('early bubble', 'later bubble\nlast bubble',
                                         ['early bubble', 'later bubble', 'last bubble'])

    def test_repeated_bubbles_do_not_hide_a_new_line(self):
        self.check_bubbles_after_restart('first bubble', 'first bubble\nnew bubble', ['first bubble', 'new bubble'])

    def test_unsplit_restatement_does_not_create_a_third_message(self):
        self.cfg.tools['split_bubbles'] = False
        lines = ['first bubble', 'second bubble']
        self.check_bubbles_after_restart(lines, '\n\n'.join(lines), lines)

    def test_unsplit_restatement_preserves_new_paragraphs(self):
        self.cfg.tools['split_bubbles'] = False
        new = 'second bubble\n\n  indented last bubble'
        self.check_bubbles_after_restart('first bubble', 'first bubble\n' + new, ['first bubble', new])

    def check_bubbles_after_restart(self, early, final, expected):
        from veil.server.chat_timeline import archive_search, restore_chat_timeline

        lines = [early] if isinstance(early, str) else early
        model, requests = _model_script(
            *(_tool_message((f'send{i}', 'bubble_up', {'text': part, 'done': False})) for i, part in enumerate(lines)),
            _text_message(final + '<heart>private afterthought</heart>'), _text_message('next answer'))
        chat, hub, _ = self.make_chat(model)
        chat.output = hub.output
        chat.send('start here', message_id='question')
        chat_delivery.emit_reply_bubbles(chat, hub.output)
        chat_delivery.emit_reply_bubbles(chat, hub.output)
        live = [(e['message_id'], e['text']) for e in hub.events if e['kind'] == 'assistant']
        self.assertEqual([text for _, text in live], expected)
        self.assertEqual(len(dict(live)), len(expected))

        reopened, fresh, _ = self.make_chat(model)
        restore_chat_timeline(fresh, reopened)
        restored = [e for e in fresh.events if e['kind'] == 'assistant']
        self.assertEqual([(e['message_id'], e['text']) for e in restored], live)
        _, archive = archive_search(reopened, {'q': ['bubble']})
        self.assertEqual([(e['id'], e['text']) for e in archive['items']], live[::-1])
        self.assertNotIn('private afterthought', str((hub.events, fresh.events, archive)))
        reopened.send('continue')
        for _, text in live:
            self.assertEqual(sum(text in str(m['content']) for m in requests[-1][0] if m['role'] == 'assistant'), 1)

    def test_reaction_only_note_survives_restart_without_a_public_bubble(self):
        note = 'Blue secret sunset'
        model, requests = _model_script(
            _tool_message(('react', 'nudge', {'action': 'react', 'message_id': 'chat:first', 'emoji': '✨'})),
            _text_message(f'<heart>{note}</heart>'), _text_message('next'))
        chat, _, _ = self.make_chat(model)
        self.assertEqual(chat.send('hello', message_id='first'), '')
        reopened, _, _ = self.make_chat(model)
        self.assertEqual([row['content'] for row in reopened.history_events], ['hello'])
        reopened.send('again')
        self.assertIn(note, str(requests[-1][0]))

    def test_due_reaction_to_older_input_does_not_close_the_pending_question(self):
        from datetime import datetime, timedelta

        from veil.chat import reply_cadence

        model, _ = _model_script(
            _text_message('first reply'),
            _tool_message(('later', 'reply_later', {'minutes': 1, 'note': 'check'}), ('wait', 'stay_silent', {})),
            _tool_message(('react', 'nudge', {'action': 'react', 'message_id': 'chat:first', 'emoji': '✨'})),
            _text_message(''))
        chat, _, shown = self.make_chat(model)
        chat.send('old', message_id='first')
        chat.send('new', message_id='question')
        with patch.object(reply_cadence, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.now().astimezone() + timedelta(minutes=2)
            due = chat.claim_due_reply_later()
        reply_cadence.reply_later_due(chat, due, shown.append)
        reopened, _, _ = self.make_chat(model)
        batches = processing.processing_batches(reopened)
        for key in ('question', 'reply_later:' + due['id']):
            self.assertEqual(batches[key]['state'], 'failed')
        self.assertEqual(processing.latest_read_message_id(reopened), 'question')
        self.assertIn('定时回复没有生成消息', processing.unresolved_chat_notice(reopened, batches)[1])

    def test_stop_after_earlier_bubble_leaves_only_the_supplement_unanswered(self):
        from veil.chat import message_actions
        from veil.core.agent_types import UserError

        def model(*args, **kwargs):
            if chat.turn.sent_messages:
                chat.user_stop.set()
                return _text_message('discard'), 10, 2, 0
            return _tool_message(('first', 'bubble_up', {'text': 'delivered', 'done': False})), 10, 2, 0

        chat, hub, _ = self.make_chat(model)
        chat.output = lambda value: hub.submit('extra', 'extra') if str(value).startswith('Test: delivered') else None
        with self.assertRaisesRegex(RequestFailed, '补充'):
            chat.send('first', message_id='first')
        reopened, _, _ = self.make_chat(model)
        reply = next(r for r in reopened.history_events if r['role'] == 'assistant')
        self.assertEqual(processing.latest_read_message_id(reopened), 'extra')
        self.assertEqual(processing.reply_input_batch(reopened, reply['request_id'])['message_ids'], ['extra'])
        with self.assertRaises(UserError):
            processing.prepare_regeneration(reopened, reply['message_id'])
        message_actions.recall_message(reopened, 'extra')
        self.assertEqual(processing.prepare_regeneration(reopened, reply['message_id'])['text'], 'first')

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

    def test_request_reply_after_a_first_bubble_and_another_turn_keeps_the_deferred_tool_receipt(self):
        from veil.interaction import read_interactions

        owe = {'action': 'owe', 'amount_cents': 150, 'reason': 'tea'}
        model, prompts = _model_script(
            _tool_message(('owe', 'pocket', owe), ('first', 'bubble_up', {'text': 'checking tea', 'done': False})),
            _tool_message(('later', 'reply_later', {'minutes': 5, 'note': 'confirm tea'}), ('wait', 'stay_silent', {})),
            _text_message('different topic'),
            _tool_message(('again', 'pocket', owe)),
            _text_message('tea already recorded'),
        )
        chat, _, _ = self.make_chat(model)
        chat.send('record tea', message_id='tea')
        self.assertEqual(processing.processing_batches(chat)['tea']['state'], 'replied')
        chat.send('other question', message_id='other')
        reopened, _, shown = self.make_chat(model)
        inputs = iter([ChatAction('request_reply', {}), '/quit'])
        run_chat(reopened, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
        self.assertIn('already completed', str(prompts[-1][0]))
        self.assertEqual([r['amount_cents'] for r in read_interactions(reopened) if r['kind'] == 'wallet'], [150])
        answer = self.store.read(chat.path)[-1]
        self.assertEqual(answer['input_message_ids'], ['tea'])
        self.assertEqual(processing.prepare_regeneration(reopened, answer['message_id'])['text'], 'record tea')
        self.assertEqual(processing.processing_batches(reopened)['tea']['state'], 'replied')

    def test_retry_resumes_checkpoint_without_replaying_confirmed_side_effect(self):
        from veil.core.agent_types import _ToolExecution
        execute = Mock(return_value=_ToolExecution('saved', '成功', 'file'))
        model, sent = _model_script(
            _tool_message(('write', 'profile_edit', _fact_edit('fictional fact'))),
            RuntimeError('provider unavailable'),
            _tool_message(('write-again', 'profile_edit', _fact_edit('fictional fact'))),
            _text_message('the file was already saved'),
        )

        chat, hub, shown = self.make_chat(model)
        inputs = iter(['save a fact', ChatAction('request_reply', {}), '/quit'])
        with patch.object(chat_dispatch, '_execute_tool_call', execute):
            run_chat(chat, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
        self.assertEqual(execute.call_count, 1)
        self.assertTrue(any('already completed' in str(message) for message in sent[-1][0]))
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl') if r['role'] == 'user'],
                         ['save a fact'])
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'replied')

    def test_request_reply_rechecks_stickers_without_saving_twice(self):
        from veil.chat.stickers import StickerLibrary

        svg = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><circle r="4"/></svg>'
        save = {'pack': 'demo', 'add': 'dot', 'svg': svg}
        listing = {'pack': 'demo'}
        look = {'pack': 'demo', 'look': 'dot'}
        model, sent = _model_script(
            _tool_message(('save', 'stickers', save), ('list', 'stickers', listing), ('look', 'stickers', look)),
            RuntimeError('provider unavailable'),
            _tool_message(('retry-save', 'stickers', save),
                          ('retry-list', 'stickers', listing), ('retry-look', 'stickers', look)),
            _text_message('I checked the pack'),
        )

        chat, _, shown = self.make_chat(model)
        chat.sticker_library = StickerLibrary(self.root / 'stickers')
        inputs = iter(['check my stickers', ChatAction('request_reply', {}), '/quit'])
        run_chat(chat, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)

        results = {row['tool_call_id']: row['content'] for row in sent[-1][0] if row['role'] == 'tool'}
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
        model, _ = _model_script(_tool_message(('write', 'profile_edit', args)),
                                 RuntimeError('provider unavailable'))

        chat, _, _ = self.make_chat(model)
        chat.investigation.record('separate unfinished task', 'old-request', 'profile_edit',
                                  _fact_edit('unrelated'), '\u6210\u529f', 'other file', 'saved')
        chat.investigation.interrupt('tool_failure', 'old-request')
        with patch.object(chat_dispatch, '_execute_tool_call', execute):
            with self.assertRaises(RequestFailed):
                chat.send('save the current fact')
        self.assertEqual(chat.investigation.read()['request_id'], 'old-request')

        actions = iter([_tool_message(('again', 'profile_edit', args)),
                        _text_message('the current fact was already saved')])
        reopened, _, shown = self.make_chat(lambda *a, **k: (next(actions), 10, 2, 0))
        inputs = iter([ChatAction('request_reply', {}), '/quit'])
        with patch.object(chat_dispatch, '_execute_tool_call', execute):
            run_chat(reopened, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'replied')
        self.assertEqual(processing.latest_read_message_id(reopened), self.store.read(reopened.path)[0]['message_id'])
        self.assertEqual(reopened.investigation.read()['request_id'], 'old-request')

    def test_failed_retry_updates_only_matching_investigation(self):
        def failing_model(*_args, **_kwargs):
            raise RuntimeError('fictional provider failure')

        chat, _, _ = self.make_chat(failing_model)
        checkpoint = chat.investigation
        checkpoint.record('unfinished fixture', 'original-request', 'read_notes',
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

    def test_request_reply_after_new_conversation_does_not_resume_or_close_old_failure(self):
        from veil.core.agent_types import _ToolExecution
        model, sent = _model_script(
            _tool_message(('write', 'profile_edit', _fact_edit('old failed task'))),
            RuntimeError('fictional provider failure'),
            _text_message('a fresh reply'),
        )
        chat, hub, shown = self.make_chat(model)
        inputs = iter(['old failed task', '/new', ChatAction('request_reply', {}), '/quit'])
        with patch.object(chat_dispatch, '_execute_tool_call', Mock(return_value=_ToolExecution('saved', '成功', 'file'))):
            run_chat(chat, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
        self.assertNotIn('continue investigation', str(sent[-1][0]))
        self.assertIn('Lan pressed Request Reply.', str(sent[-1][0]))
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'failed')
        self.assertEqual(chat.investigation.read()['goal'], 'old failed task')

    def test_retry_with_supplement_keeps_read_position_and_original_tool_receipt(self):
        from veil.core.agent_types import _ToolExecution
        execute = Mock(return_value=_ToolExecution('saved', '成功', 'file'))
        save = _tool_message(('save', 'profile_edit', _fact_edit('save once')))
        steps = iter([save, None, 'wait', 'retried', save, 'regenerated'])

        def model(messages, **kwargs):
            step = next(steps)
            if step is None:
                raise RuntimeError('fixture interrupted')
            if step == 'wait':
                self.assertIn('chat:question', str(messages))
                hub.submit('supplement', 'extra')
            if step == 'retried':
                self.assertIn('chat:question, chat:extra', str(messages))
            return (_text_message(step) if isinstance(step, str) else step), 10, 2, 0

        with patch.object(chat_dispatch, '_execute_tool_call', execute):
            chat, hub, shown = self.make_chat(model)
            with self.assertRaises(RequestFailed):
                chat.send('original', message_id='question')
            inputs = iter([ChatAction('request_reply', {}), '/quit'])
            run_chat(chat, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
            reopened, _, _ = self.make_chat(model)
            self.assertEqual(processing.latest_read_message_id(reopened), 'extra')
            reopened.send(**processing.prepare_regeneration(reopened, reopened.history_events[-1]['message_id']))
        execute.assert_called_once()

    def test_regeneration_preserves_supplement_and_retires_old_bubbles_at_first_delivery(self):
        prompts = []

        def model(messages, **kwargs):
            prompts.append(copy.deepcopy(messages))
            if len(prompts) == 2:
                hub.submit('later supplement', 'extra')
            if len(prompts) == 3:
                return _tool_message(('bubble', 'bubble_up', {'text': 'replacement', 'done': False})), 10, 2, 0
            if len(prompts) == 4:
                # Before the turn ends, a fresh reader must see exactly one version.
                self.assertEqual([r['content'] for r in self.store.read(chat.path) if r['role'] == 'assistant'], ['replacement'])
            return _text_message('reply ' + str(len(prompts))), 10, 2, 0

        chat, hub, _ = self.make_chat(model)
        chat.send('original query', message_id='original')
        chat.send(**processing.prepare_regeneration(chat, processing.latest_reply_message_id(chat)))
        reopened, _, _ = self.make_chat(model)
        self.assertEqual(processing.latest_read_message_id(reopened), 'extra')
        reopened.send(**processing.prepare_regeneration(reopened, reopened.history_events[-1]['message_id']))
        self.assertEqual(timeline_texts(prompts[-1][-1]['content']), ['original query', 'later supplement'])
        self.assertIn('chat:original, chat:extra', str(prompts[-1]))
        self.assertEqual(sum('later supplement' in str(m) for m in prompts[-1] if m['role'] == 'user'), 1)

    def test_deferred_regeneration_reopens_with_its_supplement_only_once(self):
        from datetime import datetime, timedelta

        from veil.chat import reply_cadence

        def model(messages, **kwargs):
            if not chat.turn.regeneration_parent_message_id:
                return _text_message('initial wording'), 10, 2, 0
            if 'chat:extra' not in str(messages):
                hub.submit('a detail', 'extra')
                return _text_message('obsolete'), 10, 2, 0
            return _tool_message(('later', 'reply_later', {'minutes': 1, 'note': 'finish later'}), ('wait', 'stay_silent', {})), 10, 2, 0

        chat, hub, _ = self.make_chat(model)
        chat.send('question', message_id='source')
        chat.send(**processing.prepare_regeneration(chat, processing.latest_reply_message_id(chat)))
        reply, prompts = _model_script(_text_message('revised'))
        reopened, _, shown = self.make_chat(reply)
        with patch.object(reply_cadence, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.now().astimezone() + timedelta(minutes=2)
            due = reopened.claim_due_reply_later()
            self.assertIsNotNone(due)
            reply_cadence.reply_later_due(reopened, due, shown.append)
            self.assertIsNone(reopened.claim_due_reply_later())
        self.assertNotIn('initial wording', str(prompts))
        self.assertIn('chat:source, chat:extra', str(prompts))
        self.assertEqual([r['content'] for r in self.store.read(chat.path)], ['question', 'a detail', 'revised'])
        self.assertEqual(processing.latest_read_message_id(reopened), 'extra')
        self.assertEqual(processing.processing_batches(reopened)['extra']['state'], 'replied')

    def test_budget_refusal_during_regeneration_keeps_original_across_restart(self):
        from veil.chat.tool_turn import ToolTurn
        from veil.core.veil_agent import BudgetExceeded

        model, _ = _model_script(_text_message('original'), _tool_message(('status', 'nudge', {'action': 'relationship_state'})))
        chat, _, _ = self.make_chat(model)
        chat.send('question', message_id='source')
        original = self.store.read(chat.path)
        with patch.object(ToolTurn, '_reserve_next_step', side_effect=BudgetExceeded('test limit')):
            with self.assertRaisesRegex(RequestFailed, '剩余预算不足'):
                chat.send(**processing.prepare_regeneration(chat, processing.latest_reply_message_id(chat)))
        self.assertEqual(self.store.read(chat.path), original)
        reopened, _, _ = self.make_chat(model)
        self.assertEqual(reopened.history_events[-1]['content'], 'original')

    def test_a_completed_bubble_cannot_cut_the_next_call_short(self):
        model, requests = _model_script(_tool_message(
            ('first', 'bubble_up', {'text': 'one', 'done': True}),
            ('next', 'bubble_up', {'text': 'two\nthree', 'done': True}),
        ))
        chat, _, _ = self.make_chat(model)
        self.assertEqual(chat.send('send all', message_id='all'), 'three')
        self.assertEqual(len(requests), 1)
        replies = [r for r in self.store.read(chat.path) if r['role'] == 'assistant']
        self.assertEqual([r['content'] for r in replies], ['one', 'two', 'three'])
        receipt = self.store.read('test/tools.jsonl')[-1]
        self.assertEqual(receipt['state'], '成功')
        self.assertNotIn(replies[0]['message_id'], receipt['detail'])
        for row in replies[1:]:
            self.assertIn(row['message_id'], receipt['detail'])

    def test_stop_between_bubbles_keeps_the_first_delivery_as_partial(self):
        model, requests = _model_script(_tool_message(('send', 'bubble_up', {'text': 'one\ntwo', 'done': True})))
        chat, _, _ = self.make_chat(model)
        chat.output = lambda line: chat.user_stop.set() if str(line) == 'Test: one' else None
        self.assertEqual(chat.send('send both', message_id='pair'), 'one')
        self.assertEqual(len(requests), 1)
        reopened, _, _ = self.make_chat(model)
        self.assertEqual([r['content'] for r in reopened.history_events], ['send both', 'one'])
        self.assertEqual(processing.processing_batches(reopened)['pair']['state'], 'replied')
        receipt = self.store.read('test/tools.jsonl')[-1]
        self.assertEqual((receipt['state'], receipt['fact_status']), ('部分完成', 'partial'))
        self.assertIn(reopened.history_events[-1]['message_id'], receipt['detail'])
        self.assertNotIn('no message was sent', receipt['detail'])

    def test_bubble_saved_before_output_failure_keeps_its_id(self):
        model, sent = _model_script(_tool_message(('send', 'bubble_up', {'text': 'first\nsecond'})), _text_message(''))
        chat, _, _ = self.make_chat(model)

        def fail_after_save(line):
            if str(line) == 'Test: first':
                raise RuntimeError('fixture output unavailable')

        chat.output = fail_after_save
        chat.send('two bubbles', message_id='pair')
        replies = [r for r in self.store.read(chat.path) if r['role'] == 'assistant']
        self.assertEqual([r['content'] for r in replies], ['first'])
        row = self.store.read('test/tools.jsonl')[-1]
        self.assertEqual(row['state'], '部分完成')
        self.assertIn(replies[0]['message_id'], row['detail'])
        self.assertIn(replies[0]['message_id'], next(m['content'] for m in sent[-1][0] if m['role'] == 'tool'))
        self.assertTrue(self.store.read('test/tool-errors.jsonl'))

    def test_tool_after_an_answered_regeneration_belongs_to_the_supplement(self):
        model, _ = _model_script(
            _text_message('original reply'),
            _tool_message(('answer', 'bubble_up', {'text': 'replacement', 'done': False})),
            _tool_message(('next', 'bubble_up', {'text': 'fresh reply', 'done': True})),
        )
        chat, hub, _ = self.make_chat(model)
        chat.send('original question', message_id='original')
        chat.output = lambda line: hub.submit('extra question', 'extra') if str(line) == 'Test: replacement' else None
        chat.send(**processing.prepare_regeneration(chat, processing.latest_reply_message_id(chat)))
        receipts = self.store.read('test/tools.jsonl')
        self.assertEqual([r.get('regeneration_parent_message_id') for r in receipts], ['original', 'original', None, None])
        self.assertEqual(self.store.read(chat.path)[-1]['input_message_ids'], ['extra'])

    def test_partial_save_after_tool_bubble_stops_without_resending(self):
        from veil.core.agent_types import UserError

        append = self.store.append
        for error, mixed in ((OSError, False), (UserError, False), (OSError, True), (UserError, True)):
            question = f'{error.__name__}-{mixed}'
            first = f'first for {question}'
            call = _tool_message(('send', 'bubble_up', {'text': first if mixed else first + '\ntwo', 'done': not mixed}))
            model, prompts = _model_script(call, _text_message('two')) if mixed else _model_script(call)
            chat, _, shown = self.make_chat(model)
            before = len(self.store.read(chat.path))

            def fail_second(path, row, *args, **kwargs):
                if path == chat.path and row.get('content') == 'two':
                    raise error('interrupted write')
                return append(path, row, *args, **kwargs)

            inputs = iter([ChatInput(question, None, message_id=question), '/quit'])
            with patch.object(self.store, 'append', side_effect=fail_second):
                run_chat(chat, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
            self.assertEqual(len(prompts), 2 if mixed else 1)
            self.assertTrue(any('只保存了部分回复' in str(line) for line in shown))
            reopened, _, _ = self.make_chat(model)
            self.assertEqual(processing.latest_read_message_id(reopened), question)
            rows = self.store.read(chat.path)[before:]
            self.assertEqual([r['content'] for r in rows], [question, first])
            receipt = self.store.read('test/tools.jsonl')[-1]
            self.assertEqual(receipt['state'], '成功' if mixed else '部分完成')
            self.assertIn(rows[-1]['message_id'], receipt['detail'])

    def test_stop_during_synthesis_does_not_replace_the_original(self):
        voice = Mock()
        model, _ = _model_script(_text_message('original'),
                                 _tool_message(('one', 'bubble_up', {'text': 'new', 'voice': True, 'done': True})))
        chat, hub, _ = self.make_chat(model, voice=voice)
        chat.send('hello', message_id='hello')
        before = self.store.read(chat.path)
        hub.busy = True
        voice.synthesize.side_effect = lambda _: hub.stop_turn() and {'id': 'synthesized'}
        with self.assertRaises(RequestFailed):
            chat.send(**processing.prepare_regeneration(chat, processing.latest_reply_message_id(chat)))
        voice.discard.assert_called_once_with({'id': 'synthesized'})
        self.assertEqual(self.store.read(chat.path), before)

    def test_truncated_regeneration_reports_the_version_actually_saved(self):
        model = Mock(side_effect=[
            (_text_message('original'), 10, 2, 0),
            (_tool_message(('one', 'bubble_up', {'text': 'replacement', 'done': False})), 10, 2, 0),
            (_text_message('cut off'), 10, 2, 0, 'length'),
        ])
        chat, _, _ = self.make_chat(model)
        chat.send('hello', message_id='hello')
        with self.assertRaisesRegex(RequestFailed, '部分新回复'):
            chat.send(**processing.prepare_regeneration(chat, processing.latest_reply_message_id(chat)))
        self.assertEqual([r['content'] for r in self.store.read(chat.path) if r['role'] == 'assistant'], ['replacement'])

    def test_repeated_regeneration_checks_all_versions_even_after_restart(self):
        from veil.core.agent_types import _ToolExecution
        execute = Mock(return_value=_ToolExecution('saved', '成功', 'file'))
        model, _ = _model_script(
            _tool_message(('a', 'profile_edit', _fact_edit('fact A'))), _text_message('version one'),
            _tool_message(('repeat-a', 'profile_edit', _fact_edit('fact A')),
                          ('b', 'profile_edit', _fact_edit('fact B'))), _text_message('version two'),
            _tool_message(('a-again', 'profile_edit', _fact_edit('fact A'))), _text_message('version three'),
        )
        chat, hub, shown = self.make_chat(model)
        with patch.object(chat_dispatch, '_execute_tool_call', execute):
            chat.send('save facts', message_id='original-facts')
            for _ in range(2):
                chat, hub, shown = self.make_chat(model)
                replaced_reply_id = chat.history_events[-1]['message_id']
                request = processing.prepare_regeneration(chat, replaced_reply_id)
                self.assertEqual(request['regeneration_parent_message_id'], 'original-facts')
                self.assertEqual([r['message_id'] for r in request['replaced_replies']], [replaced_reply_id])
                inputs = iter([ChatAction('regenerate', request), '/quit'])
                run_chat(chat, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
        self.assertEqual(execute.call_count, 2)
        self.assertEqual([json.loads(c.args[1].function.arguments)['ops'][0]['text'] for c in execute.call_args_list],
                         ['fact A', 'fact B'])
        reopened = Chat(self.cfg, self.store, Budget(self.store), Mock())
        self.assertNotIn('version one', str(reopened.history))
        self.assertNotIn('version two', str(reopened.history))
        self.assertIn('version three', str(reopened.history))

    def test_regeneration_keeps_photo_blocks_after_a_print_proof_and_read_receipt(self):
        from pathlib import Path

        from veil.core.agent_types import now
        from veil.tools.tools_agent import FilesystemTools

        self.cfg.provider.update(input_modalities=['text', 'image'], max_input_tokens=24000)
        prompts = []

        def model(messages, **_kwargs):
            prompts.append(copy.deepcopy(messages))
            for msg in messages:
                if isinstance(msg.get('content'), list):
                    self.assertTrue(all(isinstance(block, dict) and 'type' in block for block in msg['content']))
            return _text_message('Fictional assistant reply'), 10, 2, 0

        lab = Path(self.store.root) / 'fixture-lab'
        files = FilesystemTools(self.store.root.parent, self.cfg, self.store)
        files.lab = lab
        from tests.file_tool_fixture import file_tool_options
        chat, _, shown = self.make_chat(model, **file_tool_options(files))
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
        chat.send('Fictional historical photo', message_id='older-photo',
                  media={'id': 'fixture', 'filename': 'fixture.png', 'mime': 'image/png'})
        self.store.append('test/message-processing.jsonl',
                          {'viewed_message_ids': [processing.latest_reply_message_id(chat)], 'time': now()})
        events = [
            {'content': 'compare this', 'message_id': 'one',
             'media': {'id': 'second-photo', 'filename': 'fixture.png', 'mime': 'image/png'}},
            {'content': '[sticker: fictional/hello]', 'message_id': 'two'},
            {'content': 'and the lower right corner', 'message_id': 'three'},
        ]
        chat.send('compare this\n[sticker: fictional/hello]\nand the lower right corner', user_events=events)
        original_parts = prompts[-1][-1]['content']
        user_count = sum(m['role'] == 'user' for m in prompts[-1])
        for _ in range(2):
            request = processing.prepare_regeneration(chat, processing.latest_reply_message_id(chat))
            inputs = iter([ChatAction('regenerate', request), '/quit'])
            run_chat(chat, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
            sent = prompts[-1]
            self.assertEqual(sent[-1]['content'], original_parts)
            self.assertEqual(sum(m['role'] == 'user' for m in sent), user_count)
        self.assertEqual([r['message_id'] for r in self.store.read(chat.path) if r['role'] == 'user'],
                         ['older-photo', 'one', 'two', 'three'])
        self.assertIn('Private print original', str(sent))
        image = next(m for m in sent if isinstance(m.get('content'), list)
                     and any(b.get('type') == 'image_url' for b in m['content']))
        self.assertEqual(image['role'], 'user')
        self.assertNotIn('Read by', str(image))
        self.assertTrue(any(m['role'] == 'assistant' and 'Read by' in str(m.get('content')) for m in sent))

    def test_regeneration_checks_durable_unknown_operations_without_a_matching_checkpoint(self):
        from veil.core.facts import tool_arguments_hash
        for state in ('进行中', '结果未知', '结果不确定', '结果未确认'):
            with self.subTest(state=state):
                arguments = _fact_edit('unconfirmed fact')
                calls = iter([_text_message('old wording'),
                              _tool_message(('repeat', 'profile_edit', arguments)),
                              _text_message('check the earlier result first')])
                chat, hub, shown = self.make_chat(lambda *a, **k: (next(calls), 10, 2, 0))
                execute = Mock()
                with patch.object(chat_dispatch, '_execute_tool_call', execute):
                    chat.send('save a fact')
                request_id = self.store.read(chat.path)[-1]['request_id']
                self.store.append('test/tools.jsonl', {
                    'request_id': request_id, 'call_id': 'uncertain',
                    'tool': 'profile_edit', 'state': '进行中',
                    'arguments_hash': tool_arguments_hash(json.dumps(arguments))})
                if state != '进行中':
                    self.store.append('test/tools.jsonl', {
                        'request_id': request_id, 'call_id': 'uncertain',
                        'tool': 'profile_edit', 'state': state, 'detail': 'interrupted during execution'})
                request = processing.prepare_regeneration(chat, processing.latest_reply_message_id(chat))
                inputs = iter([ChatAction('regenerate', request), '/quit'])
                with patch.object(chat_dispatch, '_execute_tool_call', execute):
                    run_chat(chat, input_fn=lambda _: next(inputs), output=shown.append, drop=lambda: 0, start_notes=False)
                execute.assert_not_called()
                self.assertIn('check the earlier result first', str(chat.history))


if __name__ == '__main__':
    unittest.main()
