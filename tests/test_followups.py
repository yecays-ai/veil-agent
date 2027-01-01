import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.chat_fixture import ChatTestCase, _model_script, _text_message, _tool_message
from veil.chat import delivery as chat_delivery
from veil.chat import followup_context, followups, processing
from veil.chat import reply_cadence as chat_cadence
from veil.chat.message_actions import delete_messages, edit_message
from veil.core.agent_types import RequestFailed
from veil.core.veil_agent import ActivityState, Budget, Chat
from veil.server.chat_timeline import restore_chat_timeline
from veil.server.web_agent import Hub
from veil.tools import user_notices


@contextmanager
def minutes_later(minutes):
    with patch.object(chat_cadence, 'datetime', wraps=datetime) as clock:
        clock.now.return_value = datetime.now().astimezone() + timedelta(minutes=minutes)
        yield


class FollowupTests(ChatTestCase):
    def scripted_chat(self, *steps):
        model, seen = _model_script(*steps)
        return Chat(self.cfg, self.store, Budget(self.store), model, output=Mock()), seen

    def test_future_reminders_keep_the_whole_note(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock())
        for i in reversed(range(100)):
            args = dict(minutes=7 * 1440 + i, note='记' * 301)
            self.assertEqual(followups.invoke(chat, 'reply_later', args)[1], '成功')
        self.assertEqual([r['note'] for r in followups.pending(chat)], ['记' * 301] * 100)
        first = followups.pending(chat)[-1]
        self.assertIn(first['id'], followups.pending_context(chat))
        args, raw = {}, ''
        while True:
            page = json.loads(followups.invoke(chat, 'reply_later', args)[0])
            raw += page['text']
            if page['next_offset'] is None:
                break
            args = dict(offset=page['next_offset'], version=page['version'])
        self.assertEqual(len(raw.splitlines()), 100)
        self.assertEqual(followups.invoke(chat, 'reply_later', dict(minutes=1))[1], '被拒绝')
        self.assertEqual(followups.invoke(chat, 'reply_later', dict(minutes=1, ref='memory:1'))[1], '成功')

    def test_due_renewal_normalizes_note_and_survives_supplement(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock())
        args = dict(minutes=1, note=' check game ')
        self.assertIn('Saved', followups.invoke(chat, 'reply_later', args)[0])
        with minutes_later(2):
            chat.turn.followup = chat.claim_due_reply_later()
        due = chat.turn.followup['id']
        result = followups.invoke(chat, 'reply_later', args)[0]
        self.assertIn('Saved', result)
        successor, = followups.pending(chat)
        self.assertNotEqual(successor['id'], due)
        chat.turn.begin_supplement()
        self.assertFalse(chat.turn.new_followups)
        followups.invoke(chat, 'stay_silent', {})
        self.assertEqual(chat.turn.resolve_outcome()[0], 'silent')
        self.assertFalse(followups.pending(chat)[0]['deferred'])
        chat.turn.begin_supplement()
        self.assertIn('Updated ' + successor['id'], followups.invoke(chat, 'reply_later', dict(id=due, minutes=2))[0])
        self.assertEqual(len(followups.pending(chat)), 1)
        self.assertIn('cancelled_by_peter', followups.invoke(chat, 'reply_later', dict(id=due, cancel=True))[0])
        self.assertFalse(followups.pending(chat))

    def test_edited_long_source_note_can_be_rescheduled_without_replacing_note(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock())
        ids = ['x' * 39 + str(i) for i in range(8)]
        for mid in ids:
            self.store.append(chat.path, dict(role='user', message_id=mid, content='original'))
        chat.history_events = self.store.read(chat.path)
        chat.turn.input_message_ids = tuple(ids)
        followups.invoke(chat, 'reply_later', dict(minutes=3, note='original'))
        row, = followups.pending(chat)
        edit_message(chat, ids[0], 'revised')
        changed, = followups.pending(chat)
        self.assertGreater(len(changed['note']), 300)
        self.assertIn('Updated', followups.invoke(chat, 'reply_later', dict(id=row['id'], minutes=4))[0])
        self.assertEqual(followups.pending(chat)[0]['source_ids'], ids)
        self.assertIn('Updated', followups.invoke(chat, 'reply_later', dict(id=row['id'], note='a' * 301))[0])

    def test_silence_selects_a_reminder_and_failed_save_does_not_end_the_turn(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock())
        chat.turn.input_message_ids = ('question',)
        self.store.append(chat.path, dict(role='user', message_id='question', content='tea'))
        for note in ('tea', 'game'):
            followups.invoke(chat, 'reply_later', dict(minutes=5, note=note))
        first, second = chat.turn.new_followups
        with patch.object(self.store, 'replace', side_effect=OSError):
            self.assertEqual(followups.invoke(chat, 'stay_silent', dict(id=first))[1], '出错')
        self.assertFalse(chat.turn.turn_done)
        self.assertEqual(followups.invoke(chat, 'stay_silent', dict(id=first))[1], '成功')
        self.assertEqual([r['deferred'] for r in followups.pending(chat)], [True, False])
        answered, _ = followups.pending(chat)
        edit_message(chat, 'question', 'coffee')
        self.assertEqual(followups.cancel(chat, answered=answered), 1)
        self.assertEqual([r['id'] for r in followups.pending(chat)], [second])

    def test_reply_later_cancel_in_tool_loop_allows_continued_conversation(self):
        chat, _ = self.scripted_chat(
            _tool_message(('call_later', 'reply_later', {'minutes': 5, 'note': 'wait'}),
                          ('call_cancel', 'reply_later', {'cancel': True})),
            _tool_message(('call_send', 'bubble_up', {'text': 'nevermind, here is the answer', 'done': True})),
        )
        res = chat.send('can you help?')
        self.assertEqual(res, 'nevermind, here is the answer')
        self.assertFalse(chat.turn.new_followups)
        followups.invoke(chat, 'reply_later', dict(cancel=True))
        self.assertEqual(chat.turn.ending, 'bubble')
        self.assertEqual(processing.processing_batches(chat)[chat.turn.processing_batch]['state'], 'replied')

    def seed_due_reply_later(self, row_id='rl-1', state='pending', **fields):
        self.store.replace('test/reply-later.json', {'pending': [{
            'id': row_id, 'batch_id': 'batch-1', 'due': '2020-01-01T00:00:00+08:00',
            'note': 'think again', 'state': state, **fields}], 'wake_log': []})

    def test_request_reply_consumes_a_legacy_reminder_matched_by_request(self):
        chat, _ = self.scripted_chat(_tool_message(('wait', 'stay_silent', {})), _text_message('Now.'))
        chat.send('Tea?', message_id='question')
        self.seed_due_reply_later(reply_origin=processing.processing_batches(chat)['question']['request_id'])
        chat_cadence.request_reply(chat, {}, Mock())
        self.assertFalse(followups.pending(chat))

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
        migrated = pending()
        self.assertEqual((migrated['state'], migrated['deferred']), ('pending', True))
        self.assertEqual((migrated['reply_route'], migrated['source_ids']), ([None], []))
        chat.user_stop.clear()
        chat.wait_for_composer = None
        chat.model.side_effect = None
        chat.model.return_value = _text_message('Delivered'), 10, 2, 0
        chat_cadence.request_reply(chat, {}, Mock())
        self.assertTrue(chat.turn.delivered)
        self.assertEqual(pending()['state'], 'cancelled_by_request_reply')

    def test_request_reply_only_consumes_the_selected_reminder(self):
        chat, _ = self.scripted_chat(
            _tool_message(('one', 'reply_later', {'minutes': 1, 'note': 'first'}), ('wait', 'stay_silent', {})),
            _tool_message(('two', 'reply_later', {'minutes': 2, 'note': 'second'}), ('wait', 'stay_silent', {})),
            _text_message('second answer'), _text_message('first answer'),
        )
        chat.send('first', message_id='first')
        chat.send('second', message_id='second')
        chat_cadence.request_reply(chat, {}, Mock())
        reopened = Chat(self.cfg, self.store, Budget(self.store), chat.model)
        with minutes_later(3):
            due = reopened.claim_due_reply_later()
            self.assertEqual(due and due['batch_id'], 'first')
            chat_cadence.reply_later_due(reopened, due, Mock())
            self.assertIsNone(reopened.claim_due_reply_later())
        answers = [r['input_message_ids'] for r in self.store.read(chat.path) if r['role'] == 'assistant']
        self.assertEqual(answers, [['second'], ['first']])

    def test_reply_later_daily_cap_over_100_and_next_day_reset(self):
        cfg = replace(self.cfg, tools={**self.cfg.tools, 'reply_later_daily_wakes': 101})
        chat = Chat(cfg, self.store, Budget(self.store), Mock())
        current = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
        row = dict(batch_id='batch-1', due=(current - timedelta(minutes=1)).isoformat(),
                   note='think again', state='pending', source_ids=[], reply_route=[None])
        followups.save(chat, {'pending': [dict(row, id='first'), dict(row, id='second')],
                              'wake_log': [(current - timedelta(days=1)).isoformat()]
                              + [(current - timedelta(minutes=i)).isoformat() for i in range(100)]})
        with patch.object(chat_cadence, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = current
            self.assertEqual(chat.claim_due_reply_later()['id'], 'first')
            self.assertEqual(len(followups.read(chat)['wake_log']), 101)
            with patch.object(followups, 'datetime', wraps=datetime) as shown_clock:
                shown_clock.now.return_value = current
                self.assertIn('0 wakes left today', followups.pending_context(chat))
            self.assertEqual(chat.claim_due_reply_later(), {'daily_cap': current.date().isoformat()})
            self.assertEqual(followups.pending(chat)[0]['id'], 'second')
            clock.now.return_value = current + timedelta(days=1)
            self.assertEqual(chat.claim_due_reply_later()['id'], 'second')
            self.assertEqual(followups.read(chat)['wake_log'], [clock.now.return_value.isoformat()])

    def test_overdue_followup_waits_for_quiet_hours_to_end_without_spending_a_wake(self):
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock())
        self.seed_due_reply_later()
        chat.autonomy_controller = Mock()
        chat.autonomy_controller.in_quiet.side_effect = [True, False]
        self.assertIsNone(chat.claim_due_reply_later())
        self.assertEqual(followups.read(chat)['wake_log'], [])
        self.assertEqual(chat.claim_due_reply_later()['id'], 'rl-1')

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
        self.assertEqual(followups.read(chat)['pending'][0]['state'], 'claimed')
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
        self.seed_due_reply_later('rl-3')
        with patch.object(chat, 'send', side_effect=RequestFailed('模型接口出错。')):
            chat_cadence.reply_later_due(chat, chat.claim_due_reply_later(), Mock())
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
        model = Mock(return_value=(_tool_message(('defer', 'reply_later', {'minutes': 1, 'note': 'old note'}), ('wait', 'stay_silent', {})), 10, 2, 0))
        chat = Chat(self.cfg, self.store, Budget(self.store), model)
        chat.send('Later please', message_id='deferred')
        self.assertIn('old note', followups.pending_context(chat))
        delete_messages(chat, ['deferred'])
        reopened = Chat(self.cfg, self.store, Budget(self.store), model)
        self.assertIsNone(followups.pending_context(reopened))
        saved = json.loads((self.store.root / 'test/reply-later.json').read_text(encoding='utf-8'))
        self.assertEqual((saved['pending'][0]['state'], saved['pending'][0]['note']), ('cancelled', ''))
        self.assertEqual(model.call_count, 1)

    def test_deferred_note_does_not_reintroduce_an_edited_or_removed_input(self):
        chat, requests = self.scripted_chat(
            _tool_message(('later', 'reply_later', {'minutes': 1, 'note': 'old clue'}), ('wait', 'stay_silent', {})), _text_message('Got it'))
        chat.send('old clue\nmore', user_events=[{'content': 'old clue', 'message_id': 'a'},
                                                {'content': 'more', 'message_id': 'b'}])
        edit_message(chat, 'a', 'corrected')
        self.assertNotIn('old clue', followups.pending_context(chat))
        delete_messages(chat, ['a'])
        reopened = Chat(self.cfg, self.store, Budget(self.store), chat.model)
        chat_cadence.request_reply(reopened, {}, Mock())
        self.assertIn('chat:b', str(requests[-1][0]))
        self.assertNotIn('old clue', str(requests[-1][0]))
        self.assertIsNone(followups.pending_context(reopened))

    def test_deferred_regeneration_replaces_only_after_delivery_across_restart(self):
        chat, prompts = self.scripted_chat(_text_message('initial wording'),
                                       _tool_message(('later', 'reply_later', {'minutes': 1, 'note': 'finish later'}), ('wait', 'stay_silent', {})),
                                       _text_message('revised wording'))
        chat.send('question', message_id='source')
        chat.send(**processing.prepare_regeneration(chat, processing.latest_reply_message_id(chat)))
        self.assertEqual(self.store.read(chat.path)[-1]['content'], 'initial wording')
        reopened = Chat(self.cfg, self.store, Budget(self.store), chat.model)
        with minutes_later(2):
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
        for remove_answer in (True, False):
            source = 'question-' + str(remove_answer)
            chat, _ = self.scripted_chat(_text_message('initial'),
                                     _tool_message(('later', 'reply_later', {'minutes': 1, 'note': 'discard this'}), ('wait', 'stay_silent', {})))
            chat.send('question', message_id=source)
            original = processing.latest_reply_message_id(chat)
            chat.send(**processing.prepare_regeneration(chat, original))
            self.assertIn('discard this', followups.pending_context(chat))
            delete_messages(chat, [original if remove_answer else source])
            reopened = Chat(self.cfg, self.store, Budget(self.store), chat.model)
            self.assertIsNone(followups.pending_context(reopened))

    def test_followup_continues_chat_and_is_manageable_during_autonomy(self):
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
        self.assertNotIn('garden:table', prompt)
        block = next(m['content'] for m in seen[-1][0] if 'Pending reply_later' in str(m['content']))
        food = json.loads(block.splitlines()[1])
        game = followups.pending(chat)[1]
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
        self.assertNotIn('check move', followups.pending_context(chat))
        with minutes_later(3):
            due = chat.claim_due_reply_later()
        self.assertEqual(due['id'], food['id'])
        with patch('veil.chat.request_context.TurnContext._recall', return_value=[]) as recall:
            chat_cadence.reply_later_due(chat, due, Mock())
            self.assertEqual(recall.call_args.args[0], 'check delivery')
        self.assertIn('check delivery', str(seen[-1][0]))
        self.assertIsNone(followups.pending_context(chat))

    def test_followup_shows_rescheduled_event_and_cancels_only_that_id(self):
        cfg = self.cfg
        cfg.models.save({'builtin_overrides': {'fake': {'max_input_tokens': 16000}}})
        model, seen = _model_script(_text_message('Checking.'), _text_message('Moved.'))
        chat = Chat(cfg, self.store, Budget(self.store), model, output=Mock())
        event = chat.life_records.write(dict(kind='event', title='Interview', date='2027-01-04', time='10:30'), 'user')
        for note, ref in [('interview', 'life:' + event['id']), ('lunch', '')]:
            self.assertEqual(followups.invoke(chat, 'reply_later', dict(minutes=5, note=note, ref=ref))[1], '成功')
        chat.send('My plans?', message_id='plans')
        def visible():
            block = next(m['content'] for m in seen[-1][0] if 'Pending reply_later' in str(m['content']))
            return [json.loads(line) for line in block.splitlines()[1:]]
        first, = visible()
        second = followups.pending(chat)[1]
        self.assertEqual(first['current']['time'], '10:30')
        chat.life_records.write(dict(id=event['id'], time='12:30'), 'user')
        chat.send('free time', autonomy=True, persist_user=False)
        self.assertEqual(visible()[0]['current']['time'], '12:30')
        cancel = dict(id=first['id'], cancel=True)
        self.assertEqual(followups.invoke(chat, 'reply_later', cancel)[1], '成功')
        self.assertEqual(followups.invoke(chat, 'reply_later', cancel)[1], '被拒绝')
        self.assertEqual([r['id'] for r in followups.pending(chat)], [second['id']])

    def test_revised_followup_survives_reopen_until_sources_change_again(self):
        chat, seen = self.scripted_chat(
            _tool_message(('save', 'reply_later', dict(note='old plan', minutes=3, ref='garden:old'))),
            _text_message('Sure.'), _text_message('Checking.'))
        chat.send('plan', user_events=[dict(message_id='a', content='old'), dict(message_id='b', content='other')])
        edit_message(chat, 'a', 'changed')
        chat.send('check', message_id='c')
        block = next(m['content'] for m in seen[-1][0] if 'Pending reply_later (' in str(m['content']))
        row = json.loads(block.splitlines()[1])
        self.assertNotIn('ref', row)
        self.assertIn('Recheck', row['note'])
        for note in ('revised plan', 'final plan'):
            edit = dict(id=row['id'], note=note, ref='garden:new', minutes=2)
            chat.model, actions = _model_script(_tool_message(('edit', 'reply_later', edit)),
                                                 _tool_message(('list', 'reply_later', {})), _text_message('Okay.'))
            chat.send('update')
            receipts = {m['tool_call_id']: m['content'] for m in actions[-1][0] if m['role'] == 'tool'}
            self.assertIn('Updated', receipts['edit'])
            self.assertIn(note, receipts['list'])
            chat = Chat(self.cfg, self.store, Budget(self.store), Mock())
            self.assertIn('garden:new', followups.pending_context(chat))
            if note == 'revised plan':
                delete_messages(chat, ['b'])
                self.assertNotIn(note, followups.pending_context(chat))
        with minutes_later(3):
            due = chat.claim_due_reply_later()
        chat.model, seen = _model_script(
            _tool_message(('renew', 'reply_later', dict(id=due['id'], minutes=2)), ('wait', 'stay_silent', {})))
        chat.history_events = []  # The source has left the recent window.
        chat_cadence.reply_later_due(chat, due, Mock())
        self.assertIn('final plan', str(seen[0][0]))
        self.assertIn('garden:new', str(seen[0][0]))
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock())
        renewed, = followups.pending(chat)
        self.assertEqual((renewed['note'], renewed['ref'], renewed['source_ids']), ('final plan', 'garden:new', ['a']))
        edit_message(chat, 'a', 'one more change')
        self.assertNotIn('final plan', followups.pending_context(chat))

    def test_failed_answer_does_not_turn_a_private_reminder_into_a_deferred_reply(self):
        chat, seen = self.scripted_chat(
            _tool_message(('side', 'reply_later', dict(minutes=5, note='check game', ref='garden:7'))),
            RequestFailed('offline'), _text_message('Answer now.'))
        with self.assertRaises(RequestFailed):
            chat.send('How are you?', message_id='question')
        chat = Chat(self.cfg, self.store, Budget(self.store), chat.model)
        batches = processing.processing_batches(chat)
        self.assertEqual(batches['question']['state'], 'failed')
        self.assertIn('offline', processing.unresolved_chat_notice(chat, batches)[1])
        chat_cadence.request_reply(chat, {}, Mock())
        self.assertNotIn('Your reply_later note: check game', str(seen[-1][0]))
        self.assertEqual(self.store.read(chat.path)[-1]['input_message_ids'], ['question'])
        self.assertIn('check game', followups.pending_context(chat))

    def test_listing_unchanged_followups_does_not_count_as_progress(self):
        cfg = replace(self.cfg, tools={**self.cfg.tools, 'max_steps': 0})
        model, _ = _model_script(*[_tool_message((str(i), 'reply_later', {})) for i in range(10)],
                                 _text_message('Should have paused.'))
        chat = Chat(cfg, self.store, Budget(self.store), model)
        with self.assertRaisesRegex(RequestFailed, '工具结果反复没有变化'):
            chat.send('check reminders')

    def test_request_reply_targets_new_silent_input_not_an_older_side_reminder(self):
        for autonomous in (False, True):
            key = 'drink' + str(autonomous)
            first = [] if autonomous else [('first', 'bubble_up', dict(text='Checking.'))]
            chat, seen = self.scripted_chat(
                _tool_message(*first, ('later', 'reply_later', dict(minutes=5, note='game', ref='garden:7'))),
                _text_message('Okay.'), _tool_message(('quiet', 'stay_silent', {})), _text_message('Tea.'))
            chat.send('board', autonomy=autonomous, persist_user=not autonomous, message_id='board' + key)
            if autonomous:
                self.assertNotIn('chat:board', followups.pending_context(chat))
            chat.send('Tea or coffee?', message_id=key)
            chat_cadence.request_reply(chat, {}, Mock())
            self.assertEqual(self.store.read(chat.path)[-1]['input_message_ids'], [key])
            self.assertEqual(processing.processing_batches(chat)[key]['state'], 'replied')
            self.assertNotIn('Your reply_later note: game', str(seen[-1][0]))
            self.assertEqual(followups.cancel(chat), 1)

    def test_due_id_edits_and_cancels_one_successor(self):
        self.seed_due_reply_later()
        chat, seen = self.scripted_chat(
            _tool_message(('a', 'reply_later', dict(id='rl-1', minutes=4)),
                          ('b', 'reply_later', dict(id='rl-1', minutes=7))),
            _tool_message(('cancel', 'reply_later', dict(id='rl-1', cancel=True))),
            _tool_message(('renew', 'reply_later', dict(id='rl-1', minutes=30))),
            _tool_message(('clear', 'reply_later', dict(cancel=True))),
            _tool_message(('finish', 'reply_later', dict(id='rl-1', complete=True))),
            _text_message('Done.'))
        chat_cadence.reply_later_due(chat, chat.claim_due_reply_later(), Mock())
        results = [m['content'] for m in seen[-1][0] if m['role'] == 'tool']
        new_id = results[0].split()[1]
        self.assertIn('Updated ' + new_id, results[1])
        self.assertIn(new_id, results[2])
        self.assertIn('Saved', results[3])
        self.assertIn('Cancelled 1', results[4])
        self.assertIn('Already due', results[5])
        self.assertFalse(followups.pending(Chat(self.cfg, self.store, Budget(self.store), chat.model)))

    def test_one_immediate_reply_keeps_siblings_and_can_add_a_followup(self):
        chat, seen = self.scripted_chat(
            _tool_message(('a', 'reply_later', dict(minutes=5, note='food')),
                          ('b', 'reply_later', dict(minutes=6, note='game')),
                          ('wait', 'stay_silent', {})),
            _tool_message(('c', 'reply_later', dict(minutes=8, note='bus'))), _text_message('Now.'))
        chat.send('Both', message_id='both')
        chat_cadence.request_reply(chat, {}, Mock())
        names = {schema['function']['name'] for schema in seen[1][1]}
        self.assertIn('reply_later', names)
        self.assertNotIn('stay_silent', names)
        pending = followups.pending(chat)
        self.assertEqual([row['note'] for row in pending], ['food', 'bus'])

    def test_request_reply_keeps_an_explicit_reschedule(self):
        self.seed_due_reply_later()
        chat, _ = self.scripted_chat(_tool_message(('edit', 'reply_later', dict(id='rl-1', minutes=10))),
                                 _text_message('Now.'))
        chat_cadence.request_reply(chat, {}, Mock())
        row, = followups.pending(chat)
        self.assertEqual(row['id'], 'rl-1')
        self.assertFalse(row['due'].startswith('2020'))

    def test_regenerated_answer_keeps_its_side_reminder_across_restart(self):
        chat, _ = self.scripted_chat(_text_message('old'),
                                 _tool_message(('a', 'reply_later', dict(minutes=3, note='food'))),
                                 _text_message('new'), _text_message('Arrived?'))
        chat.send('meal', message_id='meal')
        chat.send(**processing.prepare_regeneration(chat, processing.latest_reply_message_id(chat)))
        chat = Chat(self.cfg, self.store, Budget(self.store), chat.model)
        due, = followups.pending(chat)
        self.assertNotIn('regenerate', due)
        chat_cadence.reply_later_due(chat, due, Mock())
        self.assertEqual([r['content'] for r in self.store.read(chat.path)], ['meal', 'new', 'Arrived?'])

    def test_game_can_renew_by_due_id_or_same_arguments(self):
        for by_id in (True, False):
            args = dict(minutes=3, note='check game', ref='garden:table')
            chat, _ = self.scripted_chat(_tool_message(('first', 'reply_later', args)), _text_message('Okay.'))
            chat.send('game', message_id='game' + str(by_id))
            with minutes_later(4):
                due = chat.claim_due_reply_later()
            renewal = dict(id=due['id'], minutes=3) if by_id else args
            chat.model, _ = _model_script(
                _tool_message(('renew', 'reply_later', renewal)),
                _tool_message(('revise', 'reply_later', {**renewal, 'minutes': 5}), ('wait', 'stay_silent', {})))
            chat_cadence.reply_later_due(chat, due, Mock())
            new, = followups.pending(chat)
            self.assertNotEqual(new['id'], due['id'])
            self.assertEqual((new['ref'], new['note']), ('garden:table', 'check game'))
            followups.cancel(chat)

    def test_renewal_and_new_note_can_coexist(self):
        self.seed_due_reply_later()
        model, seen = _model_script(
            _tool_message(('renew', 'reply_later', dict(id='rl-1', minutes=2)),
                          ('new', 'reply_later', dict(note='ask about tea', minutes=5))),
            _text_message('Checked.'))
        output = []
        chat = Chat(self.cfg, self.store, Budget(self.store), model, output=output.append)
        chat_cadence.reply_later_due(chat, chat.claim_due_reply_later(), output.append)
        results = {m['tool_call_id']: m['content'] for m in seen[-1][0] if m['role'] == 'tool'}
        self.assertIn('Saved', results['renew'])
        self.assertIn('Saved', results['new'])
        self.assertEqual(len(followups.pending(chat)), 2)

    def test_sticky_directory_and_link_show_revision_without_unsolicited_content(self):
        chat, seen = self.scripted_chat(_text_message('Hi.'))
        life = chat.life_records
        row = life.write(dict(kind='sticky', content='fridge secret'), 'user')
        chat.send('hello', message_id='hello')
        self.assertIn(row['id'], str(seen[0][0]))
        self.assertNotIn('fridge secret', str(seen[0][0]))
        ref = dict(ref='life:' + row['id'])
        before = json.loads(followup_context.describe_followup(chat, ref))['current']
        self.assertEqual(before['kind'], 'sticky')
        revisions = {}
        life.invoke(dict(action='list', kind='sticky'), revisions=revisions)
        life.write(dict(row, content='changed'), 'user', expected_revision=row['revision'])
        after = json.loads(followup_context.describe_followup(chat, ref))['current']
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
            return json.loads(followup_context.describe_followup(chat, dict(ref=ref)))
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

    def test_thought_detail_pages_all_links_and_rejects_changed_task_version(self):
        from veil.chat.reply_text import manage_thought

        chat = Chat(self.cfg, self.store, Budget(self.store), Mock())
        self.addCleanup(chat.mcp_services.close)
        idea = manage_thought(chat, dict(action='create', text='A long-running idea'))[0].split()[1]
        args = dict(action='detail', thought_id=idea)
        for i in range(170):
            task = dict(action='create', title=f'Part {i}', goal='make it', thought_id=idea,
                        status='completed', progress_update='finished')
            self.assertEqual(chat.long_tasks.invoke('quest_update', task)[1], '成功')
        for linked_memories in ([], ['m' + str(i).zfill(79) for i in range(60)]):
            for mid in linked_memories:
                self.assertEqual(manage_thought(chat, dict(action='touch', thought_id=idea, memory_id=mid))[1], '成功')
            params = dict(args, limit=600)
            pages = []
            while True:
                raw, state, _ = manage_thought(chat, params)
                self.assertEqual(state, '成功', raw)
                self.assertLessEqual(len(raw.encode('utf-8')), 8192)
                page = json.loads(raw)
                pages.append(page['text'])
                if page['next_offset'] is None:
                    break
                self.assertGreater(page['next_offset'], params.get('offset', 0))
                params.update(offset=page['next_offset'], version=page['version'])
            body = ''.join(pages)
            before_tasks, task_json = body.split('\n\nLinked tasks: ')
            text, memory_json = before_tasks.split('\n\nSource memory IDs: ')
            self.assertEqual(text, 'A long-running idea')
            self.assertEqual(json.loads(memory_json), linked_memories)
            self.assertEqual(json.loads(task_json), chat.long_tasks.for_thought(idea))
        first = json.loads(manage_thought(chat, dict(args, limit=600))[0])
        task = dict(action='create', title='New part', goal='make it', thought_id=idea)
        self.assertEqual(chat.long_tasks.invoke('quest_update', task)[1], '成功')
        result, state, _ = manage_thought(chat, dict(args, offset=first['next_offset'], version=first['version']))
        self.assertEqual(state, '被拒绝', result)
        self.assertIn('Record changed', result)

    def test_second_postponement_succeeds_without_chat_error(self):
        model, _ = _model_script(
            _tool_message(('first', 'reply_later', dict(minutes=5, note='first')), ('wait', 'stay_silent', {})),
            _tool_message(('second', 'reply_later', dict(minutes=5, note='second')), ('wait2', 'stay_silent', {})),
            _text_message('Ready now'))
        output = []
        chat = Chat(self.cfg, self.store, Budget(self.store), model, output=output.append)
        self.assertEqual(chat.send('Reply when ready', message_id='deferred'), '')
        self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'reply_later')
        with minutes_later(6):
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
        chat.model, _ = _model_script(_text_message('Still here.'))
        chat_cadence.request_reply(chat, {}, Mock())
        self.assertEqual(self.store.read(chat.path)[-1]['content'], 'Still here.')
        for args in ({}, {'minutes': 5, 'note': 'never overwrite'}, {'cancel': True}):
            detail, result, _ = followups.invoke(chat, 'reply_later', args)
            self.assertEqual(result, '出错')
            self.assertIn('原记录未改动', detail)
            self.assertEqual(path.read_bytes(), damaged)
        path.write_bytes(intact)
        self.assertEqual(user_notices.claim_due_scheduled_work(chat)[0], 'reply_later_due')
