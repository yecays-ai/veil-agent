"""Ticket 391: the read-only record of where each recall candidate went."""
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from test_recall_judge import FakeEmbedder, FakeJudgeModel
from test_recall_rotation import RecallMemoryFixture, seed_brain_rows

from tests.chat_fixture import _text_message, _tool_message
from veil.brain.brain_p4_api import library
from veil.brain.memory_agent import Memory
from veil.chat.turn import BackgroundContext
from veil.core.veil_agent import ActivityState, Budget, Chat, RequestFailed, Store
from veil.server.web_agent import Hub

ROWS = {
    'rose': {'content': 'garden roses planted together in spring', 'importance': 8},
    'archived_rose': {'content': 'archived garden roses from last year', 'type': 'archived'},
    'train': {'content': 'train trip to the coast with a broken window'},
}


class RecallDiagnosticsTests(RecallMemoryFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.memory = self.open_memory(ROWS, recall={'association_enabled': False})

    def chat(self, provider):
        memory = self.memory
        return Chat(memory.cfg, self.store, memory.budget, provider,
                    memory=memory, output=lambda _: None)

    def test_diagnostics_records_recall_lifecycle_without_query_or_memory_text(self):
        self.memory.context('garden roses')
        debug = self.memory.last_recall_debug
        self.assertTrue(debug['ombre'])
        self.assertEqual(debug['injected'], ['rose'])
        self.assertEqual(debug['judge']['status'], 'skipped')  # no judge attached
        self.memory.bind_recall_request('r1')
        self.memory.save_recall_debug('r1')
        raw = (self.store.root / 'fake' / 'recall-diagnostics.jsonl').read_text(encoding='utf-8')
        self.assertNotIn('garden', raw)
        self.assertNotIn('roses', raw)
        row = self.store.read('fake/recall-diagnostics.jsonl')[-1]
        self.assertEqual(row['request_id'], 'r1')
        self.assertEqual(row['injected'], ['rose'])
        self.assertEqual(row['query_chars'], len('garden roses'))
        self.assertEqual(row['association']['mode'], 'disabled')
        self.assertEqual(row['association']['picked'], [])
        self.memory.context('garden roses')
        self.memory.finish_recall(space=0)
        self.memory.finish_recall(space=0)  # A second trim doesn't report a drop twice.
        self.memory.save_recall_debug('r2')
        self.assertEqual(len(self.store.read('fake/recall-diagnostics.jsonl')), 1)
        self.memory.bind_recall_request('r2')
        self.memory.save_recall_debug('r2')
        persisted = self.store.read('fake/recall-diagnostics.jsonl')[-1]
        self.assertCountEqual(persisted['budget_dropped'], ['train', 'rose'])
        self.assertEqual(persisted['injected'], [])
        self.assertEqual(persisted['opening'], [])

    def test_association_reports_the_judgment_not_search_fallback(self):
        memory = self.memory
        memory.set_association_enabled(True)
        memory.context('garden roses')
        self.assertEqual(memory.last_recall_debug['association']['mode'], 'skipped')
        self.assertEqual(memory.last_recall_debug['association']['picked'], [])

        model = FakeJudgeModel(pick=['garden roses'])
        memory.embedder = lambda: FakeEmbedder()
        memory.attach_recall_judge(memory.cfg, model)
        memory.context('garden roses')
        self.assertEqual(memory.last_recall_debug['association']['picked'], ['rose'])
        model.pick = []
        memory.context('garden roses')
        self.assertEqual(memory.last_recall_debug['association']['reason'], 'judge_selected_none')
        model.error = ConnectionError('down')
        memory.context('garden roses')
        debug = memory.last_recall_debug
        self.assertEqual(debug['injected'], ['rose'])
        self.assertEqual(debug['association']['mode'], 'fallback')
        self.assertEqual(debug['association']['picked'], [])

    def counts(self, hub):
        return {item['memory_id']: item['recalled'] for item in library(hub, {'status': ['all']})['items']}

    def test_glance_and_cancel_do_not_count_the_previous_chat_again(self):
        stopped = False

        def model(messages, **_):
            if stopped:
                chat.user_stop.set()
            return 'Fictional reply', 100, 20, 0

        chat = self.chat(model)
        hub = Hub('Example', ActivityState(self.store.root / 'fake/state.json'))
        hub.chat = chat
        chat.send('garden roses')
        self.assertEqual(self.counts(hub)['rose'], 1)
        chat.bg = BackgroundContext(glance_steps=4)
        for stopped in (False, False, True):
            chat.send('generic glance', autonomy=True, persist_user=False)
            self.assertEqual(self.counts(hub)['rose'], 1)
        self.assertEqual(len(self.store.read('fake/recall-diagnostics.jsonl')), 1)
        chat.bg, stopped = None, False
        self.memory.rotation.forget('rose')
        chat.send('garden roses')
        self.assertEqual(self.counts(hub)['rose'], 2)

    def test_real_tool_followup_preserves_only_the_right_receipts(self):
        for name, after_send, later, expected in (
                ('empty', True, (), ['rose']),
                ('different', True, ('train',), ['rose', 'train']),
                ('same', True, ('rose',), ['rose']),
                ('no_visible_reply_yet', False, ('train',), ['rose', 'train']),
                ('no_final_delivery', False, ('train',), [])):
            with self.subTest(name=name):
                self._check_tool_followup(name, after_send, later, expected)

    def _check_tool_followup(self, name, after_send, later, expected):
        store = Store(self.store.root / name)
        cfg = replace(self.memory.cfg, tools={'enabled': True, 'max_steps': 6})
        seed_brain_rows(store.root / 'fake/brain.db', ROWS)
        memory = Memory(cfg, store, Budget(store), Mock())
        memory.embedder = lambda: None
        self.addCleanup(memory.__exit__, None, None, None)
        hub = Hub('Example', ActivityState(store.root / 'fake/state.json'))
        footer = []

        def model(messages, **_):
            footer.append(str(messages))
            if len(footer) == 1:
                if not after_send:
                    self.assertEqual(hub.submit('new input', 'followup').status, 'accepted')
                return _tool_message(('first-send', 'bubble_up', {'text': 'Initial bubble', 'done': False})), 100, 20, 0
            if name == 'no_final_delivery':
                raise RuntimeError('fixture model transport failed')
            return _text_message('Final bubble'), 100, 20, 0

        def output(row):
            if after_send and str(row) == 'Example: Initial bubble':
                self.assertEqual(hub.submit('new input', 'followup').status, 'accepted')

        chat = Chat(cfg, store, Budget(store), model, memory=memory, output=output)
        hub.chat = chat
        chat.claim_steer, chat.steer_pending = hub.claim_steer, hub.input_coordinator.steer_pending
        self.assertEqual(hub.submit('original question', 'first').status, 'accepted')
        initial = hub._chat_batch(hub.input_coordinator.take())

        memory.opening = []  # Only the two scripted searches contribute to delivery receipts.
        batches = iter([('rose',), later])
        def candidates(*_a, **_kw):
            return list(next(batches)), None

        with patch.object(hub.input_coordinator, 'wait_for_complete_expression'), patch.object(
                memory, '_find_recall_candidates', side_effect=candidates), patch.dict(
                memory.recall_settings, {'cooldown_turns': 0}):
            if name == 'no_final_delivery':
                with self.assertRaises(RequestFailed):
                    chat.send(str(initial), user_events=initial.user_events)
            else:
                chat.send(str(initial), user_events=initial.user_events)
        self.assertEqual(len(footer), 2)
        self.assertIn('new input', footer[1])
        for key in ('rose', 'train'):
            self.assertEqual(ROWS[key]['content'] in footer[1], key in later)
        messages = store.read('fake/chat.jsonl')
        self.assertEqual([r['message_id'] for r in messages if r['role'] == 'user'], ['first', 'followup'])
        replies = [r for r in messages if r['role'] == 'assistant']
        receipts = store.read('fake/recall-diagnostics.jsonl')
        self.assertEqual(len(receipts), 1)
        if name == 'no_final_delivery':
            self.assertEqual(replies, [])
            self.assertTrue(receipts[0]['lifecycle']['rolled_back'])
            self.assertFalse(receipts[0]['lifecycle']['delivered'])
            self.assertNotIn('rose', memory.surfaced_versions)
        else:
            self.assertEqual([r['content'] for r in replies],
                             ['Initial bubble', 'Final bubble'] if after_send else ['Final bubble'])
            self.assertEqual(replies[-1]['memory_refs'], expected)
            self.assertEqual(receipts[0]['lifecycle']['received'], expected)
            self.assertTrue(receipts[0]['lifecycle']['delivered'])
            self.assertEqual(receipts[0]['request_id'], replies[-1]['request_id'])
        self.assertEqual(self.counts(hub), {key: int(key in expected) for key in ROWS})

        reopened = Memory(cfg, store, Budget(store), Mock())
        self.addCleanup(reopened.__exit__, None, None, None)
        self.assertEqual(set(reopened.rotation.last), set(expected))

    def test_failed_chat_turn_reverses_recall_marks_for_its_request(self):
        self.chat(lambda *_a, **_kw: ('Safe reply', 100, 20, 0)).send('train trip')
        before = dict(self.memory.rotation.last), set(self.memory.surfaced_versions)
        self.assertIn('train', before[1])

        def fail_after_recall(messages, **_):
            self.assertNotIn('rose', self.memory.rotation.last)
            self.assertNotIn('rose', self.memory.surfaced_versions)
            self.assertTrue(self.memory._delivery['id'])
            raise RuntimeError('fixture model transport failed')

        with self.assertRaises(RequestFailed):
            self.chat(fail_after_recall).send('garden roses')
        self.assertEqual(before, (dict(self.memory.rotation.last), set(self.memory.surfaced_versions)))
        self.assertIsNone(self.memory._delivery)
        self.assertTrue(self.memory.last_recall_debug['lifecycle']['rolled_back'])

    def test_edit_while_the_model_reads_cannot_be_undone_by_a_stale_hold(self):
        from veil.brain.memory_native import NativeMemoryTools

        tools = NativeMemoryTools(self.memory)
        shown = []

        def provider(messages, **_):
            prompt = '\n'.join(m['content'] for m in messages if isinstance(m.get('content'), str))
            self.assertIn(ROWS['rose']['content'], prompt)
            key = prompt.split('[bucket_id:')[1].split(']')[0]
            shown.append(key)
            self.assertTrue(tools.panel_edit(key, {'content': 'The roses are indoors now.'})[0])
            return 'Got it.', 100, 20, 0

        self.chat(provider).send('garden roses')
        key, = shown
        stale = {'target_id': key, 'content': 'The roses are still out in the garden.'}
        for _ in range(2):
            self.assertNotEqual(tools.invoke('hold', stale)[1], '成功')
        read = {'memory_id': key}
        self.assertIn('indoors', tools.invoke('read_memory', read)[0])
        self.assertTrue(tools.panel_edit(key, {'content': 'The roses moved to the balcony.'})[0])
        self.assertNotEqual(tools.invoke('hold', stale)[1], '成功')
        self.assertIn('balcony', tools.invoke('read_memory', read)[0])
        self.assertEqual(tools.invoke('hold', {'target_id': key, 'content': 'Roses on the balcony.'})[1], '成功')
        self.assertIn('Roses on the balcony.', tools.invoke('read_memory', read)[0])

    def test_panel_edit_reaches_the_actual_chat_request_and_only_then_grants_access(self):
        from test_native_memory import fixture_event_append

        from veil.brain.memory_native import NativeMemoryTools

        fixture_event_append(self.memory, 'events', {'event_id': 'garden', 'memory_id': 'rose',
                                                    'story': 'OUTDATED_GARDEN_STORY'})
        from veil.brain.storage.brain_writer import memory_edit_revision
        title = self.memory.title_for('rose')
        revision = memory_edit_revision('OUTDATED_GARDEN_STORY', title, '')
        ok, reason = NativeMemoryTools(self.memory).panel_edit('rose', {'content': 'Garden roses: EDITED_GARDEN_TEXT'},
                                                               expected_sha256=revision)
        self.assertTrue(ok, reason)
        captured = []
        def provider(messages, **_):
            self.assertNotIn('rose', self.memory.surfaced_versions)
            captured.extend(m.get('content') for m in messages if isinstance(m.get('content'), str))
            return 'Got it.', 100, 20, 0
        chat = self.chat(provider)
        chat.send('garden roses')
        self.assertIn('EDITED_GARDEN_TEXT', '\n'.join(captured))
        self.assertNotIn('OUTDATED_GARDEN_STORY', '\n'.join(captured))
        self.assertIn('rose', self.memory.surfaced_versions)
        self.assertIn('rose', self.memory.rotation.last)
        self.assertIn('rose', chat.turn.memory_refs)

    def test_final_fit_keeps_the_pin_and_only_receipts_the_remaining_record(self):
        from veil.chat.request_context import TurnContext
        from veil.core.facts import estimate_message_tokens
        self.memory = self.open_memory({
            'pin': {'content': 'Garden roses are red.', 'pinned': True},
            'other': {'content': 'Garden roses are blooming. ' * 12},
        }, recall={'association_enabled': False})
        sent = []
        def provider(messages, **_):
            sent.extend(messages)
            return 'Got it.', 100, 20, 0
        chat = self.chat(provider)
        bound = TurnContext.bound
        def tight(turn, *, required=False):
            if required:
                return bound(turn, required=True)
            return turn.limit - 78 + estimate_message_tokens(turn.recalled_memories, turn.calibration)

        with patch.object(TurnContext, 'bound', tight):
            chat.send('garden roses')
        debug = self.memory.last_recall_debug
        self.assertTrue(debug['final_trim'])
        self.assertIn('Garden roses are red.', str(sent))
        self.assertNotIn('blooming', str(sent))
        self.assertEqual(['pin'], debug['injected'])
        self.assertEqual(['pin'], debug['lifecycle']['received'])
        self.assertIn('other', debug['budget_dropped'])
        self.assertNotIn('other', self.memory.surfaced_versions)
        self.assertNotIn('other', self.memory.rotation.last)

    def test_final_fit_does_not_unlock_or_forget_a_trimmed_memory(self):
        self.memory.rotation.last['rose'] = -5
        def provider(messages, **_):
            self.assertNotIn('garden roses planted', str(messages))
            return 'Got it.', 100, 20, 0
        chat = self.chat(provider)

        from veil.chat.request_context import TurnContext
        bound = TurnContext.bound
        def no_space(turn, *, required=False):
            return bound(turn, required=True) if required else turn.limit + bool(turn.recalled_memories)

        with patch.object(TurnContext, 'bound', no_space):
            chat.send('garden roses')
        self.assertNotIn('rose', self.memory.last_context_refs)
        self.assertTrue(self.memory.last_recall_debug['final_trim'])
        self.assertNotIn('rose', self.memory.last_recall_debug['injected'])
        self.assertNotIn('rose', self.memory.last_recall_debug['relevant_recall'])
        self.assertIn('rose', self.memory.last_recall_debug['budget_dropped'])
        self.assertNotIn('rose', self.memory.last_recall_debug['lifecycle']['received'])
        self.assertEqual(self.memory.without_recalled_notes('Notes\nRose', [dict(id='rose', body='garden roses', line='Rose')]), 'Notes\nRose')
        self.assertNotIn('rose', self.memory.surfaced_versions)
        self.assertEqual(-5, self.memory.rotation.last['rose'])

    def test_an_archived_hit_is_explained_instead_of_silently_dropped(self):
        stale_hits = (
            [{'id': 'archived_rose', 'title': 'archived garden roses', 'body': ''},
             {'id': 'rose', 'title': 'garden roses', 'body': ''}],
            {'channel': 'fake', 'candidate_count': 2},
        )
        with patch('veil.brain.recall.brain_retrieval.search_rows', return_value=stale_hits):
            self.memory.context('archived garden roses')
        hidden = self.memory.last_recall_debug['hidden']
        self.assertIn({'id': 'archived_rose', 'reason': 'archived'}, hidden)

    def test_the_diagnostics_file_is_rolling(self):
        self.memory.context('garden roses')
        for index in range(250):
            self.memory.bind_recall_request(f'r{index}')
            self.memory.save_recall_debug(f'r{index}')
        rows = self.store.read('fake/recall-diagnostics.jsonl')
        self.assertLessEqual(len(rows), 240)
        self.assertNotEqual(rows[0]['request_id'], 'r0')
        self.assertEqual(rows[-1]['request_id'], 'r249')


if __name__ == '__main__':
    unittest.main()
