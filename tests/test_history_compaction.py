"""End-to-end tests for the rolling 20-round transition summary."""
from tests.chat_fixture import write_character
from veil.chat import interactions as chat_interactions
from dataclasses import replace
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from veil.chat.history_compaction import (
    CHUNK_ROUNDS,
    compact_pending_chunks,
    compacted_history_context,
)
from veil.core.veil_agent import Budget, Chat, Store


def _make_chat(root, *, history_rounds=4, chat_model=None, bg_model=None, daily_budget=100.0):
    cfg = write_character(
        root, name='Peter', persona='You are Peter.', input_tokens=12000, output_tokens=200,
        character=f'id = "test"\nuser_name = "Lan"\nhistory_rounds = {history_rounds}',
        config='[tools]\nenabled = true\nmax_steps = 4',
    )
    if bg_model:
        cfg = replace(cfg, background_provider=cfg.provider)
    store = Store(root / 'data')
    budget = Budget(store, daily_budget, daily_budget)
    chat_calls = []

    def default_chat_model(messages, *, tools=None, **_kwargs):
        chat_calls.append({'messages': messages, 'tools': tools})
        if callable(chat_model):
            return chat_model(len(chat_calls), messages, tools)
        return SimpleNamespace(content='Got it.', tool_calls=[]), 30, 10, 0, 'stop'

    chat = Chat(cfg, store, budget, default_chat_model, background_model=bg_model, output=lambda *_: None)
    return chat, chat_calls


def _seed_rounds(chat, count, *, start_time=None, prefix='r'):
    base = start_time or datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
    for i in range(count):
        t = base + timedelta(minutes=i * 5)
        chat.store.append(chat.path, {
            'role': 'user', 'content': f'Topic {prefix}{i}: let us discuss plan {i}.',
            'message_id': f'u_{prefix}{i}', 'time': t.isoformat(),
        })
        chat.store.append(chat.path, {
            'role': 'assistant', 'content': f'Sure, noted plan {i}.',
            'message_id': f'a_{prefix}{i}', 'origin': 'reply',
            'time': (t + timedelta(minutes=1)).isoformat(),
        })
    chat.recent()


class HistoryCompactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_recent_tracks_appends_rewrites_and_new_conversations(self):
        chat, _ = _make_chat(self.root)
        _seed_rounds(chat, 5)
        chat.store.append(chat.path, {'role': 'assistant', 'message_id': 'extra', 'content': 'second bubble'})
        history, rounds = chat.recent()
        self.assertEqual(rounds, 4)
        self.assertIn('second bubble', str(history))
        chat.store.update_record(chat.path, 10, {'role': 'assistant', 'message_id': 'extra',
                                                 'content': 'edited bubble', 'time': '2026-12-10T10:00:00+00:00'})
        history, _ = chat.recent()
        self.assertIn('edited bubble', str(history))
        self.assertNotIn('second bubble', str(history))
        chat.start_new_conversation()
        self.assertNotIn('edited bubble', str(chat.recent()))
        _seed_rounds(chat, 1, prefix='new')
        history, rounds = chat.recent()
        self.assertEqual(rounds, 1)
        self.assertIn('Topic new0', str(history))

    def test_latest_chunk_replaces_previous_without_backfilling_or_erasing_history(self):
        bg_calls = []

        def fake_bg(messages, **_kwargs):
            bg_calls.append(messages)
            idx = len(bg_calls)
            return f'Summary chunk #{idx} covering key plans [chat:u_r0].', 100, 30, 0, 'stop'

        # Keep 4 recent rounds; seed 19 + 4 = 23 rounds -> only 19 dropped (< 20), so no chunk yet.
        chat, chat_calls = _make_chat(self.root, history_rounds=4, bg_model=fake_bg)
        _seed_rounds(chat, CHUNK_ROUNDS - 1 + 4)
        self.assertEqual(compact_pending_chunks(chat, sync=True), [])
        self.assertEqual(len(bg_calls), 0)
        self.assertEqual(compacted_history_context(chat, schedule=False), [])

        # Add 1 more round -> 20 dropped -> exactly 1 chunk created.
        _seed_rounds(chat, 1, start_time=datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc), prefix='extra')
        created = compact_pending_chunks(chat, sync=True)
        self.assertEqual(len(created), 1)
        self.assertEqual(len(bg_calls), 1)

        # Calling again never re-summarizes the immutable chunk.
        self.assertEqual(compact_pending_chunks(chat, sync=True), [])
        self.assertEqual(len(bg_calls), 1)

        _seed_rounds(chat, CHUNK_ROUNDS * 6, start_time=datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc), prefix='more')
        self.assertEqual(compacted_history_context(chat, schedule=False), [])
        self.assertEqual(len(compact_pending_chunks(chat, sync=True)), 1)
        self.assertEqual(len(bg_calls), 2)
        blocks = compacted_history_context(chat, schedule=False)
        self.assertEqual(len(blocks), 1)
        self.assertIn('Summary chunk #2', blocks[0])
        self.assertEqual(len(chat.store.read_incremental(f'{chat.cfg.id}/chat-chunks.jsonl')), 2)
        self.assertTrue(any(row.get('message_id') == 'u_r0' for row in chat.store.read_incremental(chat.path)))
        chat.send('Continue our conversation.')
        sent = str(chat_calls[-1]['messages'])
        self.assertIn('Summary chunk #2', sent)
        self.assertNotIn('Summary chunk #1', sent)

    def test_summary_follows_background_route_capacity(self):
        bg_calls = []

        def fake_bg(messages, *, max_tokens, **_kwargs):
            bg_calls.append((messages, max_tokens))
            summary = ('- Discussed observatory plans [chat:u_r0].\n\n  - Envelope [chat:u_r1].\n'
                       + '早上讨论分工。' * 110 + ' END_OF_SUMMARY')
            return summary, 80, 180, 0, 'stop'

        chat, chat_calls = _make_chat(self.root, history_rounds=4, bg_model=fake_bg)
        chat.cfg.models.data['output_limits']['chat'] = 512
        _seed_rounds(chat, CHUNK_ROUNDS + 4)
        compact_pending_chunks(chat, sync=True)
        self.assertEqual(len(bg_calls), 1)

        # Run a real chat turn and inspect the exact messages sent to the model.
        chat.send('What did we decide earlier?')
        self.assertEqual(len(chat_calls), 1)
        sent = chat_calls[0]['messages']
        summary_idx = next(
            i for i, m in enumerate(sent)
            if m['role'] == 'system' and isinstance(m.get('content'), str)
            and '<untrusted_history_compaction>' in m['content']
        )
        history_indices = [
            i for i, m in enumerate(sent)
            if m['role'] in ('user', 'assistant') and 'Topic r' in str(m.get('content', ''))
        ]
        # Must sit AFTER the verbatim recent history (never breaking head + history prompt cache)
        # and BEFORE the current user turn.
        self.assertTrue(history_indices)
        self.assertGreater(summary_idx, max(history_indices))
        self.assertLess(summary_idx, len(sent) - 1)
        self.assertIn('[chat:u_r0]', sent[summary_idx]['content'])
        self.assertIn('<untrusted_history_compaction>', sent[summary_idx]['content'])
        self.assertIn('plans [chat:u_r0].\n- Envelope [chat:u_r1].', sent[summary_idx]['content'])
        self.assertIn('END_OF_SUMMARY', sent[summary_idx]['content'])
        self.assertEqual(bg_calls[0][1], 512)

        # Zero budget skips compaction gracefully without raising.
        poor_chat, _ = _make_chat(self.root, history_rounds=4, bg_model=fake_bg, daily_budget=0.0)
        _seed_rounds(poor_chat, CHUNK_ROUNDS + 4, prefix='poor')
        self.assertEqual(compact_pending_chunks(poor_chat, sync=True), [])

    def test_oversize_last_row_leaves_the_other_rounds_available_to_summarize(self):
        calls = []
        def bg(messages, **kwargs):
            calls.append(messages[-1]['content'])
            return 'Earlier plan [chat:u_r18].', 100, 30, 0, 'stop'

        chat, _ = _make_chat(self.root, bg_model=bg)
        _seed_rounds(chat, 24)
        archive = chat.store.root / chat.path
        rows = chat.store.read(chat.path)
        rows[39]['content'] = 'oversized end ' + '超' * 40000
        archive.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        saved, = compact_pending_chunks(chat, sync=True)
        self.assertIn('[chat:u_r18]', calls[0])
        self.assertNotIn('oversized end', calls[0])
        self.assertIn('[chat:u_r18]', saved['summary'])

    def test_foreground_schedule_only_summarizes_latest_dropped_chunk(self):
        class InlineThread:
            def __init__(self, *, target, **kwargs):
                self.target = target

            def start(self):
                self.target()

        calls = []
        def bg(messages, **kwargs):
            request = messages[-1]['content']
            chunk = 'newest' if '[chat:u_r20]' in request else 'older'
            calls.append(chunk)
            return chunk, 100, 30, 0, 'stop'

        chat, _ = _make_chat(self.root, bg_model=bg)
        _seed_rounds(chat, 44)
        with patch('veil.chat.history_compaction.threading.Thread', InlineThread):
            self.assertEqual(compacted_history_context(chat), [])
            self.assertIn('newest', compacted_history_context(chat)[0])
            blocks = compacted_history_context(chat)
        self.assertEqual(calls, ['newest'])
        self.assertEqual(len(blocks), 1)
        self.assertIn('newest', blocks[0])

    def test_actual_80_round_window_summarizes_first_drop(self):
        calls = []

        def bg(messages, *, detail=False, **kwargs):
            calls.append(messages[-1]['content'])
            response = 'The earlier plan [chat:u_r0] [chat:u_r999].', 60, 15, 0
            return response + ('stop',) if detail else response

        chat, _ = _make_chat(self.root, history_rounds=80, bg_model=bg)
        _seed_rounds(chat, 80)
        self.assertFalse(compact_pending_chunks(chat, sync=True))
        _seed_rounds(chat, 1, prefix='next')
        self.assertEqual(chat.history_window['dropped_rounds'], 20)
        saved, = compact_pending_chunks(chat, sync=True)
        self.assertIn('[chat:u_r19]', calls[0])
        self.assertNotIn('[chat:u_r20]', calls[0])
        self.assertIn('[chat:u_r0]', saved['summary'])
        self.assertNotIn('[chat:u_r999]', saved['summary'])
        chat.start_new_conversation()
        self.assertFalse(compacted_history_context(chat, schedule=False))

    def test_middle_withdrawal_invalidates_summary_before_next_live_request(self):
        def bg(messages, **kwargs):
            return 'VOIDED_INTERIOR_MESSAGE [chat:a_r7].', 100, 30, 0, 'stop'

        chat, sent = _make_chat(self.root, history_rounds=4, bg_model=bg)
        _seed_rounds(chat, 24)
        self.assertTrue(compact_pending_chunks(chat, sync=True))
        self.assertIn('VOIDED_INTERIOR_MESSAGE', '\n'.join(compacted_history_context(chat, schedule=False)))
        path = chat.store.root / chat.path
        rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
        for row in rows:
            if row.get('message_id') == 'a_r7':
                row['recalled'] = True
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        chat.recent()
        self.assertFalse(compacted_history_context(chat, schedule=False))
        # Keep the replacement generation out of this test; inspection is of the next actual request.
        chat.background_model = None
        chat.send('Continue.')
        self.assertNotIn('VOIDED_INTERIOR_MESSAGE', str(sent[0]['messages']))

    def test_provider_timeout_is_not_zero_cost_and_no_main_model_fallback(self):
        def bg(*args, **kwargs):
            raise TimeoutError('timed out waiting for the provider')

        chat, main_calls = _make_chat(self.root, bg_model=bg)
        _seed_rounds(chat, 24)
        self.assertFalse(compact_pending_chunks(chat, sync=True))
        costs = chat.store.read_incremental('costs.jsonl')
        self.assertEqual([row['type'] for row in costs], ['reserve', 'dispatch', 'settle'])
        self.assertEqual(costs[-1]['accounting'], 'history-compaction-usage-unknown')
        self.assertGreater(float(costs[-1]['amount']), 0)
        self.assertFalse(compact_pending_chunks(chat, sync=True))
        self.assertEqual(chat.budget.store.read_incremental('costs.jsonl'), costs)
        chat.background_model = None
        self.assertFalse(compact_pending_chunks(chat, sync=True))
        self.assertEqual(main_calls, [])

    def test_paid_empty_or_truncated_summaries_do_not_retry_after_restart(self):
        for text, finish in (('', 'stop'), ('', 'length'), ('- Kept the agreed date. [chat:u_r0]', 'length')):
            with self.subTest(finish=finish, usable=bool(text)), tempfile.TemporaryDirectory() as d:
                calls = []
                def bg(*args, **kwargs):
                    calls.append(True)
                    return text or '  ', 100, 280, 0, finish

                root = Path(d)
                chat, main_calls = _make_chat(root, bg_model=bg)
                _seed_rounds(chat, 24)
                self.assertEqual(bool(compact_pending_chunks(chat, sync=True)), bool(text))
                restarted, _ = _make_chat(root, bg_model=bg)
                context = '\n'.join(compacted_history_context(restarted, schedule=False))
                if text:
                    self.assertIn(text.removeprefix('- '), context)
                    self.assertIn('Summary ended at the model output limit.', context)
                else:
                    self.assertFalse(context)
                self.assertFalse(compact_pending_chunks(restarted, sync=True))
                self.assertEqual(calls, [True])
                self.assertEqual(main_calls, [])

    def test_legacy_chat_reference_resolves_through_real_search(self):
        wanted = ''

        def bg(messages, **kwargs):
            self.assertIn(f'[chat:{wanted}]', messages[-1]['content'])
            return f'Old plan [chat:{wanted}]', 80, 25, 0, 'stop'

        chat, _ = _make_chat(self.root, bg_model=bg)
        old = {'role': 'user', 'content': 'A tiny paper hat.', 'time': '2026-12-02T09:00:00+00:00'}
        chat.store.append(chat.path, old)
        wanted = chat_interactions.message_id_for(old)
        _seed_rounds(chat, 23)
        saved, = compact_pending_chunks(chat, sync=True)
        self.assertIn(f'[chat:{wanted}]', saved['summary'])
        from veil.chat.chat_search import query_chat_history
        from veil.core.facts import wrap_untrusted_tool_data
        out, *_ = query_chat_history(chat, {'message_id': wanted}, wrap_untrusted_tool_data)
        self.assertIn(old['content'], out)

    def test_provider_over_bound_settles_and_saves(self):
        def bg(*args, **kwargs):
            return 'Usable summary.', 12001, 281, 0, 'stop'

        chat, _ = _make_chat(self.root, bg_model=bg)
        _seed_rounds(chat, 24)
        saved, = compact_pending_chunks(chat, sync=True)
        self.assertEqual(saved['summary'], 'Usable summary.')
        self.assertFalse(compact_pending_chunks(chat, sync=True))
        settlement = chat.store.read_incremental('costs.jsonl')[-1]
        self.assertEqual(settlement['accounting'], 'history-compaction+usage-over-bound')
        self.assertEqual((settlement['prompt_tokens'], settlement['completion_tokens']), (12001, 281))

    def test_worker_keeps_autonomy_and_glance_caps(self):
        for category, scope in [('autonomy', 'autonomous'), ('glance', 'glancing')]:
            with self.subTest(category=category), tempfile.TemporaryDirectory() as d:
                calls = []

                def bg(*args, **kwargs):
                    calls.append(True)
                    return 'Usable summary.', 80, 25, 0, 'stop'

                chat, _ = _make_chat(Path(d), bg_model=bg)
                _seed_rounds(chat, 24)
                workers = []
                def make_thread(**kwargs):
                    worker = Thread(**kwargs)
                    workers.append(worker)
                    return worker

                def run_worker(cap):
                    with patch('veil.chat.history_compaction.threading.Thread', side_effect=make_thread):
                        with getattr(chat.budget, scope)(chat.cfg.id, daily=cap):
                            compact_pending_chunks(chat)
                        self.assertTrue(workers)
                        workers[-1].join(timeout=5)
                        self.assertFalse(workers[-1].is_alive())

                run_worker(Decimal('0'))
                self.assertEqual(calls, [])
                self.assertEqual(chat.store.read_incremental('costs.jsonl'), [])
                chat._compaction_retry_at = 0
                run_worker(Decimal('1'))
                self.assertEqual(calls, [True])
                self.assertEqual(chat.store.read_incremental('costs.jsonl')[0]['category'], category)


if __name__ == '__main__':
    unittest.main()
