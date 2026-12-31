import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.chat_fixture import ChatTestCase, _model_script, _text_message, _tool_message
from veil.chat import bubbles, processing
from veil.chat import delivery as chat_delivery
from veil.chat import reply_cadence as chat_cadence
from veil.core.agent_types import RequestFailed, SavedBubble
from veil.core.veil_agent import ActivityState, Budget, Chat
from veil.server.chat_timeline import restore_chat_timeline
from veil.server.web_agent import ChatInput, Hub
from veil.tools import user_notices


class FreeReplyTests(ChatTestCase):
    def test_accepted_rows_are_durable_immediately_and_not_saved_twice(self):
        model = Mock(return_value=(SimpleNamespace(content='answer', tool_calls=[]), 10, 2, 0))
        hub = Hub('Test', ActivityState(self.store.root / 'test/state.json'),
                  media_root=self.store.root / 'test/media')
        chat = Chat(self.cfg, self.store, Budget(self.store), model, output=hub.output)
        chat.message_receipt_output = hub.output
        hub.chat = chat
        hub.busy = True
        self.assertEqual(hub.submit('one', 'id-1').status, 'accepted')
        self.assertEqual(hub.submit('two', 'id-2').status, 'accepted')
        self.assertEqual([r['content'] for r in self.store.read('test/incoming-submissions.jsonl')
                          if r.get('state') == 'received'], ['one', 'two'])
        # Accepted messages survive a restart until the turn commits them.
        self.assertEqual(self.store.read('test/chat.jsonl'), [])
        restarted = Chat(self.cfg, self.store, Budget(self.store), model)
        self.assertEqual([row['content'] for row in restarted.recover_uncommitted_incoming()[0]], ['one', 'two'])
        batch = hub._chat_batch(hub.input_coordinator.take())
        self.assertEqual([x['content'] for x in batch.user_events], ['one', 'two'])
        chat.send(str(batch), user_events=batch.user_events)
        rows = self.store.read('test/chat.jsonl')
        self.assertEqual([r['content'] for r in rows if r['role'] == 'user'], ['one', 'two'])
        events = hub.snapshot(0)['events']
        self.assertEqual([(e['kind'], e['message_id']) for e in events
                          if e['kind'] in ('message_processing', 'message_read')],
                         [('message_processing', 'id-2'), ('message_read', 'id-2')])
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['read_message_id'], 'id-2')
        self.assertEqual(restarted.recover_uncommitted_incoming()[0], [])

    def test_plain_reply_with_unknown_sticker_is_shown_without_another_request(self):
        from veil.chat.stickers import StickerLibrary
        reply = '[表情包：peter/ghost] hamster eyes'
        model = Mock(return_value=(SimpleNamespace(content=reply, tool_calls=[]), 10, 2, 0))
        chat = Chat(self.cfg, self.store, Budget(self.store), model, output=[].append)
        chat.sticker_library = StickerLibrary(self.root / 'stickers')
        self.assertEqual(chat.send('hello'), reply)
        self.assertEqual(model.call_count, 1)
        self.assertEqual([r['content'] for r in self.store.read('test/chat.jsonl') if r['role'] == 'assistant'],
                         [reply])

    def test_empty_answer_fails_visibly_after_one_request(self):
        model = Mock(return_value=(SimpleNamespace(content='', tool_calls=[]), 10, 2, 0))
        chat = Chat(self.cfg, self.store, Budget(self.store), model, output=[].append)
        with self.assertRaises(RequestFailed) as caught:
            chat.send('hello')
        self.assertIn('没有自动重试', str(caught.exception))
        model.assert_called_once()
        diagnostics = self.store.read('test/memory/_agent/diagnostics.jsonl')
        self.assertEqual([row['code'] for row in diagnostics], ['empty_reply'])
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'failed')
        self.assertEqual([r for r in self.store.read('test/chat.jsonl') if r['role'] == 'assistant'], [])

    def test_failed_reaction_is_not_a_reply_but_input_was_read(self):
        model, _ = _model_script(
            _tool_message(('react', 'nudge',
                           {'action': 'react', 'message_id': 'input', 'emoji': '✨'})),
            _text_message(''), _text_message(''),
        )
        chat = Chat(self.cfg, self.store, Budget(self.store), model, output=[].append)
        with patch('veil.interaction._append_event', side_effect=OSError('fixture write failed')):
            with self.assertRaises(RequestFailed):
                chat.send('hello', message_id='input')
        receipts = self.store.read('test/message-processing.jsonl')
        self.assertEqual(receipts[-1]['state'], 'failed')
        self.assertEqual([row['read_message_id'] for row in receipts if row.get('read_message_id')], ['input'])
        self.assertFalse(chat.turn.interaction_reply_ids)

    def test_explicit_continue_beyond_ten_messages_until_done(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock(), output=[].append)
        for i in range(12):
            _, state, _ = bubbles.send_message(chat, json.dumps({'text': str(i), 'done': i == 11}), 'request')
            self.assertEqual(state, '成功')
            self.assertEqual(chat.turn.turn_done, i == 11)
        self.assertEqual([row['content'] for row in self.store.read(chat.path)], list(map(str, range(12))))

    def test_stay_silent_marks_latest_message_read_without_assistant_bubble(self):
        message = _tool_message(('quiet', 'stay_silent', {}))
        hub = Hub('Test', ActivityState(self.store.root / 'test/state.json'),
                  media_root=self.store.root / 'test/media')
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock(return_value=(message, 10, 2, 0)),
                    output=hub.output)
        chat.message_receipt_output = hub.output
        self.assertEqual(chat.send('do not reply', user_events=[
            {'content': 'one', 'message_id': 'id-1'},
            {'content': 'two', 'message_id': 'id-2'},
        ]), '')
        events = hub.snapshot(0)['events']
        self.assertEqual([e['message_id'] for e in events if e['kind'] == 'message_read'], ['id-2'])
        self.assertFalse([e for e in events if e['kind'] == 'assistant'])
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'silent')
        self.assertFalse([row for row in self.store.read('test/chat.jsonl') if row.get('role') == 'assistant'])

    def test_autonomous_request_omits_chat_only_silence_but_can_schedule_later(self):
        model = Mock(side_effect=[
            (_tool_message(('later', 'reply_later', {'minutes': 5, 'note': 'check later'})), 10, 2, 0),
            (_text_message(''), 10, 2, 0),
        ])
        chat = Chat(self.cfg, self.store, Budget(self.store), model, output=[].append)

        chat.send('wake', autonomy=True)

        offered = {schema['function']['name'] for schema in model.call_args_list[0].kwargs['tools']}
        self.assertNotIn('stay_silent', offered)
        self.assertIn('reply_later', offered)
        rows = self.store.read('test/tools.jsonl')
        self.assertTrue(any(row['tool'] == 'reply_later' and row['state'] == '成功' for row in rows))

    def test_reply_later_reports_the_configured_pending_and_deferral_limits(self):
        cfg = replace(self.cfg, tools={**self.cfg.tools, 'reply_later_max_pending': 1,
                                      'reply_later_max_deferrals': 1})
        chat = Chat(cfg, self.store, Budget(self.store), Mock(), output=[].append)
        reminder = json.dumps({'minutes': 5, 'note': 'check later'})
        chat.turn.reply_later_batch = 'original'
        self.assertEqual(chat_cadence.reply_later(chat, reminder)[1], '成功')
        chat.turn.reply_later_batch = 'another'
        result, state, _ = chat_cadence.reply_later(chat, reminder)
        self.assertEqual(state, '被拒绝')
        self.assertIn('At most 1', result)
        saved = json.loads((self.store.root / 'test/reply-later.json').read_text(encoding='utf-8'))
        self.assertEqual(len(saved['pending']), 1)
        saved['pending'][0]['state'] = 'claimed'
        self.store.replace('test/reply-later.json', saved)
        chat.turn.reply_later_batch = 'original'
        result, state, _ = chat_cadence.reply_later(chat, reminder)
        self.assertEqual(state, '被拒绝')
        self.assertIn('at most 1', result)

    def test_reply_later_cancel_in_same_turn_preserves_send_message_done(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock(), output=[].append)
        chat_cadence.reply_later(chat, json.dumps({'minutes': 5, 'note': 'later'}))
        self.assertTrue(chat.turn.reply_later_called)
        bubbles.send_message(chat, json.dumps({'text': 'done message', 'done': True}), 'req-1')
        self.assertEqual(chat.turn.ending, 'bubble')
        chat_cadence.reply_later(chat, json.dumps({'cancel': True}))
        self.assertFalse(chat.turn.reply_later_called)
        self.assertEqual(chat.turn.ending, 'bubble')
        self.assertTrue(chat.turn.turn_done)

    def test_every_photo_of_one_expression_shows_before_his_reply(self):
        # P2-1: the batch commits its bubbles in order and only then publishes his deferred reply.
        hub = Hub('Test', ActivityState(self.store.root / 'test/state.json'),
                  media_root=self.store.root / 'test/media')

        def queue(text, media, request_id):
            hub.input_coordinator.enqueue(ChatInput(text, media,
                           lambda committed, t=text, m=media, r=request_id:
                           hub.finish_media_submission(committed, t, m, r),
                           request_id))

        queue('[图片]', {'id': 'm1', 'kind': 'image'}, 'id-1')
        queue('[图片]', {'id': 'm2', 'kind': 'image'}, 'id-2')
        queue('look at both', None, 'id-3')
        convert = hub._chat_input
        def convert_and_publish(queued, **options):
            item = convert(queued, **options)
            if item.message_id == 'id-1':
                hub.output(SavedBubble('Test', {'content': 'reply'}))
            return item

        with patch.object(hub, '_chat_input', side_effect=convert_and_publish):
            batch = hub._chat_batch(hub.input_coordinator.take())
        batch.complete(True)
        self.assertEqual([event['kind'] for event in hub.events], ['user', 'user', 'assistant'])
        self.assertEqual([event.get('message_id') for event in hub.events[:2]], ['id-1', 'id-2'])
        self.assertIsNone(hub.deferred_outputs)

    def test_voice_and_following_text_keep_chronological_order(self):
        hub = Hub('Test', ActivityState(self.store.root / 'test/state.json'),
                  media_root=self.store.root / 'test/media')
        voice_media = {'id': 'v1', 'kind': 'voice', 'transcript': 'hello voice'}
        # P2-1: voice A and text B are one expression, still in the order she sent them.
        hub.input_coordinator.enqueue(ChatInput('voice-raw', voice_media, None, 'id-a', persisted=True))
        hub.input_coordinator.enqueue(ChatInput('text B', None, None, 'id-b', persisted=True))
        # Hook into _chat_input to simulate Lan sending text C during voice transcription
        orig_chat_input = hub._chat_input
        def mock_chat_input(row, **options):
            res = orig_chat_input(row, **options)
            if row == 'voice-raw' and hub.input_coordinator.is_empty():
                # Concurrent message C arrives while voice A is processing
                hub.input_coordinator.enqueue(ChatInput('text C', None, None, 'id-c', persisted=True))
            return res
        hub._chat_input = mock_chat_input

        batch = hub._chat_batch(hub.input_coordinator.take())
        self.assertEqual([row['message_id'] for row in batch.user_events], ['id-a', 'id-b'])
        self.assertEqual([row['content'] for row in batch.user_events],
                         ['[voice message] hello voice', 'text B'])
        self.assertIn('hello voice', str(batch))

        # C arrived after the batch was collected; it stays next in the queue, not out of order.
        third_item = hub.input_coordinator.take()
        self.assertEqual(third_item.message_id, 'id-c')
        self.assertEqual(str(third_item), 'text C')
        self.assertTrue(hub.input_coordinator.is_empty())

    def test_reply_later_cancel_in_tool_loop_allows_continued_conversation(self):
        model, _ = _model_script(
            _tool_message(('call_later', 'reply_later', {'minutes': 5, 'note': 'wait'}),
                          ('call_cancel', 'reply_later', {'cancel': True})),
            _tool_message(('call_send', 'bubble_up', {'text': 'nevermind, here is the answer', 'done': True})),
        )
        outputs = []
        chat = Chat(self.cfg, self.store, Budget(self.store), model, output=outputs.append)
        res = chat.send('can you help?')
        self.assertEqual(res, 'nevermind, here is the answer')
        states = self.store.read('test/message-processing.jsonl')
        self.assertEqual(states[-1]['state'], 'replied')

    def test_queued_messages_maintain_strict_chronological_order_without_prompt_duplication(self):
        model, sent = _model_script('reply A', 'reply B')
        cfg = replace(self.cfg, tools=None)
        chat = Chat(cfg, self.store, Budget(self.store), model, output=[].append)

        # User submits A and it starts turn 1
        chat.persist_incoming('message A', 'req-a')
        # Simulate message B submitted over HTTP while turn 1 is pending/in flight
        chat.persist_incoming('message B', 'req-b')

        # chat.jsonl must NOT yet contain message B (it is safely in incoming-submissions.jsonl)
        chat_rows_before = self.store.read('test/chat.jsonl')
        self.assertNotIn('message B', [r.get('content') for r in chat_rows_before])

        # Turn 1 completes
        chat.send('message A', message_id='req-a')
        # Now chat.jsonl has [message A, reply A]
        chat_rows_mid = self.store.read('test/chat.jsonl')
        self.assertEqual([r.get('content') for r in chat_rows_mid], ['message A', 'reply A'])

        # Turn 2 runs for message B
        chat.send('message B', message_id='req-b')

        # Model prompt for Turn 2 must NOT duplicate message B in history
        prompt_b, _ = sent[1]
        # Count occurrences of message B in prompt_b
        b_occurrences = [msg for msg in prompt_b if msg.get('role') == 'user' and 'message B' in msg.get('content', '')]
        self.assertEqual(len(b_occurrences), 1, "message B should only appear once in prompt as current message")

        # Chat history on disk must maintain strict chronological order: [User A, Reply A, User B, Reply B]
        chat_rows_final = self.store.read('test/chat.jsonl')
        self.assertEqual(
            [(r.get('role'), r.get('content')) for r in chat_rows_final],
            [('user', 'message A'), ('assistant', 'reply A'), ('user', 'message B'), ('assistant', 'reply B')]
        )

        # recent() grouping must correctly pair A with Reply A, and B with Reply B
        _, rounds = chat.recent()
        self.assertEqual(rounds, 2)


    def seed_due_reply_later(self, row_id='rl-1', state='pending'):
        self.store.replace('test/reply-later.json', {'pending': [{
            'id': row_id, 'batch_id': 'batch-1', 'due': '2020-01-01T00:00:00+08:00',
            'note': 'think again', 'state': state}], 'wake_log': []})

    def test_request_reply_consumes_deferred_work_only_after_delivery(self):
        self.seed_due_reply_later()
        pending = lambda: json.loads((self.store.root / 'test/reply-later.json').read_text(encoding='utf-8'))['pending'][0]
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock(), output=Mock())
        self.addCleanup(chat.mcp_services.close)

        def generate(*_args, **_kwargs):
            def stop():
                chat.user_stop.set()
                return False
            chat.wait_for_composer = stop
            return _text_message('Not delivered'), 10, 2, 0

        chat.model.side_effect = generate
        chat_cadence.request_reply(chat, {}, Mock())
        self.assertFalse(chat.turn.delivered)
        self.assertEqual(pending()['state'], 'pending')
        chat.user_stop.clear()
        chat.wait_for_composer = None
        chat.model.side_effect = None
        chat.model.return_value = _text_message('Delivered'), 10, 2, 0
        chat_cadence.request_reply(chat, {}, Mock())
        self.assertTrue(chat.turn.delivered)
        self.assertEqual(pending()['state'], 'cancelled_by_request_reply')

    def test_request_reply_only_consumes_the_selected_reminder(self):
        from datetime import datetime, timedelta

        model, _ = _model_script(
            _tool_message(('one', 'reply_later', {'minutes': 1, 'note': 'first'}), ('wait', 'stay_silent', {})),
            _tool_message(('two', 'reply_later', {'minutes': 2, 'note': 'second'}), ('wait', 'stay_silent', {})),
            _text_message('second answer'), _text_message('first answer'),
        )
        chat = Chat(self.cfg, self.store, Budget(self.store), model)
        chat.send('first', message_id='first')
        chat.send('second', message_id='second')
        chat_cadence.request_reply(chat, {}, Mock())
        reopened = Chat(self.cfg, self.store, Budget(self.store), model)
        with patch.object(chat_cadence, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.now().astimezone() + timedelta(minutes=3)
            due = reopened.claim_due_reply_later()
            self.assertEqual(due and due['batch_id'], 'first')
            chat_cadence.reply_later_due(reopened, due, Mock())
            self.assertIsNone(reopened.claim_due_reply_later())
        answers = [r['input_message_ids'] for r in self.store.read(chat.path) if r['role'] == 'assistant']
        self.assertEqual(answers, [['second'], ['first']])

    def test_reply_later_cap_does_not_starve_a_paused_turn(self):
        router = Mock()
        router.claim_due_paused_task.return_value = {'id': 'paused'}
        chat = SimpleNamespace(claim_due_reply_later=lambda: {'daily_cap': '2026-12-10'}, paused_tasks=router)
        self.assertEqual('scheduled_notice', user_notices.claim_due_scheduled_work(chat)[0])
        self.assertEqual(('paused_task_resume', {'id': 'paused'}), user_notices.claim_due_scheduled_work(chat))

    def test_due_reply_later_finishes_both_records_on_success_and_failure(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock(), output=[].append)
        self.seed_due_reply_later('rl-2')
        due = chat.claim_due_reply_later()
        self.assertEqual(due['id'], 'rl-2')
        path = self.store.root / 'test/reply-later.json'
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['pending'][0]['state'], 'claimed')
        pending = self.store.read('test/message-processing.jsonl')[-1]
        self.assertEqual((pending['batch_id'], pending['request_id'], pending['state']),
                         ('reply_later:rl-2', 'reply_later:rl-2', 'pending'))
        chat.model.return_value = _text_message('好的'), 10, 2, 0
        with patch.object(chat_delivery, 'emit_reply_bubbles'):
            chat_cadence.reply_later_due(chat, due, lambda *_: None)
        saved = json.loads((self.store.root / 'test/reply-later.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['pending'][0]['state'], 'replied')
        self.assertTrue(saved['pending'][0]['finished_at'])
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'replied')
        self.seed_due_reply_later('rl-3', state='claimed')
        with patch.object(chat, 'send', side_effect=RequestFailed('模型接口出错。')):
            chat_cadence.reply_later_due(chat, {'id': 'rl-3', 'batch_id': 'batch-1'}, lambda *_: None)
        saved = json.loads((self.store.root / 'test/reply-later.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['pending'][0]['state'], 'failed')
        self.assertIn('模型接口出错', saved['pending'][0]['reason'])
        failure = self.store.read('test/message-processing.jsonl')[-1]
        self.assertEqual((failure['batch_id'], failure['state']), ('reply_later:rl-3', 'failed'))
        self.assertIn('模型接口出错', failure['reason'])
        hub = Hub('Test', ActivityState(self.store.root / 'test/state.json'),
                  media_root=self.store.root / 'test/media')
        restore_chat_timeline(hub, chat)
        self.assertFalse(any(row['kind'] == 'error' for row in hub.events))  # Finished task stays in its ledger.

    def test_startup_reconciliation_settles_stale_claimed_rows_silently(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock(), output=[].append)
        chat.history, chat.rounds = chat.recent()
        self.seed_due_reply_later('dead-1', state='claimed')
        hub = Hub('Test', ActivityState(self.store.root / 'test/state.json'),
                  media_root=self.store.root / 'test/media')
        restore_chat_timeline(hub, chat)
        saved = json.loads((self.store.root / 'test/reply-later.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['pending'][0]['state'], 'failed')
        self.assertEqual(hub.events, [])
        restore_chat_timeline(hub, chat)
        self.assertEqual(hub.events, [])

    def test_deferred_reply_does_not_follow_a_removed_message(self):
        from veil.chat.message_actions import delete_messages

        model = Mock(return_value=(_tool_message(('defer', 'reply_later', {'minutes': 1, 'note': 'old note'}), ('wait', 'stay_silent', {})), 10, 2, 0))
        chat = Chat(self.cfg, self.store, Budget(self.store), model)
        chat.send('Later please', message_id='deferred')
        self.assertIn('old note', chat_cadence.pending_reply_later_context(chat))
        delete_messages(chat, ['deferred'])
        reopened = Chat(self.cfg, self.store, Budget(self.store), model)
        self.assertIsNone(chat_cadence.pending_reply_later_context(reopened))
        saved = json.loads((self.store.root / 'test/reply-later.json').read_text(encoding='utf-8'))
        self.assertEqual((saved['pending'][0]['state'], saved['pending'][0]['note']), ('cancelled', ''))
        self.assertEqual(model.call_count, 1)

    def test_deferred_note_does_not_reintroduce_an_edited_or_removed_input(self):
        from veil.chat.message_actions import delete_messages, edit_message

        model, requests = _model_script(
            _tool_message(('later', 'reply_later', {'minutes': 1, 'note': 'old clue'}), ('wait', 'stay_silent', {})), _text_message('Got it'))
        chat = Chat(self.cfg, self.store, Budget(self.store), model)
        chat.send('old clue\nmore', user_events=[{'content': 'old clue', 'message_id': 'a'},
                                                {'content': 'more', 'message_id': 'b'}])
        edit_message(chat, 'a', 'corrected')
        self.assertNotIn('old clue', chat_cadence.pending_reply_later_context(chat))
        delete_messages(chat, ['a'])
        reopened = Chat(self.cfg, self.store, Budget(self.store), model)
        chat_cadence.request_reply(reopened, {}, Mock())
        self.assertIn('chat:b', str(requests[-1][0]))
        self.assertNotIn('old clue', str(requests[-1][0]))
        self.assertIsNone(chat_cadence.pending_reply_later_context(reopened))

    def test_deferred_regeneration_replaces_only_after_delivery_across_restart(self):
        from datetime import datetime, timedelta
        model, prompts = _model_script(_text_message('initial wording'),
                                       _tool_message(('later', 'reply_later', {'minutes': 1, 'note': 'finish later'}), ('wait', 'stay_silent', {})),
                                       _text_message('revised wording'))
        chat = Chat(self.cfg, self.store, Budget(self.store), model)
        chat.send('question', message_id='source')
        chat.send(**processing.prepare_regeneration(chat, processing.latest_reply_message_id(chat)))
        self.assertEqual(self.store.read(chat.path)[-1]['content'], 'initial wording')
        reopened = Chat(self.cfg, self.store, Budget(self.store), model)
        with patch.object(chat_cadence, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.now().astimezone() + timedelta(minutes=2)
            action, due = user_notices.claim_due_scheduled_work(reopened)
        self.assertEqual(action, 'reply_later_due')
        chat_cadence.reply_later_due(reopened, due, Mock())
        self.assertIn('chat:source', str(prompts[-1]))
        self.assertNotIn('initial wording', str(prompts[-1]))
        source, latest = self.store.read(chat.path)
        self.assertEqual(latest['input_message_ids'], [source['message_id']])
        self.assertEqual(latest['content'], 'revised wording')
        self.assertEqual(processing.prepare_regeneration(reopened, latest['message_id'])['text'], 'question')

    def test_regenerated_deferral_is_cancelled_with_its_source(self):
        from veil.chat.message_actions import delete_messages

        for remove_answer in (True, False):
            source = 'question-' + str(remove_answer)
            model, _ = _model_script(_text_message('initial'),
                                     _tool_message(('later', 'reply_later', {'minutes': 1, 'note': 'discard this'}), ('wait', 'stay_silent', {})))
            chat = Chat(self.cfg, self.store, Budget(self.store), model)
            chat.send('question', message_id=source)
            original = processing.latest_reply_message_id(chat)
            chat.send(**processing.prepare_regeneration(chat, original))
            self.assertIn('discard this', chat_cadence.pending_reply_later_context(chat))
            delete_messages(chat, [original if remove_answer else source])
            reopened = Chat(self.cfg, self.store, Budget(self.store), model)
            self.assertIsNone(chat_cadence.pending_reply_later_context(reopened))

    def test_followup_continues_chat_and_is_manageable_during_autonomy(self):
        from datetime import datetime, timedelta

        model, seen = _model_script(
            _tool_message(('food', 'reply_later', {'minutes': 5, 'max_minutes': 8, 'note': 'check lunch'})),
            _text_message('Which restaurant?'),
            _tool_message(('game', 'reply_later', {'minutes': 9, 'note': 'check move', 'ref': 'garden:table'})),
            _text_message('Good luck.'),
            _text_message('Looking around.'),
            _text_message('Did lunch arrive?'))
        cfg = self.cfg
        cfg.models.save({'builtin_overrides': {'fake': {'max_input_tokens': 16000}}})
        chat = Chat(cfg, self.store, Budget(self.store), model, output=Mock())
        self.assertEqual(chat.send('Lunch is on its way', message_id='meal'), 'Which restaurant?')
        self.assertEqual(processing.processing_batches(chat)['meal']['state'], 'replied')
        self.assertIn('Saved', str(seen[1][0]))
        chat.send('Also playing a game', message_id='game')
        chat = Chat(cfg, self.store, Budget(self.store), model, output=Mock())
        chat.send('free time', autonomy=True, persist_user=False)
        prompt = str(seen[-1][0])
        self.assertIn('check lunch', prompt)
        self.assertIn('garden:table', prompt)
        block = next(m['content'] for m in seen[-1][0] if 'Pending reply_later' in str(m['content']))
        food, game = [json.loads(line) for line in block.splitlines()[1:]]
        self.assertEqual(food['source'], 'chat:meal')
        chat.model, actions = _model_script(
            _tool_message(('finish', 'reply_later', {'id': game['id'], 'complete': True}),
                          ('move', 'reply_later', {'id': food['id'], 'minutes': 2, 'note': 'check delivery'})),
            _tool_message(('read', 'reply_later', {})), _text_message('Done.'))
        chat.send('game turn', autonomy=True, persist_user=False)
        receipts = {m['tool_call_id']: m['content'] for m in actions[-1][0] if m['role'] == 'tool'}
        self.assertIn('completed', receipts['finish'])
        self.assertIn('check delivery', receipts['read'])
        self.assertNotIn(game['id'], receipts['read'])
        chat.model = model
        self.assertNotIn('check move', chat_cadence.pending_reply_later_context(chat))
        with patch.object(chat_cadence, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.now().astimezone() + timedelta(minutes=3)
            due = chat.claim_due_reply_later()
        self.assertEqual(due['id'], food['id'])
        with patch('veil.chat.request_context.TurnContext._recall', return_value=[]) as recall:
            chat_cadence.reply_later_due(chat, due, Mock())
            self.assertEqual(recall.call_args.args[0], 'check delivery')
        self.assertIn('check delivery', str(seen[-1][0]))
        self.assertIsNone(chat_cadence.pending_reply_later_context(chat))

    def test_followup_shows_rescheduled_event_and_cancels_only_that_id(self):
        cfg = self.cfg
        cfg.models.save({'builtin_overrides': {'fake': {'max_input_tokens': 16000}}})
        model, seen = _model_script(_text_message('Checking.'), _text_message('Moved.'))
        chat = Chat(cfg, self.store, Budget(self.store), model, output=Mock())
        event = chat.life_records.write(dict(kind='event', title='Interview', date='2027-01-04', time='10:30'), 'user')
        for note, ref in [('interview', 'life:' + event['id']), ('lunch', '')]:
            self.assertEqual(chat_cadence.reply_later(chat, json.dumps(dict(minutes=5, note=note, ref=ref)))[1], '成功')
        chat.send('My plans?', message_id='plans')
        def visible():
            block = next(m['content'] for m in seen[-1][0] if 'Pending reply_later' in str(m['content']))
            return [json.loads(line) for line in block.splitlines()[1:]]
        first, second = visible()
        self.assertEqual(first['current']['time'], '10:30')
        chat.life_records.write(dict(id=event['id'], time='12:30'), 'user')
        chat.send('free time', autonomy=True, persist_user=False)
        self.assertEqual(visible()[0]['current']['time'], '12:30')
        cancel = json.dumps(dict(id=first['id'], cancel=True))
        self.assertEqual(chat_cadence.reply_later(chat, cancel)[1], '成功')
        self.assertEqual(chat_cadence.reply_later(chat, cancel)[1], '被拒绝')
        self.assertEqual([r['id'] for r in chat_cadence._pending_reply_later(chat)], [second['id']])

    def test_request_reply_targets_new_silent_input_not_an_older_side_reminder(self):
        for autonomous in (False, True):
            key = 'drink' + str(autonomous)
            first = [] if autonomous else [('first', 'bubble_up', dict(text='Checking.'))]
            model, seen = _model_script(
                _tool_message(*first, ('later', 'reply_later', dict(minutes=5, note='game', ref='garden:7'))),
                _text_message('Okay.'), _tool_message(('quiet', 'stay_silent', {})), _text_message('Tea.'))
            chat = Chat(self.cfg, self.store, Budget(self.store), model)
            chat.send('board', autonomy=autonomous, persist_user=not autonomous, message_id='board' + key)
            chat.send('Tea or coffee?', message_id=key)
            chat_cadence.request_reply(chat, {}, Mock())
            self.assertEqual(self.store.read(chat.path)[-1]['input_message_ids'], [key])
            self.assertEqual(processing.processing_batches(chat)[key]['state'], 'replied')
            self.assertNotIn('Your reply_later note: game', str(seen[-1][0]))
            self.assertEqual(chat_cadence.cancel_reply_later(chat), 1)

    def test_due_id_edits_and_cancels_one_successor(self):
        self.seed_due_reply_later()
        model, seen = _model_script(
            _tool_message(('a', 'reply_later', dict(id='rl-1', minutes=4)),
                          ('b', 'reply_later', dict(id='rl-1', minutes=7))),
            _tool_message(('cancel', 'reply_later', dict(id='rl-1', cancel=True))),
            _text_message('Done.'))
        chat = Chat(self.cfg, self.store, Budget(self.store), model)
        chat_cadence.reply_later_due(chat, chat.claim_due_reply_later(), Mock())
        results = [m['content'] for m in seen[-1][0] if m['role'] == 'tool']
        new_id = results[0].split()[1]
        self.assertIn('Updated ' + new_id, results[1])
        self.assertIn(new_id, results[2])
        self.assertFalse(chat_cadence._pending_reply_later(Chat(self.cfg, self.store, Budget(self.store), model)))

    def test_one_immediate_reply_keeps_siblings_and_can_add_a_followup(self):
        model, seen = _model_script(
            _tool_message(('a', 'reply_later', dict(minutes=5, note='food')),
                          ('b', 'reply_later', dict(minutes=6, note='game')),
                          ('wait', 'stay_silent', {})),
            _tool_message(('c', 'reply_later', dict(minutes=8, note='bus'))), _text_message('Now.'))
        chat = Chat(self.cfg, self.store, Budget(self.store), model)
        chat.send('Both', message_id='both')
        chat_cadence.request_reply(chat, {}, Mock())
        names = {schema['function']['name'] for schema in seen[1][1]}
        self.assertIn('reply_later', names)
        self.assertNotIn('stay_silent', names)
        pending = chat_cadence._pending_reply_later(chat)
        self.assertEqual([row['note'] for row in pending], ['food', 'bus'])

    def test_request_reply_keeps_an_explicit_reschedule(self):
        self.seed_due_reply_later()
        model, _ = _model_script(_tool_message(('edit', 'reply_later', dict(id='rl-1', minutes=10))),
                                 _text_message('Now.'))
        chat = Chat(self.cfg, self.store, Budget(self.store), model)
        chat_cadence.request_reply(chat, {}, Mock())
        row, = chat_cadence._pending_reply_later(chat)
        self.assertEqual(row['id'], 'rl-1')
        self.assertFalse(row['due'].startswith('2020'))

    def test_regenerated_answer_keeps_its_side_reminder_across_restart(self):
        model, _ = _model_script(_text_message('old'),
                                 _tool_message(('a', 'reply_later', dict(minutes=3, note='food'))),
                                 _text_message('new'), _text_message('Arrived?'))
        chat = Chat(self.cfg, self.store, Budget(self.store), model)
        chat.send('meal', message_id='meal')
        chat.send(**processing.prepare_regeneration(chat, processing.latest_reply_message_id(chat)))
        chat = Chat(self.cfg, self.store, Budget(self.store), model)
        due, = chat_cadence._pending_reply_later(chat)
        self.assertNotIn('regenerate', due)
        chat_cadence.reply_later_due(chat, due, Mock())
        self.assertEqual([r['content'] for r in self.store.read(chat.path)], ['meal', 'new', 'Arrived?'])

    def test_game_can_renew_by_due_id_or_same_arguments(self):
        from datetime import datetime, timedelta

        for by_id in (True, False):
            args = dict(minutes=3, note='check game', ref='garden:table')
            model, _ = _model_script(_tool_message(('first', 'reply_later', args)), _text_message('Okay.'))
            chat = Chat(self.cfg, self.store, Budget(self.store), model)
            chat.send('game', message_id='game' + str(by_id))
            with patch.object(chat_cadence, 'datetime', wraps=datetime) as clock:
                clock.now.return_value = datetime.now().astimezone() + timedelta(minutes=4)
                due = chat.claim_due_reply_later()
            renewal = dict(id=due['id'], minutes=3) if by_id else args
            chat.model, _ = _model_script(_tool_message(('renew', 'reply_later', renewal),
                                                         ('wait', 'stay_silent', {})))
            chat_cadence.reply_later_due(chat, due, Mock())
            new, = chat_cadence._pending_reply_later(chat)
            self.assertNotEqual(new['id'], due['id'])
            self.assertEqual((new['ref'], new['note'], new['depth']), ('garden:table', 'check game', 2))
            chat_cadence.cancel_reply_later(chat)

    def test_sticky_directory_and_link_show_revision_without_unsolicited_content(self):
        model, seen = _model_script(_text_message('Hi.'))
        chat = Chat(self.cfg, self.store, Budget(self.store), model)
        life = chat.life_records
        row = life.write(dict(kind='sticky', content='fridge secret'), 'user')
        chat.send('hello', message_id='hello')
        self.assertIn(row['id'], str(seen[0][0]))
        self.assertNotIn('fridge secret', str(seen[0][0]))
        ref = dict(ref='life:' + row['id'])
        before = json.loads(chat_cadence.describe_followup(chat, ref))['current']
        self.assertEqual(before['kind'], 'sticky')
        revisions = {}
        life.invoke(dict(action='list', kind='sticky'), revisions=revisions)
        life.write(dict(row, content='changed'), 'user', expected_revision=row['revision'])
        after = json.loads(chat_cadence.describe_followup(chat, ref))['current']
        self.assertGreater(after['revision'], before['revision'])
        self.assertEqual(life.invoke(dict(action='reply', id=row['id'], content='old'), revisions=revisions)[1], '被拒绝')

    def test_sticky_reply_tracks_own_changes_but_requires_a_current_read(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock())
        life = chat.life_records
        key = life.write(dict(kind='sticky', content='Tea?'), 'user')['id']
        revisions = {}
        life.invoke(dict(action='list', kind='sticky'), revisions=revisions)
        args = dict(action='reply', id=key, content='Green tea')
        reply = json.loads(life.invoke(args, revisions=revisions)[0])
        undo = dict(action='delete_reply', id=key, reply_id=reply['id'])
        self.assertEqual(life.invoke(undo, revisions=revisions)[1], '成功')
        self.assertEqual(life.invoke(args, revisions=revisions)[1], '成功')
        life.write(dict(id=key, content='Coffee?'), 'user')
        self.assertEqual(life.invoke(args, revisions=revisions)[1], '被拒绝')
        self.assertEqual(life.invoke(args, revisions={})[1], '被拒绝')

    def test_task_and_thought_references_survive_restart_and_task_completion(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock())
        idea = chat.thoughts.invoke(dict(action='create', text='a surprise', keep=True))[0].split()[1]
        task = dict(action='create', title='gift', goal='make it', thought_id=idea, waiting_for='paper')
        self.assertEqual(chat.long_tasks.invoke('quest_update', task)[1], '成功')
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock())
        key, = chat.long_tasks.read_all()
        from veil.chat.reply_text import manage_thought
        self.assertIn(key, manage_thought(chat, dict(action='detail', thought_id=idea))[0])

        def linked(ref):
            return json.loads(chat_cadence.describe_followup(chat, dict(ref=ref)))
        self.assertEqual(linked('thought:' + idea)['tasks'][key], 'active')
        self.assertEqual(linked('task:' + key)['current']['waiting_for'], 'paper')
        chat.long_tasks.invoke('quest_update', dict(action='update', task_id=key, status='completed',
                                                   progress_update='card made'))
        done = linked('task:' + key)['current']
        self.assertEqual((done['thought_id'], done['completion_evidence']), (idea, 'card made'))
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock())
        self.assertEqual(linked('thought:' + idea)['open_idea'], 'a surprise')
        self.assertEqual(linked('thought:' + idea)['tasks'][key], 'completed')
        self.assertIn(key, manage_thought(chat, dict(action='detail', thought_id=idea))[0])

    def test_second_postponement_succeeds_without_chat_error(self):
        model = Mock(side_effect=[
            (_tool_message(('first', 'reply_later', {'minutes': 5, 'note': 'first'}), ('wait', 'stay_silent', {})), 10, 2, 0),
            (_tool_message(('second', 'reply_later', {'minutes': 5, 'note': 'second'}), ('wait2', 'stay_silent', {})), 10, 2, 0),
            (_text_message('Ready now'), 10, 2, 0),
        ])
        output = []
        chat = Chat(self.cfg, self.store, Budget(self.store), model, output=output.append)
        self.assertEqual(chat.send('Reply when ready', message_id='deferred'), '')
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'reply_later')
        from datetime import datetime, timedelta
        with patch.object(chat_cadence, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.now().astimezone() + timedelta(minutes=6)
            action, due = user_notices.claim_due_scheduled_work(chat)
        self.assertEqual(action, 'reply_later_due')
        self.assertIn('first', due['note'])
        chat_cadence.reply_later_due(chat, due, output.append)
        path = self.store.root / 'test/reply-later.json'
        rows = json.loads(path.read_text(encoding='utf-8'))['pending']
        self.assertEqual([(row['note'], row['state']) for row in rows],
                         [('first', 'reply_later'), ('second', 'pending')])
        chat = Chat(self.cfg, self.store, Budget(self.store), model, output=output.append)
        chat_cadence.reply_later_due(chat, rows[-1], output.append)
        self.assertEqual(self.store.read(chat.path)[-1]['input_message_ids'], ['deferred'])
        self.assertEqual(processing.latest_read_message_id(chat), 'deferred')
        self.assertFalse(any(getattr(note, 'is_error', False) for note in output))

    def test_corrupt_schedule_is_reported_without_overwriting_existing_records(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock(), output=[].append)
        self.seed_due_reply_later()
        path = self.store.root / 'test/reply-later.json'
        intact = path.read_bytes()
        damaged = intact[:-2]
        path.write_bytes(damaged)
        action, note = user_notices.claim_due_scheduled_work(chat)
        self.assertEqual(action, 'scheduled_notice')
        self.assertIn('定时回复记录读不到', str(note))
        self.assertIsNone(user_notices.claim_due_scheduled_work(chat))
        for args in ({'minutes': 5, 'note': 'never overwrite'}, {'cancel': True}):
            detail, result, _ = chat_cadence.reply_later(chat, json.dumps(args))
            self.assertEqual(result, '出错')
            self.assertIn('原记录未改动', detail)
            self.assertEqual(path.read_bytes(), damaged)
        path.write_bytes(intact)
        self.assertEqual(user_notices.claim_due_scheduled_work(chat)[0], 'reply_later_due')

class LanWroteMeanwhileTests(ChatTestCase):
    def chat_with(self, replies, waiting):
        prompts = []

        def model(messages, **kwargs):
            if not prompts:
                for i, text in enumerate(waiting):
                    self.assertEqual(hub.submit(text, f'extra-{i}').status, 'accepted')
            prompts.append(list(messages))
            return replies[len(prompts) - 1], 10, 2, 0

        hub = Hub('Test', ActivityState(self.store.root / 'test/state.json'))
        chat = hub.chat = Chat(self.cfg, self.store, Budget(self.store), model, output=hub.output)
        chat.claim_steer, chat.steer_pending = hub.claim_steer, hub.input_coordinator.steer_pending
        return chat, prompts

    def assistant_rows(self):
        return [row['content'] for row in self.store.read('test/chat.jsonl') if row.get('role') == 'assistant']

    def test_done_does_not_end_the_turn_over_her_newer_message(self):
        chat, prompts = self.chat_with([
            _tool_message(('a', 'bubble_up', {'text': 'about dragons', 'done': True})),
            _tool_message(('b', 'bubble_up', {'text': 'oh, the money. sorry', 'done': True})),
        ], ['wait, my money!!'])
        self.assertEqual(chat.send('so, 一言难尽'), 'oh, the money. sorry')
        self.assertEqual(len(prompts), 2)
        self.assertIn('wait, my money!!', prompts[1][-1]['content'])
        self.assertEqual(self.assistant_rows(), ['oh, the money. sorry'])

    def test_plain_text_after_steer_is_not_swallowed_as_restatement(self):
        chat, prompts = self.chat_with([
            _tool_message(('a', 'bubble_up', {'text': 'bubble one'})),
            _text_message('answer to the new thing'),
        ], ['new thing'])
        self.assertEqual(chat.send('hi'), 'answer to the new thing')
        self.assertEqual(self.assistant_rows(), ['answer to the new thing'])

    def test_silence_is_reconsidered_when_she_writes_again(self):
        chat, prompts = self.chat_with([
            _tool_message(('a', 'stay_silent', {})),
            _tool_message(('b', 'bubble_up', {'text': 'ok ok I am here', 'done': True})),
        ], ['TALK BACK NOW'])
        self.assertEqual(chat.send('do not reply'), 'ok ok I am here')
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'replied')


class WaitWhileLanTypesTests(ChatTestCase):
    def hub(self):
        return Hub('Test', ActivityState(self.store.root / 'test/state.json'),
                   media_root=self.store.root / 'test/media')

    def test_only_the_recently_active_device_blocks_until_its_composer_closes(self):
        coordinator = self.hub().input_coordinator
        coordinator.set_composing(True, 'desktop', 1, source='desktop')
        coordinator.set_composing(True, 'desktop', 2, source='desktop', activity=False)
        self.assertTrue(coordinator.is_composing())

        coordinator.set_composing(True, 'phone-a', 1, source='phone')
        coordinator.set_composing(True, 'phone-b', 1, source='phone')
        coordinator.set_composing(True, 'desktop', 3, source='desktop', activity=False)
        self.assertTrue(coordinator.is_composing())

        coordinator.set_composing(False, 'phone-a', 2, source='phone')
        self.assertTrue(coordinator.is_composing(), 'another phone composer is still active')
        coordinator.set_composing(False, 'phone-b', 2, source='phone')
        self.assertFalse(coordinator.is_composing(), 'idle desktop focus must not hold the phone queue')

        coordinator.set_composing(True, 'desktop', 4, source='desktop')
        self.assertTrue(coordinator.is_composing(), 'real typing reclaims the active source')
        coordinator.set_composing(False, 'desktop', 5, source='desktop')
        self.assertFalse(coordinator.is_composing())

    def test_same_device_heartbeat_recovers_a_closed_lease_but_send_takes_ownership(self):
        from veil.server.input_coordinator import ChatInput

        coordinator = self.hub().input_coordinator
        coordinator.set_composing(True, 'phone', 1, source='phone')
        coordinator.set_composing(False, 'phone', 2, source='phone')
        self.assertFalse(coordinator.is_composing())
        coordinator.set_composing(True, 'phone', 3, source='phone', activity=False)
        self.assertTrue(coordinator.is_composing(), 'same-device lease renewal can recover a transient gap')

        coordinator.set_composing(False, 'phone', 4, source='phone')
        coordinator.set_composing(True, 'desktop', 1, source='desktop')
        coordinator.enqueue(ChatInput('sent from phone', None, message_id='phone-send', source='phone'))
        coordinator.take(0)
        self.assertFalse(coordinator.is_composing(include_queued=False),
                         'an accepted phone message takes ownership from a stale desktop lease')

    def test_stale_other_device_sequence_cannot_take_composer_ownership(self):
        coordinator = self.hub().input_coordinator
        coordinator.set_composing(True, 'phone', 4, source='phone')
        coordinator.set_composing(True, 'desktop', 10, source='desktop', activity=False)
        coordinator.set_composing(False, 'desktop', 9, source='desktop')
        coordinator.set_composing(True, 'desktop', 11, source='desktop', activity=False)
        self.assertTrue(coordinator.is_composing())
        coordinator.set_composing(False, 'phone', 5, source='phone')
        self.assertFalse(coordinator.is_composing(), 'a stale/heartbeat desktop lease cannot take ownership')

    def test_lines_sent_while_she_keeps_typing_are_read_together(self):
        import threading
        import time
        hub = self.hub()
        hub.input_coordinator.enqueue(ChatInput('wait', None, None, 'id-1', persisted=False))
        hub.input_coordinator.set_composing(True)

        def keep_typing_then_send():
            for _ in range(5):
                time.sleep(0.1)
                hub.input_coordinator.set_composing(True)
            hub.input_coordinator.enqueue(ChatInput('listen to me', None, None, 'id-2', persisted=False))
            hub.input_coordinator.set_composing(False)

        worker = threading.Thread(target=keep_typing_then_send)
        worker.start()
        batch = hub.input_fn()
        worker.join()
        self.assertEqual([row['content'] for row in batch.user_events], ['wait', 'listen to me'])

    def test_sticker_panel_or_upload_is_composing_too(self):
        # P2-1: while she is choosing a sticker (or attaching a photo), Peter does not answer the old line.
        import threading
        import time
        hub = self.hub()
        hub.input_coordinator.enqueue(ChatInput('first', None, None, 'id-1', persisted=False))
        hub.input_coordinator.set_composing(True)

        def finish_the_expression():
            time.sleep(0.3)
            hub.input_coordinator.enqueue(ChatInput('[表情包：fictional/pack]', None, None, 'id-2', persisted=False))
            hub.input_coordinator.set_composing(False)

        worker = threading.Thread(target=finish_the_expression)
        worker.start()
        batch = hub.input_fn()
        worker.join()
        self.assertEqual([row['content'] for row in batch.user_events],
                         ['first', '[表情包：fictional/pack]'])

    def test_voice_transcription_holds_wait_and_stale_composing_clears_at_ceiling(self):
        import threading
        import time
        from unittest.mock import patch
        hub = self.hub()
        hub.input_coordinator.enqueue(ChatInput('first', None, None, 'id-1', persisted=False))
        with hub.cond:
            hub.input_coordinator.set_transcribing(True)

        def finish_transcription():
            time.sleep(0.25)
            with hub.cond:
                hub.input_coordinator.enqueue(ChatInput('after voice', None, None, 'id-2', persisted=False))
                hub.input_coordinator.set_transcribing(False)
                hub.cond.notify_all()

        worker = threading.Thread(target=finish_transcription)
        worker.start()
        batch = hub.input_fn()
        worker.join()
        self.assertEqual([row['content'] for row in batch.user_events], ['first', 'after voice'])

        hub2 = self.hub()
        hub2.input_coordinator.enqueue(ChatInput('stuck', None, None, 'id-3', persisted=False))
        with patch('veil.server.input_coordinator.TYPING_MAX_WAIT_SECONDS', 0.15):
            hub2.input_coordinator.set_composing(True)
            hub2.input_fn()
        self.assertFalse(hub2.is_user_composing())

    def test_manual_reply_still_waits_and_inflight_result_waits_again(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        hub = self.hub()
        started, finish = threading.Event(), threading.Event()

        def model(*_a, **_kw):
            started.set()
            self.assertTrue(finish.wait(4))
            return SimpleNamespace(content='Now I can answer.', tool_calls=[]), 10, 2, 0

        chat = Chat(self.cfg, self.store, Budget(self.store), model, output=hub.output)
        self.addCleanup(chat.mcp_services.close)
        hub.chat = chat
        chat.wait_for_composer = lambda: hub.input_coordinator.wait_for_complete_expression(interruptible=True)
        hub.input_coordinator.set_composing(True, 'phone')
        with ThreadPoolExecutor(max_workers=1) as pool:
            turn = pool.submit(chat.send, 'Please reply', force_reply=True, persist_user=False)
            try:
                self.assertFalse(started.wait(0.15))
                hub.input_coordinator.set_composing(False, 'phone')
                self.assertTrue(started.wait(4))
                hub.input_coordinator.set_composing(True, 'stickers')
                finish.set()
                self.assertFalse(any(r['role'] == 'assistant' for r in self.store.read(chat.path)))
                with self.assertRaises(TimeoutError):
                    turn.result(timeout=0.18)
                self.assertFalse(any(r['role'] == 'assistant' for r in self.store.read(chat.path)))
                hub.input_coordinator.set_composing(False, 'stickers')
                self.assertEqual(turn.result(timeout=4), 'Now I can answer.')
            finally:
                finish.set()
                hub.input_coordinator.set_composing(False, 'phone')
                hub.input_coordinator.set_composing(False, 'stickers')

    def test_composing_heartbeat_survives_max_wait_and_detached_window_cannot_clear_main(self):
        import threading
        import time
        from unittest.mock import patch

        hub = self.hub()
        hub.input_coordinator.set_composing(True, client_id='main-win')
        hub.input_coordinator.set_composing(False, client_id='detached-activity')
        self.assertTrue(hub.is_user_composing())

        hub.input_coordinator.enqueue(ChatInput('first', None, None, 'id-1', persisted=False))

        def keep_recording():
            time.sleep(0.06)
            hub.input_coordinator.set_composing(True, client_id='main-win')
            time.sleep(0.06)
            hub.input_coordinator.set_composing(True, client_id='main-win')
            time.sleep(0.06)
            hub.input_coordinator.enqueue(ChatInput('voice-note', None, None, 'id-2', persisted=False))
            hub.input_coordinator.set_composing(False, client_id='main-win')

        worker = threading.Thread(target=keep_recording)
        with patch('veil.server.input_coordinator.TYPING_MAX_WAIT_SECONDS', 0.12):
            worker.start()
            batch = hub.input_fn()
        worker.join()
        self.assertEqual([row['content'] for row in batch.user_events], ['first', 'voice-note'])
        self.assertFalse(hub.is_user_composing())

    def test_send_gap_expires_without_a_client_timer_and_real_input_takes_over(self):
        from veil.server.input_coordinator import InputCoordinator
        coord = InputCoordinator(clock=lambda: clock)
        clock = 10
        coord.set_composing(True, 'phone', 1)
        coord.set_composing(False, 'phone', 2, sent=True, activity=False)
        clock += 1
        self.assertTrue(coord.is_composing())
        clock += .3
        self.assertFalse(coord.is_composing())
        coord.set_composing(True, 'phone', 4)
        coord.set_composing(False, 'phone', 3, sent=True)
        clock += 2
        self.assertTrue(coord.is_composing())
        coord.set_composing(False, 'phone', 5)
        self.assertFalse(coord.is_composing())

    def test_delayed_composing_request_cannot_undo_a_newer_state(self):
        hub = self.hub()
        for first in (False, True):
            with self.subTest(newer_state=first):
                client = f'window-{first}'
                hub.input_coordinator.set_composing(first, client_id=client, seq=20)
                hub.input_coordinator.set_composing(not first, client_id=client, seq=19)
                self.assertEqual(hub.is_user_composing(), first)
                hub.input_coordinator.set_composing(False, client_id=client, seq=21)

    def test_composing_order_survives_expiry_and_unsequenced_cancel(self):
        hub = self.hub()
        with patch('veil.server.web_agent.time.monotonic', return_value=100):
            hub.input_coordinator.set_composing(True, client_id='desk', seq=2)
            hub.input_coordinator.set_composing(False, client_id='desk')  # The desktop draft-cancel path has no seq.
            hub.input_coordinator.set_composing(True, client_id='desk', seq=1)
            self.assertFalse(hub.is_user_composing())
            hub.input_coordinator.set_composing(True, client_id='phone', seq=3)
        with patch('veil.server.web_agent.time.monotonic', return_value=200):
            self.assertFalse(hub.is_user_composing())
            hub.input_coordinator.set_composing(True, client_id='phone', seq=2)
            self.assertFalse(hub.is_user_composing())
            hub.input_coordinator.set_composing(True, client_id='phone', seq=4)
            self.assertTrue(hub.is_user_composing())

    def test_live_composer_is_not_cleared_while_waiting(self):
        from concurrent.futures import ThreadPoolExecutor

        hub = self.hub()
        hub.input_coordinator.set_composing(True, 'phone')
        hub.input_coordinator.enqueue(ChatInput('before choosing', None, None, 'id-1', persisted=False))
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(hub.input_fn)
            try:
                with self.assertRaises(TimeoutError):
                    waiting.result(timeout=0.16)
                self.assertTrue(hub.is_user_composing())
                hub.input_coordinator.enqueue(ChatInput('[表情包：fictional/pack]', None, None, 'id-2', persisted=False))
            finally:
                hub.input_coordinator.set_composing(False, 'phone')
            batch = waiting.result(timeout=2)
        self.assertEqual(len(batch.user_events), 2)


if __name__ == '__main__':
    unittest.main()
