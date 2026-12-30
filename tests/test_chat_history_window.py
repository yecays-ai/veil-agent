"""Chat window rollover preserves original history and direct retrieval."""
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from tests.chat_fixture import write_character
from veil.chat import interactions as chat_interactions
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


class ChatHistoryWindowTests(unittest.TestCase):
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


    def test_legacy_chat_reference_resolves_through_real_search(self):
        from veil.chat.chat_search import query_chat_history
        from veil.core.facts import wrap_untrusted_tool_data
        chat, _ = _make_chat(self.root)
        old = {'role': 'user', 'content': 'A tiny paper hat.', 'time': '2026-12-02T09:00:00+00:00'}
        chat.store.append(chat.path, old)
        _seed_rounds(chat, 23)
        self.assertNotIn(old['content'], str(chat.recent()))
        wanted = chat_interactions.message_id_for(old)
        out, *_ = query_chat_history(chat, {'message_id': wanted}, wrap_untrusted_tool_data)
        self.assertIn(old['content'], out)

    def test_long_chat_no_summary_and_history_survives_restart(self):
        from veil.chat.chat_search import query_chat_history
        from veil.core.facts import wrap_untrusted_tool_data
        def unexpected_bg(*args, **kwargs):
            self.fail('Chat rollover must not request a background summary.')

        chat, calls = _make_chat(self.root, history_rounds=80, bg_model=unexpected_bg)
        _seed_rounds(chat, 81)
        original = chat.store.read_incremental(chat.path).copy()
        # Keep an old summary untouched; current chat must neither read nor inject it.
        old_chunks = f'{chat.cfg.id}/chat-chunks.jsonl'
        chat.store.append(old_chunks, {'chunk_id': 'old', 'summary': 'OBSOLETE SUMMARY'})
        before = (chat.store.root / old_chunks).read_bytes()
        self.assertEqual(chat.history_window['dropped_rounds'], 20)
        chat.send('Continue the conversation.')
        _seed_rounds(chat, 120, prefix='later')
        self.assertEqual(chat.history_window['dropped_rounds'], 140)
        chat.send('Still here.')
        with chat.background_turn('window-wake'):
            chat.send('Fictional wake', autonomy=True, persist_user=False, system_event=True)
        with chat.background_turn('window-glance', glance_steps=1):
            chat.send('Fictional glance', autonomy=True, persist_user=False, system_event=True)
        self.assertEqual(len(calls), 4)
        self.assertTrue(all('OBSOLETE SUMMARY' not in str(c['messages']) for c in calls))
        restarted, _ = _make_chat(self.root, history_rounds=80, bg_model=unexpected_bg)
        restarted.start_new_conversation()
        restarted.send('New conversation.')
        self.assertEqual(restarted.store.read_incremental(restarted.path)[:len(original)], original)
        out, *_ = query_chat_history(restarted, {'keywords': ['Topic r0']}, wrap_untrusted_tool_data)
        self.assertIn('Topic r0', out)
        out, *_ = query_chat_history(restarted, {'message_id': 'u_r0'}, wrap_untrusted_tool_data)
        self.assertIn('Topic r0', out)
        self.assertEqual((restarted.store.root / old_chunks).read_bytes(), before)
