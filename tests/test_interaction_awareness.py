"""End-to-end tests for unified bidirectional interaction awareness (from the character's perspective)."""
import json
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, BrokenBarrierError, Condition, local
from types import SimpleNamespace
from unittest.mock import patch

from tests.chat_fixture import write_character
from veil import interaction
from veil.chat import processing
from veil.core.veil_agent import Budget, Chat, Store
from veil.interaction import (
    model_interaction_timeline,
    project_message_states,
    project_open_state,
    record_typing_cancelled,
    record_user_favorite_event,
    record_user_reaction,
    record_voice_state,
)
from veil.server.mobile_gateway import valid_message_action


def _make_chat(root, *, history_rounds=4, model_reply=None):
    cfg = write_character(
        root, name='Peter', persona='You are Peter.', output_tokens=200,
        character=f'id = "test"\nuser_name = "Lan"\nhistory_rounds = {history_rounds}',
        config='[tools]\nenabled = true\nmax_steps = 4',
    )
    store = Store(root / 'data')
    budget = Budget(store, 100.0, 100.0)
    calls = []

    def fake_model(messages, *, tools=None, **_kwargs):
        calls.append({'messages': messages, 'tools': tools})
        if callable(model_reply):
            return model_reply(len(calls), messages, tools)
        return SimpleNamespace(content='', tool_calls=[]), 10, 5, 0, 'stop'

    chat = Chat(cfg, store, budget, fake_model, output=lambda *_: None)
    return chat, calls


class InteractionAwarenessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_each_committed_interaction_drives_one_state_and_notification(self):
        chat, _ = _make_chat(self.root)
        seen = []
        chat.interaction_updated = seen.append
        stamp = datetime.now(timezone.utc).isoformat()
        chat.store.append(chat.path, {'role': 'user', 'message_id': 'u1', 'content': 'Fixture chat', 'time': stamp})
        original = (chat.store.root / chat.path).read_bytes()
        def nudge(action, **args):
            return interaction.execute_message_interact(chat, json.dumps({'action': action, 'message_id': 'u1', **args}))
        record_user_reaction(chat, 'u1', '❤️')
        nudge('react', emoji='😭')
        nudge('react', emoji='😭')  # no new event on no-op
        interaction.record_user_favorite_event(chat, 'u1', True)
        interaction.record_user_favorite_event(chat, 'u1', True)
        nudge('favorite', favorite=True, note='first')
        nudge('favorite', favorite=True, note='new')  # state change, not a second favorite notice
        self.assertEqual(len(interaction.read_interactions(chat)), 5)
        self.assertEqual(len(seen), 5)
        self.assertEqual(seen[1]['reactions'], {'user': '❤️', 'character': '😭'})
        self.assertTrue(seen[2]['favorite'])
        self.assertIsNone(seen[-1]['activity'])
        state = project_message_states(chat)['u1']
        self.assertTrue(state['favorite'])
        self.assertEqual(state['character_favorite_note'], 'new')
        self.assertEqual(state['character_favorite_at'], seen[3]['activity']['time'])
        self.assertEqual((chat.store.root / chat.path).read_bytes(), original)
        self.assertEqual(len(interaction.recent_interaction_activity(chat)), 4)
        visible = interaction.recent_interaction_activity(chat)
        model = model_interaction_timeline(chat)
        self.assertEqual([row['time'] for row in visible], [row['time'] for row in model])

    def test_concurrent_message_interactions_commit_each_behavior_once(self):
        chat, _ = _make_chat(self.root)
        stamp = datetime.now(timezone.utc).isoformat()
        for mid, role in (('reaction', 'assistant'), ('voice', 'assistant'), ('heard', 'user')):
            chat.store.append(chat.path, {'role': role, 'message_id': mid, 'content': 'fixture',
                                          'media': {'kind': 'voice', 'id': mid}, 'time': stamp})
        updates = []
        chat.interaction_updated = updates.append
        original_read = interaction.read_interactions

        def together(left, right):
            start, snapshots = Barrier(2), Barrier(2)
            thread = local()

            def overlapping_read(*args, **kwargs):
                rows = original_read(*args, **kwargs)
                if not getattr(thread, 'initial_read', False):
                    thread.initial_read = True
                    try:
                        # The old read/decide/write path lets both workers see the same stale state.
                        snapshots.wait(timeout=0.5)
                    except BrokenBarrierError:
                        pass  # A serialized transaction must finish before the next initial read.
                return rows

            def run(action):
                start.wait(timeout=5)
                return action()

            with patch.object(interaction, 'read_interactions', side_effect=overlapping_read), ThreadPoolExecutor(2) as workers:
                a, b = workers.submit(run, left), workers.submit(run, right)
                return a.result(timeout=5), b.result(timeout=5)

        def events(mid):
            return interaction.read_interactions(chat, message_id=mid)

        def nudge(action, **kwargs):
            return interaction.execute_message_interact(chat, json.dumps({'action': action, 'message_id': 'reaction', **kwargs}))

        # Desktop and phone can both tap the same emoji. Two toggles cancel; only the first can offer a reply.
        toggle = lambda: interaction.record_user_reaction(chat, 'reaction', '❤️')
        together(toggle, toggle)
        self.assertEqual([row['kind'] for row in events('reaction')], ['react', 'unreact'])
        self.assertEqual(project_message_states(chat)['reaction'].get('reactions', {}), {})
        self.assertEqual(sum(bool(item.get('offer_reply')) for item in updates), 1)

        # The user and character can react to the same original at the same time.
        results = together(toggle, lambda: nudge('react', emoji='🐸'))
        self.assertEqual(results[1][1], '成功')
        self.assertEqual(project_message_states(chat)['reaction']['reactions'], {'user': '❤️', 'character': '🐸'})

        # Retrying a model action is a no-op, including the bookmark announcement.
        react = lambda: nudge('react', emoji='✨')
        together(react, react)
        bookmark = lambda: nudge('favorite', favorite=True, note='same note')
        self.assertEqual([r[1] for r in together(bookmark, bookmark)], ['成功', '成功'])
        self.assertEqual(sum(row['emoji'] == '✨' for row in events('reaction') if row['kind'] == 'react'), 1)
        self.assertEqual(sum(row['kind'] == 'favorite' for row in events('reaction')), 1)
        self.assertEqual(sum(row['kind'] == 'favorite' and bool(row.get('activity')) for row in updates), 1)

        # Opening a transcript twice records one observation; two completed plays are two real listens.
        transcript = lambda: interaction.record_voice_state(chat, 'voice', 'transcript_viewed')
        together(transcript, transcript)
        partial = lambda: interaction.record_voice_state(chat, 'voice', 'played_partial')
        together(partial, partial)
        complete = lambda: interaction.record_voice_state(chat, 'voice', 'played_complete')
        plays = together(complete, complete)
        self.assertEqual(sorted(r['play_count'] for r in plays), [1, 2])
        self.assertEqual([row['kind'] for row in events('voice')], ['voice_transcript', 'voice_played', 'voice_played', 'voice_replayed'])
        self.assertEqual(project_message_states(chat)['voice']['voice'],
                         {'transcript_viewed': True, 'play_state': 'complete', 'play_count': 2})

        # Repeated model delivery of the same request/call receipt is deduplicated; distinct receipts increment.
        receipt = lambda: interaction.record_character_voice_listen(chat, 'heard', 'heard', 'req', 'call')
        self.assertEqual(sorted(together(receipt, receipt)), [False, 1])
        results = together(lambda: interaction.record_character_voice_listen(chat, 'heard', 'heard', 'req2', 'call'),
                           lambda: interaction.record_character_voice_listen(chat, 'heard', 'heard', 'req3', 'call'))
        self.assertEqual(sorted(results), [2, 3])
        self.assertEqual([row['listen_count'] for row in events('heard')], [1, 2, 3])
        self.assertEqual(len(updates), len(interaction.read_interactions(chat)))

    def test_failed_interaction_write_does_not_publish_or_claim_success(self):
        chat, _ = _make_chat(self.root)
        stamp = datetime.now(timezone.utc).isoformat()
        for mid, role in (('voice', 'assistant'), ('heard', 'user')):
            chat.store.append(chat.path, {'role': role, 'message_id': mid, 'content': 'fixture',
                                          'media': {'kind': 'voice', 'id': mid}, 'time': stamp})
        observed = []
        chat.interaction_updated = observed.append
        with patch.object(chat.store, 'append', side_effect=OSError('fictional disk failure')):
            with self.assertRaises(OSError):
                interaction.record_user_reaction(chat, 'voice', '❤️')
            with self.assertRaises(OSError):
                interaction.record_voice_state(chat, 'voice', 'played_complete')
            with self.assertRaises(OSError):
                interaction.execute_message_interact(chat, '{"action":"react","message_id":"voice","emoji":"❤️"}')
            self.assertFalse(interaction.record_character_voice_listen(chat, 'heard', 'heard', 'req', 'call'))
        self.assertEqual(interaction.read_interactions(chat), [])
        self.assertEqual(observed, [])
        self.assertEqual(chat.turn.interaction_reply_ids, set())

    def test_current_timeline_has_no_interaction_count_cutoff(self):
        chat, _ = _make_chat(self.root)
        base = datetime.now(timezone.utc)
        for i in range(81):
            interaction._append_event(chat, {'kind': 'relationship', 'actor': 'user',
                                              'action': 'pat', 'value': str(i),
                                              'at': (base + timedelta(seconds=i)).isoformat()})
        visible = interaction.recent_interaction_activity(chat)
        model = model_interaction_timeline(chat)
        self.assertEqual(len(visible), 81)
        self.assertEqual([row['time'] for row in visible], [row['time'] for row in model])
        self.assertEqual(len(model_interaction_timeline(chat, after=base.isoformat())), 80)

    def test_wallet_wake_and_retry_do_not_duplicate_timeline_notice(self):
        from veil.life.wallet import update
        from veil.tools.user_notices import deliver
        chat, calls = _make_chat(self.root, model_reply=lambda *_: (SimpleNamespace(content='Okay.', tool_calls=[]), 10, 5, 0, 'stop'))
        update(chat, {'action': 'reward', 'amount_cents': 173, 'reason': 'UniqueRewardWake'}, actor='user', record_id='r1')
        chat.history, chat.rounds = chat.recent()
        deliver(chat, chat.user_notices.claim_wake(), lambda *_: None)
        self.assertEqual(str(calls[0]['messages']).count('UniqueRewardWake'), 1)
        update(chat, {'action': 'reward', 'amount_cents': 175, 'reason': 'UniqueRewardRetry'}, actor='user', record_id='r2')
        _, ids = chat.user_notices.claim_wake()
        chat.user_notices.start_reward_wake(ids)
        chat.user_notices.finish_wake(ids, delivered=False)
        chat.history, chat.rounds = chat.recent()
        chat.send('hello')
        self.assertEqual(str(calls[-1]['messages']).count('UniqueRewardRetry'), 1)

    def test_replaced_reply_cannot_receive_interactions_from_either_side(self):
        chat, _ = _make_chat(self.root)
        row = {'role': 'assistant', 'message_id': 'old', 'content': 'old reply', 'time': datetime.now(timezone.utc).isoformat()}
        chat.store.append(chat.path, row)
        chat.turn.regeneration_parent_message_id = 'parent'
        chat.turn.regeneration_replaced_ids = {'old'}
        result = interaction.execute_message_interact(chat, '{"action":"favorite","message_id":"old","favorite":true}')
        self.assertIn('cannot be interacted with', result[0])

        from veil.server.chat_timeline import post_message_action
        hub = SimpleNamespace(chat=chat, cond=Condition())
        status, response = post_message_action(hub, {'action': 'react', 'message_id': 'old', 'emoji': '❤️'})
        self.assertEqual(status, 400)
        self.assertFalse(response['ok'])
        self.assertEqual(interaction.read_interactions(chat), [])

    def test_voice_source_state_preserves_both_listen_and_transcript(self):
        from veil.server.chat_timeline import (
            _message_fields,
            publish_interaction_update,
        )
        chat, _ = _make_chat(self.root)
        row = {'role': 'assistant', 'message_id': 'voice', 'content': 'hello',
               'time': datetime.now(timezone.utc).isoformat(), 'media': {'kind': 'voice', 'id': 'v1'}}
        chat.store.append(chat.path, row)
        published = []
        hub = SimpleNamespace(cond=Condition(), push=lambda kind, *args, **kwargs: published.append((kind, kwargs)))
        chat.interaction_updated = lambda payload: publish_interaction_update(hub, chat, payload)
        for action in ('played_partial', 'played_partial', 'played_complete', 'transcript_viewed', 'transcript_viewed', 'played_complete'):
            record_voice_state(chat, 'voice', action)
        state = project_message_states(chat)['voice']
        self.assertEqual(len(interaction.read_interactions(chat)), 4)
        self.assertEqual([kind for kind, _ in published].count('interaction_activity'), 3)
        self.assertEqual([kind for kind, _ in published].count('message_updated'), 4)
        self.assertEqual(_message_fields(row, state, ())['voice_state'],
                         {'play_state': 'complete', 'play_count': 2, 'transcript_viewed': True})
        history = [{'role': 'assistant', 'content': 'hello'}]
        project_open_state(chat, history, [row])
        self.assertIn('Voice listened to 2 times', history[0]['content'])
        self.assertIn('transcript viewed by Lan', history[0]['content'])

    def test_late_reaction_publication_cannot_overwrite_other_side(self):
        from veil.server.chat_timeline import publish_interaction_update
        from veil.server.web_agent import Hub
        chat, _ = _make_chat(self.root)
        stamp = datetime.now(timezone.utc).isoformat()
        chat.store.append(chat.path, {'role': 'user', 'message_id': 'shared', 'content': 'fixture', 'time': stamp})
        hub = Hub('Test', None)
        pending = []
        chat.interaction_updated = pending.append
        interaction.execute_message_interact(chat, '{"action":"react","message_id":"shared","emoji":"x"}')
        record_user_reaction(chat, 'shared', 'y')
        # The newer publication wins the condition lock before the earlier callback.
        publish_interaction_update(hub, chat, pending[1])
        publish_interaction_update(hub, chat, pending[0])
        updates = [e for e in hub.events if e['kind'] == 'message_updated']
        self.assertEqual(updates[-1]['reactions'], {'character': 'x', 'user': 'y'})
        chat.store.append(chat.path, {'role': 'assistant', 'message_id': 'voice', 'content': 'fixture',
                                      'time': stamp, 'media': {'kind': 'voice', 'id': 'v1'}})
        pending.clear()
        record_voice_state(chat, 'voice', 'played_complete')
        record_voice_state(chat, 'voice', 'played_complete')
        record_user_favorite_event(chat, 'voice', True)
        record_user_favorite_event(chat, 'voice', False)
        for payload in reversed(pending):
            publish_interaction_update(hub, chat, payload)
        states = [e for e in hub.events if e['kind'] == 'message_updated' and e.get('message_id') == 'voice']
        self.assertEqual([e['voice_state']['play_count'] for e in states if 'voice_state' in e], [2, 2])
        self.assertEqual([e['favorite'] for e in states if 'favorite' in e], [False, False])

    def test_incomplete_old_ledger_receipts_do_not_break_timeline(self):
        chat, _ = _make_chat(self.root)
        stamp = datetime.now(timezone.utc).isoformat()
        for payload in (
            {'kind': 'bookkeeping', 'action': 'obsolete', 'amount_cents': 100},
            {'kind': 'bookkeeping', 'action': 'add_transaction', 'amount_cents': 100},
            {'kind': 'wallet', 'action': 'obsolete', 'amount_cents': 100},
            {'kind': 'wallet_transfer_failed', 'amount_cents': 100},
            {'kind': 'wallet', 'action': 'expense', 'amount_cents': 100},
        ):
            chat.store.append(f'{chat.cfg.id}/{processing.PROCESSING_LOG}', {'interaction': {
                **payload, 'actor': 'user', 'at': stamp}})
        activities = interaction.recent_interaction_activity(chat)
        self.assertEqual(len(activities), 1)
        self.assertIn('1.00', activities[0]['text'])
        self.assertNotIn('None', activities[0]['text'])
        self.assertEqual(len(model_interaction_timeline(chat)), 1)

    def test_rejected_interaction_cannot_become_visible_after_source_removed(self):
        from veil.core.agent_types import UserError
        chat, _ = _make_chat(self.root)
        stamp = datetime.now(timezone.utc).isoformat()
        row = {'role': 'user', 'message_id': 'rejected', 'content': 'PRIVATE',
               'time': stamp, 'delivery_rejected': 'blocked'}
        chat.store.append(chat.path, row)
        for action in (lambda: record_user_reaction(chat, 'rejected', 'x'),
                       lambda: record_user_favorite_event(chat, 'rejected', True)):
            with self.assertRaises(UserError):
                action()
        chat.store.append(f'{chat.cfg.id}/{processing.PROCESSING_LOG}', {'interaction': {
            'actor': 'character', 'kind': 'react', 'message_id': 'rejected', 'emoji': 'x', 'at': stamp}})
        self.assertEqual(model_interaction_timeline(chat), [])
        self.assertEqual(model_interaction_timeline(chat, chat_events=[]), [])
        self.assertEqual(len(interaction.recent_interaction_activity(chat, chat_events=[])), 1)

    def test_unreadable_source_and_trimmed_message_do_not_surface_state(self):
        chat, _ = _make_chat(self.root)
        stamp = datetime.now(timezone.utc).isoformat()
        hidden = {'role': 'user', 'message_id': 'blocked', 'content': 'PRIVATE MARKER', 'time': stamp, 'delivery_rejected': True}
        visible = {'role': 'user', 'message_id': 'plain', 'content': 'Visible text', 'time': stamp}
        for row in (hidden, visible):
            chat.store.append(chat.path, row)
            chat.store.append(f'{chat.cfg.id}/{processing.PROCESSING_LOG}', {'interaction': {
                'actor': 'character', 'kind': 'react', 'message_id': row['message_id'], 'emoji': '😭', 'at': stamp}})
        model = model_interaction_timeline(chat)
        self.assertNotIn('PRIVATE MARKER', str(model))
        history = [{'role': 'user', 'content': 'Visible text'}]
        project_open_state(chat, history, [visible])
        self.assertIn('Reaction by Peter at ', history[0]['content'])
        from veil.chat.request_context import fit_messages
        fit_messages(history, 0, len(history), lambda: False, cfg=lambda _: False, ratio=1,
                     image_tokens=1024, history_allowance=0, auxiliary=[])
        self.assertEqual(history, [])
        self.assertEqual(model_interaction_timeline(chat, after=stamp), [])

    def test_wallet_owner_can_edit_or_delete_and_debt_counts_toward_goal(self):
        from veil.core.agent_types import UserError
        from veil.life.wallet import snapshot, update
        chat, _ = _make_chat(self.root)
        notices = []
        chat.interaction_updated = notices.append
        update(chat, {'action':'expense','amount_cents':100,'reason':'mistyped'}, actor='user', record_id='wrong')
        update(chat, {'action':'goal','amount_cents':279,'reason':'later goal'}, actor='character', record_id='goal')
        state = update(chat, {'action':'owe','amount_cents':29,'reason':'remaining debt'}, actor='character', record_id='debt')
        self.assertEqual((state['pocket_cents'], state['goal_remaining_cents']), (-129, 408))
        edit = {'action':'edit','target_id':'wrong','target_revision':'wrong','amount_cents':50,'reason':'correct amount'}
        with self.assertRaises(UserError):
            update(chat, edit, actor='character')
        state = update(chat, edit, actor='user', record_id='correction')
        self.assertEqual((state['pocket_cents'], state['goal_remaining_cents']), (-79, 358))
        self.assertEqual(state['transactions'][0]['reason'], 'correct amount')
        self.assertEqual(state, snapshot(chat))
        self.assertEqual(update(chat, edit, actor='user', record_id='correction'), state)
        with self.assertRaises(UserError):
            update(chat, edit, actor='user', record_id='stale')
        self.assertIn('修改', notices[-1]['activity']['text'])
        state = update(chat, {'action':'delete','target_id':'wrong','target_revision':'correction'}, actor='user', record_id='removed')
        self.assertEqual((state['pocket_cents'],state['goal_remaining_cents']), (-29,308))
        self.assertNotIn('wrong', [row['id'] for row in state['transactions']])
        self.assertEqual(state['revision'], 5)
        self.assertIn('删除', notices[-1]['activity']['text'])
        state = update(chat, {'action':'owed','amount_cents':29}, actor='character')
        self.assertEqual((state['pocket_cents'],state['goal_remaining_cents']), (0,279))
        self.assertEqual(state['goal']['amount_cents'],279)
        state = update(chat, {'action':'edit','target_id':'goal','target_revision':'goal','amount_cents':200,'reason':'smaller goal'}, actor='user', record_id='goal-edit')
        self.assertEqual((state['goal']['name'],state['goal_remaining_cents']), ('smaller goal',200))
        state = update(chat, {'action':'delete','target_id':'goal','target_revision':'goal-edit'}, actor='user')
        self.assertIsNone(state['goal'])
        self.assertIsNone(state['goal_remaining_cents'])

    def test_wallet_uses_one_journal_across_actor_operations_and_model_context(self):
        from veil.core.agent_types import UserError
        from veil.life.wallet import context_line, snapshot, update

        def response(index, messages, tools):
            if index > 1:
                return SimpleNamespace(content='All set.', tool_calls=[]), 20, 5, 0, 'stop'
            self.assertTrue(any(t['function']['name'] == 'pocket' for t in tools))
            call = SimpleNamespace(id='wallet-view', function=SimpleNamespace(name='pocket', arguments='{"action":"view"}'))
            message = SimpleNamespace(content='', tool_calls=[call], model_dump=lambda **_: {
                'role': 'assistant', 'content': '', 'tool_calls': [{'id': call.id, 'type': 'function',
                    'function': {'name': 'pocket', 'arguments': call.function.arguments}}]})
            return message, 20, 5, 0, 'tool_calls'
        chat, calls = _make_chat(self.root, model_reply=response)
        events = []
        chat.interaction_updated = events.append
        reward = {'action': 'reward', 'amount_cents': 101, 'reason': 'First allowance'}
        self.assertEqual(snapshot(chat)['transactions'], [])
        update(chat, reward, actor='user', record_id='reward-1')
        update(chat, reward, actor='user', record_id='reward-1')
        with self.assertRaises(UserError):
            update(chat, reward, actor='character')
        with self.assertRaises(UserError):
            update(chat, {**reward, 'amount_cents': 102}, actor='user', record_id='reward-1')
        with self.assertRaises(UserError):
            update(chat, {'action': 'save', 'amount_cents': 102, 'reason': 'Too much'}, actor='character')
        update(chat, {'action': 'goal', 'amount_cents': 100, 'reason': 'Books'}, actor='character')
        update(chat, {'action': 'save', 'amount_cents': 51, 'reason': 'For books'}, actor='character')
        update(chat, {'action': 'withdraw', 'amount_cents': 1, 'reason': 'Change'}, actor='character')
        update(chat, {'action': 'fine', 'amount_cents': 1, 'reason': 'Oops'}, actor='user')
        update(chat, {'action': 'gift', 'amount_cents': 10, 'reason': 'Treat'}, actor='character')
        update(chat, {'action': 'owe', 'amount_cents': 12, 'reason': 'Virtual debt'}, actor='character')
        state = snapshot(chat)
        self.assertEqual((state['pocket_cents'], state['savings_cents']), (28, 50))
        self.assertEqual(len(state['transactions']), 7)
        self.assertEqual(len(events), 7)
        self.assertIn('First allowance', events[0]['activity']['text'])
        self.assertTrue(all(event['kind'] == 'wallet' for event in events))
        self.assertEqual(len(interaction.recent_interaction_activity(chat)), 7)
        self.assertIn('First allowance', str(model_interaction_timeline(chat)))
        self.assertIn('pocket ¥0.28', context_line(chat))
        self.assertIn('use pocket to see history', context_line(chat))
        self.assertNotIn('use wallet to see history', context_line(chat))
        chat.history, chat.rounds = chat.recent()
        chat.send('What is in your wallet?')
        self.assertIn('pocket ¥0.28', str(calls[0]['messages']))
        self.assertEqual(snapshot(chat), state)
        receipt = next(m['content'] for m in calls[1]['messages'] if m['role'] == 'tool')
        self.assertIn('pocket_cents', receipt)
        self.assertIn('First allowance', receipt)
        update(chat, {'action': 'expense', 'amount_cents': 210, 'reason': 'Virtual purchase'}, actor='character')
        self.assertEqual(snapshot(chat)['pocket_cents'], -182)
        self.assertIn('pocket -¥1.82', context_line(chat))
        with self.assertRaises(UserError):
            update(chat, {'action': 'save', 'amount_cents': 1, 'reason': 'No money to save'}, actor='character')

    def test_old_voice_playback_produces_private_notice_without_consuming_rounds_and_rolls_off(self):
        def response(call_index, messages, tools):
            if call_index > 1:
                return SimpleNamespace(content='Okay.', tool_calls=[]), 20, 5, 0, 'stop'
            search = next(t['function'] for t in tools if t['function']['name'] == 'dig_back')
            self.assertIn('message_id', search['parameters']['properties'])
            request = '\n'.join(str(m['content']) for m in messages)
            ref = re.search(r'完整听了[^\n]+\[(chat:[^\]]+)\]', request).group(1)
            call = SimpleNamespace(id='look_up_voice', function=SimpleNamespace(
                name=search['name'], arguments=json.dumps({'message_id': ref})))
            msg = SimpleNamespace(content='', tool_calls=[call], model_dump=lambda **_: {
                'role': 'assistant', 'content': '', 'tool_calls': [
                    {'id': call.id, 'type': 'function',
                     'function': {'name': search['name'], 'arguments': call.function.arguments}}],
            })
            return msg, 20, 10, 0, 'tool_calls'
        chat, calls = _make_chat(self.root, history_rounds=2, model_reply=response)
        base = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
        # Round 1 (old voice message that will scroll out of the 2-round window)
        chat.store.append(chat.path, {
            'role': 'user', 'content': 'Send me a goodnight voice', 'message_id': 'u1',
            'time': base.isoformat(),
        })
        chat.store.append(chat.path, {
            'role': 'assistant', 'content': 'Goodnight, sleep well.', 'message_id': 'a_voice',
            'origin': 'reply', 'media': {'kind': 'voice', 'mime': 'audio/mpeg', 'id': 'v1'},
            'time': (base + timedelta(minutes=1)).isoformat(),
        })
        # Rounds 2 and 3 push Round 1 out of the 2-round window.
        for i in (2, 3):
            t = base + timedelta(hours=i)
            chat.store.append(chat.path, {
                'role': 'user', 'content': f'later topic {i}', 'message_id': f'u{i}', 'time': t.isoformat(),
            })
            chat.store.append(chat.path, {
                'role': 'assistant', 'content': f'later reply {i}', 'message_id': f'a{i}',
                'origin': 'reply', 'time': (t + timedelta(minutes=1)).isoformat(),
            })

        chat.history, chat.rounds = chat.recent()
        activity = []
        chat.interaction_updated = activity.append
        record_voice_state(chat, 'a_voice', 'played_partial')
        self.assertEqual([x['activity'] for x in activity], [None])
        activity.clear()
        record_voice_state(chat, 'a_voice', 'played_complete')
        record_voice_state(chat, 'a_voice', 'transcript_viewed')
        record_voice_state(chat, 'a_voice', 'played_complete')
        self.assertEqual([x['kind'] for x in activity], ['voice_played', 'voice_transcript', 'voice_replayed'])
        self.assertTrue(all(x['activity']['time'] for x in activity))
        chat.send('wake', autonomy=True, persist_user=False)
        request = '\n'.join(str(m['content']) for m in calls[0]['messages'])
        self.assertIn('完整听了 Peter 的语音 [chat:a_voice]', request)
        self.assertIn('又听了一遍 Peter 的语音 [chat:a_voice]', request)
        self.assertNotIn('Goodnight, sleep well.', request)
        self.assertNotIn('开始听', request)
        tool_result = next(m['content'] for m in calls[1]['messages'] if m['role'] == 'tool')
        self.assertIn('[chat:a_voice] Goodnight, sleep well.', tool_result)
        self.assertIn('Voice listened to 2 times by Lan', tool_result)
        self.assertIn('transcript viewed by Lan', tool_result)
        self.assertIn('查看了', request)
        self.assertNotIn('without playing audio', request)

        states = project_message_states(chat)
        self.assertTrue(states['a_voice']['voice']['transcript_viewed'])
        self.assertEqual(states['a_voice']['voice']['play_state'], 'complete')
        self.assertEqual(states['a_voice']['voice']['play_count'], 2)

        chat.history, chat.rounds = chat.recent()
        # Private notices must never appear in user-visible history_events.
        self.assertFalse(any(row.get('origin') == 'interaction_activity' for row in chat.history_events))
        # The old voice stays available via chat:id; the notice does not duplicate it.
        private_rows = [row for row in chat.model_history_events if row.get('origin') == 'interaction_activity']
        self.assertEqual(len(private_rows), 4)  # Three user voice actions and the visible character chat review.
        visible = interaction.recent_interaction_activity(chat, after=chat.history_window['cutoff'])
        self.assertEqual([row['time'] for row in private_rows], [row['time'] for row in visible])
        self.assertIn('又听了一遍 Peter 的语音', '\n'.join(row['content'] for row in private_rows))
        self.assertNotIn('Goodnight, sleep well.', '\n'.join(row['content'] for row in private_rows))
        self.assertIn('[chat:a_voice]', '\n'.join(row['content'] for row in private_rows))
        # Does not consume the 2-round chat window.
        self.assertEqual(chat.history_window['kept_rounds'], 2)

        # Future chats beyond the notice timestamp push the private notice out naturally.
        future = datetime.now(timezone.utc) + timedelta(hours=2)
        for j in (4, 5):
            t = future + timedelta(minutes=j * 10)
            chat.store.append(chat.path, {
                'role': 'user', 'content': f'new chat {j}', 'message_id': f'u{j}', 'time': t.isoformat(),
            })
            chat.store.append(chat.path, {
                'role': 'assistant', 'content': f'new reply {j}', 'message_id': f'a{j}',
                'origin': 'reply', 'time': (t + timedelta(minutes=1)).isoformat(),
            })
        chat.history, chat.rounds = chat.recent()
        self.assertEqual([row for row in chat.model_history_events if row.get('origin') == 'interaction_activity'], [])
        # Raw state remains queryable.
        self.assertEqual(project_message_states(chat)['a_voice']['voice']['play_count'], 2)

    def test_character_can_reopen_a_bookmark_outside_recent_chat(self):
        original = 'The umbrella is teal.\nMeet by the clock.'
        bookmarked = []
        queried = []

        def fake_turn(index, messages, tools):
            available = {t['function']['name']: t['function'] for t in (tools or ())}
            if index == 1:
                prompt = '\n'.join(str(m['content']) for m in messages)
                ref = re.search(r'Current user message IDs in order[^\n]+?(chat:[\w-]+)', prompt).group(1)
                bookmarked.append(ref)
                name, args = 'nudge', {'action': 'favorite', 'message_id': ref, 'favorite': True, 'note': 'lantern'}
            elif index == 5:
                self.assertNotIn(original, [m.get('content') for m in messages])
                name = 'dig_back'
                self.assertIn('favorites_only', available[name]['parameters']['properties'])
                args = {'favorites_only': True, 'keywords': ['lantern']}
            elif index in (6, 7):
                name = 'dig_back'
                result = [m['content'] for m in messages if m['role'] == 'tool'][-1]
                queried.append(result)
                self.assertIn('[Your bookmark note] lantern', result)
                if index == 6:
                    self.assertIn('The umbrella is teal. Meet by the clock.', result)
                    self.assertNotIn('Lan saved this decoy', result)
                    ref = re.search(r'\[(chat:[\w-]+)\]', result).group(1)
                    args = {'message_id': ref}
                else:
                    self.assertIn(original, result)
                    self.assertIn('Favorited by Peter at', result)
                    args = {'favorites_only': True, 'keywords': ['decoy']}
            else:
                if index == 8:
                    result = [m['content'] for m in messages if m['role'] == 'tool'][-1]
                    self.assertIn('No messages you bookmarked match.', result)
                return SimpleNamespace(content='Okay.', tool_calls=[]), 20, 5, 0, 'stop'
            self.assertIn(name, available)
            function = dict(name=name, arguments=json.dumps(args))
            tc = SimpleNamespace(id=f'bookmark_{index}', function=SimpleNamespace(**function))
            msg = SimpleNamespace(content='', tool_calls=[tc], model_dump=lambda **_: {
                'role': 'assistant', 'content': '',
                'tool_calls': [{'id': tc.id, 'type': 'function', 'function': function}],
            })
            return msg, 20, 10, 0, 'tool_calls'

        chat, calls = _make_chat(self.root, history_rounds=1, model_reply=fake_turn)
        for mid, body in (('umbrella', original), ('owner-only', 'Lan saved this decoy')):
            row = {'role': 'user', 'content': body, 'message_id': mid, 'time': datetime.now(timezone.utc).isoformat()}
            chat.store.append(chat.path, row)
            chat.send(body, message_id=mid, user_events=[{**row, 'persisted': True}])
        interaction.record_user_favorite_event(chat, 'owner-only', True)
        chat.send('Here is a new topic', message_id='later')
        chat.send('What did you bookmark before?', message_id='reopen')

        self.assertEqual(len(calls), 8)
        self.assertEqual(bookmarked, ['chat:umbrella'])
        self.assertIn('[chat:umbrella]', queried[0])
        self.assertNotIn('[chat:owner-only]', queried[0])

    def test_character_end_to_end_react_without_text_favorite_and_chat_review(self):
        events_seen, targeted = [], []

        def fake_turn(call_index, messages, tools):
            if call_index in (1, 3):
                tool_names = {t['function']['name'] for t in (tools or [])}
                self.assertIn('nudge', tool_names)
                # Extract the user message ID from what the model actually sees.
                quote_block = next(
                    m['content'] for m in messages
                    if m['role'] == 'system' and isinstance(m.get('content'), str)
                    and 'Current user message IDs in order' in m['content']
                )
                targeted.append(quote_block.split('chat:')[1].split(',')[0].strip())
                mid = targeted[0]  # On the later turn, deliberately react to the old bubble.
                tc = SimpleNamespace(
                    id='call_react_1',
                    function=SimpleNamespace(
                        name='nudge',
                        arguments=json.dumps({'action': 'react', 'message_id': f'chat:{mid}', 'emoji': '❤️'}),
                    ),
                )
                msg = SimpleNamespace(
                    content='', tool_calls=[tc],
                    model_dump=lambda **_: {
                        'role': 'assistant', 'content': '',
                        'tool_calls': [{'id': tc.id, 'type': 'function',
                                        'function': {'name': tc.function.name, 'arguments': tc.function.arguments}}],
                    },
                )
                return msg, 20, 10, 0, 'tool_calls'
            # Second step: character chooses not to send any text after reacting.
            return SimpleNamespace(content='', tool_calls=[], model_dump=lambda **_: {'role': 'assistant', 'content': ''}), 25, 2, 0, 'stop'

        chat, calls = _make_chat(self.root, model_reply=fake_turn)
        chat.cfg.models.save({"builtin_overrides": {"fake": {"max_input_tokens": 12000}}})
        chat.interaction_updated = events_seen.append
        # Send one user message (persisted in chat log); character reacts with ❤️ and sends no text.
        chat.store.append(chat.path, {
            'role': 'user', 'content': 'Look at this sunset photo!', 'message_id': 'u_photo',
            'time': datetime.now(timezone.utc).isoformat(),
        })
        reply = chat.send('Look at this sunset photo!', message_id='u_photo', user_events=[{
            'role': 'user', 'content': 'Look at this sunset photo!', 'message_id': 'u_photo', 'persisted': True,
        }])
        self.assertEqual(reply, '')
        receipt = chat.store.read('test/message-processing.jsonl')[-1]
        self.assertEqual((receipt['state'], receipt['read_message_id']), ('replied', 'u_photo'))
        self.assertEqual(len(calls), 2)
        states = project_message_states(chat)
        self.assertEqual(states['u_photo']['reactions'], {'character': '❤️'})
        self.assertTrue(any(e['kind'] == 'react' and e['emoji'] == '❤️' for e in events_seen))

        chat.store.append(chat.path, {
            'role': 'user', 'content': 'A new question', 'message_id': 'u_new',
            'time': datetime.now(timezone.utc).isoformat(),
        })
        chat.send('A new question', message_id='u_new', user_events=[{
            'role': 'user', 'content': 'A new question', 'message_id': 'u_new', 'persisted': True,
        }])
        receipt = [row for row in chat.store.read('test/message-processing.jsonl') if row.get('state')][-1]
        self.assertEqual(receipt['state'], 'silent')
        self.assertNotIn('read_message_id', receipt)

        # Favorites update the badge and announce only a new favorite in the chat UI.
        from veil.interaction import (
            execute_message_interact,
            record_character_chat_review,
        )
        res_fav, state_fav, _ = execute_message_interact(
            chat, json.dumps({'action': 'favorite', 'message_id': 'chat:u_photo', 'favorite': True}))
        self.assertEqual(state_fav, '成功')
        self.assertIn('Favorited', res_fav)
        self.assertTrue(events_seen[-1]['soft_notice'])

        res_unfav, state_unfav, _ = execute_message_interact(
            chat, json.dumps({'action': 'favorite', 'message_id': 'chat:u_photo', 'favorite': False}))
        self.assertEqual(state_unfav, '成功')
        self.assertIn('Removed', res_unfav)
        self.assertFalse(events_seen[-1]['soft_notice'])

        # Active old chat review triggers soft notice once within cooldown, never lock-screen push.
        events_seen.clear()
        record_character_chat_review(chat, since='2026-12-01', until='2026-12-08')
        record_character_chat_review(chat, since='2026-12-01', until='2026-12-08')
        self.assertEqual(len(events_seen), 1)
        self.assertEqual(events_seen[0]['kind'], 'chat_review')
        self.assertTrue(events_seen[0]['activity']['optional_interaction'])
        self.assertFalse(events_seen[0].get('soft_notice'))

        # Assistant old messages also expose [chat:<id>] in search_chat_history and respect user_name.
        from veil.chat.chat_search import search_chat
        rows = [
            {'role': 'user', 'content': 'remember coffee', 'message_id': 'u_old', 'time': '2026-12-01T09:00:00+00:00'},
            {'role': 'assistant', 'content': 'iced latte forever', 'message_id': 'a_old', 'time': '2026-12-01T09:01:00+00:00'},
        ]
        found_text, found_ok = search_chat(rows, ['latte'], reader='Alice')
        self.assertTrue(found_ok)
        self.assertIn('[chat:a_old]', found_text)
        self.assertIn('Alice:', found_text)

    def test_legacy_assistant_id_from_keyword_search_opens_the_same_message(self):
        from veil.chat.chat_search import query_chat_history

        chat, _ = _make_chat(self.root)
        chat.cfg.tools['max_result_bytes'] = 12000
        chat.store.append(chat.path, {'role': 'assistant', 'id': 'retired-id',
                                     'time': '2026-12-10T09:00:00+00:00',
                                     'content': 'A fictional green piano.' + '中文' * 1800})
        def wrap(_kind, _label, text):
            return text

        result, _ = query_chat_history(chat, {'keywords': ['piano']}, wrap)
        ref = re.search(r'\[(chat:[^\]]+)\]', result).group(1)
        result, _ = query_chat_history(chat, {'message_id': ref}, wrap)
        self.assertIn(f'[{ref}] A fictional green piano.', result)
        self.assertTrue(result.endswith('中文' * 1800))

    def test_recent_reuses_chat_rows_for_interaction_notice(self):
        chat, _ = _make_chat(self.root)
        stamp = datetime.now(timezone.utc).isoformat()
        chat.store.append(chat.path, {'role': 'user', 'content': 'Snapshot target', 'message_id': 'snapshot', 'time': stamp})
        chat.store.append(f'{chat.cfg.id}/message-processing.jsonl', {
            'interaction': {'kind': 'favorite', 'actor': 'user', 'message_id': 'snapshot', 'at': stamp},
        })
        read = chat.store.incremental_state
        chat_reads = 0

        def counted_read(path):
            nonlocal chat_reads
            if path == chat.path:
                chat_reads += 1
            return read(path)

        chat.store.incremental_state = counted_read
        chat.recent()
        self.assertEqual(chat_reads, 1)
        self.assertTrue(any(r.get('origin') == 'interaction_activity' for r in chat.model_history_events))

    def test_voice_history_search_uses_persisted_transcript_and_marks_explicit_replay(self):
        from veil.chat.chat_search import ChatHistoryResult, query_chat_history

        chat, _ = _make_chat(self.root)
        chat.store.append(chat.path, {
            'role': 'user', 'content': '[voice message]', 'message_id': 'voice-send-media-1',
            'time': '2026-12-23T09:00:00+00:00', 'media': {'id': 'media-1', 'kind': 'voice', 'mime': 'audio/wav'},
        })
        chat.voice_info = lambda media_id: {'transcript': 'we went to the little bakery'}
        wrap = lambda _kind, _label, value: value

        searched, _ = query_chat_history(chat, {'keywords': ['bakery']}, wrap)
        self.assertIn('little bakery', searched)
        replay, _ = query_chat_history(chat, {'message_id': 'chat:voice-send-media-1'}, wrap, tool_call_id='tool-7')
        self.assertIsInstance(replay, ChatHistoryResult)
        self.assertIn('little bakery', replay)
        self.assertEqual(replay.voice_replay['id'], 'media-1')
        self.assertEqual(replay.voice_replay['tool_call_id'], 'tool-7')
        chat.store.append(chat.path, {'role': 'user', 'content': None, 'message_id': 'bad-voice',
                          'media': {'id': 'bad', 'kind': 'voice', 'mime': 'audio/wav'}})
        chat.voice_info = lambda media_id: {'transcript': 'bakery ' * 500}
        chat.cfg.tools['max_result_bytes'] = 256
        self.assertIn('bakery', query_chat_history(chat, {'keywords': ['bakery']}, wrap)[0])
        clipped, _ = query_chat_history(chat, {'message_id': 'chat:voice-send-media-1'}, wrap, tool_call_id='tool-8')
        self.assertLessEqual(len(clipped.encode('utf-8')), 256)
        chat.voice_info = lambda media_id: {'transcript': 'we went to the little bakery'}


        updates = []
        chat.interaction_updated = updates.append
        self.assertEqual(interaction.record_character_voice_listen(
            chat, 'voice-send-media-1', 'media-1', 'request-1', 'tool-7', replay=True), 1)
        self.assertFalse(interaction.record_character_voice_listen(
            chat, 'voice-send-media-1', 'media-1', 'request-1', 'tool-7', replay=True))
        self.assertEqual(interaction.record_character_voice_listen(
            chat, 'voice-send-media-1', 'media-1', 'request-2', 'input', replay=False), 2)
        self.assertEqual(interaction.record_character_voice_listen(
            chat, 'voice-send-media-1', 'media-1', 'request-3', 'input', transcript=True), 1)
        events = interaction.read_interactions(chat)[-3:]
        self.assertEqual([e['kind'] for e in events], ['voice_replayed', 'voice_listened', 'voice_transcript_read'])
        self.assertEqual([events[0]['listen_count'], events[1]['listen_count'], events[2]['read_count']], [1, 2, 1])
        from veil.server.chat_timeline import publish_interaction_update
        published = []
        hub = SimpleNamespace(cond=Condition(), push=lambda kind, *args, **kwargs: published.append(kind))
        for update in updates:
            publish_interaction_update(hub, chat, update)
        self.assertEqual(published, ['message_updated', 'interaction_activity'] * 3)
        self.assertEqual(updates[-1]['voice_state'], {'transcript_viewed': True, 'play_state': 'complete', 'play_count': 2})
        self.assertEqual(len(updates), 3)
        self.assertIn('Peter 完整听了 Lan 的语音', updates[-2]['activity']['text'])
        self.assertIn('Peter 查看了 Lan 的语音转文字', updates[-1]['activity']['text'])
        self.assertIn('Peter 又听了一遍 Lan 的语音', updates[0]['activity']['text'])
        from dataclasses import replace
        chat.cfg = replace(chat.cfg, name='Ghost', user_name='Mira')
        self.assertIn('Ghost 又听了一遍 Mira 的语音',
                      interaction.recent_interaction_activity(chat)[-3]['text'])
        self.assertNotIn('[voice message]', updates[0]['activity']['text'])

    def test_temporary_css_is_scoped_and_only_a_real_user_clear_notifies(self):
        from veil.chat.chat_appearance import current, invoke

        chat, _ = _make_chat(self.root)
        css = """@media (max-width: 600px) {
            [data-message-id="a1"] .chat-bubble-content, .veil-typing-dots i:nth-child(2) {
              color: var(--veil-accent); text-shadow: 0 0 4px #ddd;
            }
        }"""
        self.assertEqual(invoke(chat, {'css': css, 'reset': False})[1], '成功')
        saved = current(chat)
        for bad in ('body, .veil-bubble-ai {display:none}', '.veil-bubble-ai { & + button {opacity:0} }',
                    '@import "theme.css";', '@media all { .veil-bubble-ai { background: url(image.png) } }',
                    r'.veil-bubble-user { background: \75rl("image.png") }',
                    '.veil-bubble-ai { background: image-set("image.png" 1x) }',
                    '@keyframes veil-stage-in { to {opacity:0} } .veil-typing { color:red }'):
            with self.subTest(css=bad):
                self.assertEqual(invoke(chat, {'css': bad})[1], '被拒绝')
                self.assertEqual(current(chat), saved)
        self.assertFalse(valid_message_action({'action': 'clear_chat_css', 'expires_at': True}))
        self.assertTrue(interaction.clear_chat_css(chat, saved['expires_at']))
        self.assertFalse(interaction.clear_chat_css(chat, saved['expires_at']))
        self.assertIsNone(current(chat))
        invoke(chat, {'css': css})
        self.assertEqual(invoke(chat, {'css': ''})[1], '成功')
        self.assertIsNone(current(chat))
        self.assertEqual(str(model_interaction_timeline(chat)).count('Lan 清空了 Peter 的临时 CSS'), 1)
        self.assertNotIn('text-shadow', str(interaction.read_interactions(chat)))

    def test_user_reaction_toggle_favorite_typing_cancel_and_mobile_gateway_validation(self):
        chat, _ = _make_chat(self.root)
        chat.store.append(chat.path, {
            'role': 'assistant', 'content': 'Hello there', 'message_id': 'a1', 'origin': 'reply',
            'time': datetime.now(timezone.utc).isoformat(),
        })
        # Add, switch, then toggle off reaction.
        self.assertEqual(record_user_reaction(chat, 'a1', '❤️'), {'user': '❤️'})
        self.assertEqual(record_user_reaction(chat, 'a1', '🫂'), {'user': '🫂'})
        self.assertEqual(record_user_reaction(chat, 'a1', '🫂'), {})

        # Favorite & typing cancel (debounced, stores zero draft text).
        record_user_favorite_event(chat, 'a1', True)
        self.assertTrue(record_typing_cancelled(chat))
        self.assertFalse(record_typing_cancelled(chat))  # cooldown prevents spam

        notices = model_interaction_timeline(chat)
        self.assertEqual(len(notices), 5)
        self.assertEqual([row['time'] for row in notices], sorted(row['time'] for row in notices))
        self.assertEqual(len(model_interaction_timeline(chat, after=notices[-1]['time'])), 0)

        # Current reaction state is attached to the original message, not a new user message.
        events = [{'role': 'assistant', 'message_id': 'a1', 'content': 'Hello there', 'media': {'kind': 'voice', 'mime': 'audio/mpeg'}}]
        record_user_reaction(chat, 'a1', '❤️')
        chat.store.append(f'{chat.cfg.id}/{processing.PROCESSING_LOG}', {'interaction': {
            'kind': 'react', 'actor': 'character', 'message_id': 'a1', 'emoji': '😭', 'at': '2026-12-30T15:33:35+00:00'}})
        events.append({'role': 'system', 'origin': 'interaction_activity', 'content': 'Synthetic'})
        history = [{'role': 'assistant', 'content': 'Hello there'}, {'role': 'system', 'content': 'Synthetic'}]
        project_open_state(chat, history, events)
        self.assertIn('Hello there', history[0]['content'])
        self.assertIn('Reaction by Lan at ', history[0]['content'])
        self.assertIn('Reaction by Peter at ', history[0]['content'])
        self.assertIn('😭', history[0]['content'])
        self.assertEqual(history[1]['content'], 'Synthetic')
        from veil.chat.request_context import fit_messages
        fit_messages(history, 0, len(history), lambda: False, cfg=lambda _: False, ratio=1,
                     image_tokens=1024, history_allowance=0, auxiliary=[])
        self.assertEqual([], history)

        # Mobile gateway validates react & voice_state cleanly.
        self.assertTrue(valid_message_action({'action': 'react', 'message_id': 'a1', 'emoji': '❤️'}))
        self.assertTrue(valid_message_action({'action': 'react', 'message_id': 'a1', 'emoji': ''}))
        self.assertFalse(valid_message_action({'action': 'react', 'message_id': 'a1', 'emoji': 'x' * 20}))
        self.assertTrue(valid_message_action({'action': 'voice_state', 'message_id': 'a1', 'state': 'played_complete'}))
        self.assertFalse(valid_message_action({'action': 'voice_state', 'message_id': 'a1', 'state': 'bogus'}))


if __name__ == '__main__':
    unittest.main()
