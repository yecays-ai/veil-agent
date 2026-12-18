import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.timeline_support import timeline_payload, without_time
from veil import prompts
from veil.prompts.store import PromptStore
from veil.core.facts import parse_cache_usage
from veil.core.veil_agent import Budget, Character, Chat, Store, history_keep, self_facts


class CacheOrderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'data')
        provider = {'model': 'fake', 'max_input_tokens': 60000, 'input_cny_per_million': 2,
                    'output_cny_per_million': 8, 'cached_input_cny_per_million': 1}
        self.cfg = Character('fake', 'Example', 'fictional persona', 20, 1024, provider, 'fake')
        self.clock = ['2026-10-19T09:00:00+08:00']
        self.budget = Budget(self.store, clock=lambda: self.clock[0])
        self.sent = []

        def model(messages, **kwargs):
            self.sent.append([dict(m) for m in messages])
            return 'reply', 1000, 20, 800
        self.chat = Chat(self.cfg, self.store, self.budget, model)

    def test_everything_that_changes_comes_after_the_history(self):
        self.chat.send('one')
        self.clock[0] = '2026-10-19T09:05:00+08:00'
        self.chat.send('two')
        first, second = self.sent
        # Persona, stable facts and the whole earlier conversation are byte-identical at the start.
        prefix = first[:-2]  # persona, stable facts (the changing facts and the user message follow)
        self.assertEqual(second[:len(prefix)], prefix)
        self.assertEqual([{'role': row['role'], 'content': timeline_payload(row['content'])}
                          for row in second[len(prefix):len(prefix) + 2]],
                         [{'role': 'user', 'content': 'one'}, {'role': 'assistant', 'content': 'reply'}])
        # Time and ledger sit right before the user's message, not in the prefix.
        for message in second[:-2]:
            self.assertNotIn('Local time', message['content'])
            self.assertNotIn('ledger', message['content'])
        self.assertIn('Local time: 2026-10-19T09:05', second[-2]['content'])
        self.assertEqual(second[-1]['role'], 'user')
        self.assertEqual(timeline_payload(second[-1]['content']), 'two')

    def test_live_tool_description_cannot_rewrite_stable_system_facts(self):
        collapsed = SimpleNamespace(description='Collapsed tool groups.')
        expanded = SimpleNamespace(description='Expanded browser and files.')
        left = self_facts(self.cfg, self.budget, capabilities=collapsed)[0]
        right = self_facts(self.cfg, self.budget, capabilities=expanded)[0]
        self.assertEqual(left, right)
        self.assertNotIn('Collapsed tool groups', left)
        self.assertNotIn('Expanded browser', right)

    def test_saved_system_facts_can_keep_retired_maintenance_placeholder(self):
        overrides = Path(self.temp.name) / 'instructions'
        overrides.mkdir()
        saved = overrides / 'system.facts.md'
        old = b'Custom facts for {name}. {maintenance}Keep my wording.'
        saved.write_bytes(old)

        with patch.object(prompts, '_store', PromptStore(prompts.DEFAULTS, overrides)):
            self.chat.send('hello')

        self.assertIn('Custom facts for "Example". Keep my wording.',
                      [message['content'] for message in self.sent[-1] if message['role'] == 'system'])
        self.assertEqual(saved.read_bytes(), old)

    def test_recalled_memory_does_not_break_the_prefix(self):
        memory = Mock()
        memory.context.side_effect = [[], [{'role': 'system', 'content': 'recalled: blue'}]]
        chat = Chat(self.cfg, self.store, self.budget, self.chat.model, memory)
        chat.send('one')
        chat.send('two')
        first, second = self.sent[-2:]
        prefix = first[:-2]
        self.assertEqual(second[:len(prefix)], prefix)
        self.assertNotIn('recalled: blue', [m['content'] for m in second[:len(prefix) + 2]])
        self.assertIn('recalled: blue', [m['content'] for m in second[-3:-1]])

    def test_updated_experience_notes_follow_chat_history(self):
        self.chat.experience = Mock()
        self.chat.experience.context.side_effect = [
            {'role': 'system', 'content': 'recent note: old'},
            {'role': 'system', 'content': 'recent note: updated'},
        ]
        self.chat.send('one')
        self.chat.send('two')
        first, second = self.sent
        note_at = next(i for i, row in enumerate(first) if row['content'] == 'recent note: old')
        self.assertEqual(second[:note_at], first[:note_at])
        self.assertTrue(any(row['role'] == 'user' and without_time(row['content']) == 'one' for row in second[:next(
            i for i, row in enumerate(second) if row['content'] == 'recent note: updated')]))

    def test_history_start_moves_in_chunks_not_every_message(self):
        starts = {}
        for total in range(1, 61):
            keep = history_keep(total, 20)
            self.assertLessEqual(keep, 20)
            self.assertGreaterEqual(keep, min(total, 16))
            starts.setdefault(total - keep, []).append(total)
        # Only a handful of different start positions, each reused for several messages in a row.
        self.assertLessEqual(len(starts), 10)
        self.assertTrue(all(len(v) >= 5 or v[0] <= 20 for v in starts.values() if v[-1] < 56))

    def test_peter_window_of_80_rounds_drops_20_at_a_time(self):
        # Ticket 356: with 80 rounds the start of the request stays put for 20 messages in a row.
        starts = {}
        for total in range(1, 241):
            keep = history_keep(total, 80)
            self.assertLessEqual(keep, 80)
            self.assertGreaterEqual(keep, min(total, 61))
            starts.setdefault(total - keep, []).append(total)
        self.assertEqual(sorted(starts)[:4], [0, 20, 40, 60])
        self.assertTrue(all(len(v) == 20 for start, v in starts.items() if 0 < start < 160))

    def test_peter_config_keeps_80_rounds(self):
        import tomllib
        from pathlib import Path
        cfg = tomllib.loads((Path(__file__).resolve().parents[1] / 'characters/peter/character.toml')
                            .read_text(encoding='utf-8'))
        self.assertEqual(cfg['history_rounds'], 80)

    def test_small_windows_keep_plain_sliding(self):
        self.assertEqual([history_keep(t, 3) for t in range(1, 8)], [1, 2, 3, 3, 3, 3, 3])
        self.assertEqual(history_keep(5, 2), 2)

    def test_cache_display_reports_todays_hit_rate(self):
        self.assertIn('暂无', self.budget.cost_lines()[1])
        self.chat.send('one')
        self.chat.send('two')
        text = self.budget.cost_lines()[1]
        self.assertIn('80%', text)
        self.assertIn('1600 / 已报告输入 2000', text)
        self.clock[0] = '2026-10-20T09:00:00+08:00'
        self.assertIn('暂无', self.budget.cost_lines()[1])

    def test_missing_cache_usage_is_unknown_but_charged_at_regular_input_rate(self):
        request_id, reserved = self.budget.reserve(self.cfg)
        self.budget.settle(request_id, self.cfg, 1000, 20, None)
        row = self.store.read('costs.jsonl')[-1]
        self.assertEqual(row['cached_tokens'], 0)
        self.assertIs(row['cache_reported'], False)
        self.assertEqual(row['amount'], str((1000 * 2 + 20 * 8) / 1_000_000))
        self.assertIn('未报告缓存用量', self.budget.cost_lines()[1])
        self.assertNotIn('缓存命中 0%', self.budget.cost_lines()[1])

        request_id, reserved = self.budget.reserve(self.cfg)
        self.budget.settle(request_id, self.cfg, 1000, 20, 0)
        self.assertIs(self.store.read('costs.jsonl')[-1]['cache_reported'], True)
        self.assertIn('已报告输入 1000 tokens', self.budget.cost_lines()[1])
        self.assertIn('另有 1 次', self.budget.cost_lines()[1])

    def test_usage_field_variants_and_ambiguous_values(self):
        cases = [
            ({'prompt_cache_hit_tokens': 40}, (40, 'reported', 'prompt_cache_hit_tokens')),
            ({'prompt_tokens_details': {'cached_tokens': 40}},
             (40, 'reported', 'prompt_tokens_details.cached_tokens')),
            ({'input_tokens_details': {'cached_tokens': 40}},
             (40, 'reported', 'input_tokens_details.cached_tokens')),
            ({'cache_read_input_tokens': 40}, (40, 'reported', 'cache_read_input_tokens')),
            ({'total_cached_tokens': 40}, (40, 'reported', 'total_cached_tokens')),
            ({'prompt_cache_hit_tokens': 0}, (0, 'reported', 'prompt_cache_hit_tokens')),
            ({}, (None, 'unreported', None)),
            ({'prompt_cache_hit_tokens': 40, 'cache_read_input_tokens': 30},
             (None, 'conflicting', None)),
            ({'prompt_cache_hit_tokens': True}, (None, 'invalid', 'prompt_cache_hit_tokens')),
            ({'prompt_cache_hit_tokens': 101}, (None, 'invalid', 'prompt_cache_hit_tokens')),
        ]
        for usage, expected in cases:
            with self.subTest(usage=usage):
                result = parse_cache_usage(usage, 100)
                self.assertEqual((result.tokens, result.status, result.field), expected)

        gemini = parse_cache_usage({}, 100, {'usageMetadata': {'cachedContentTokenCount': 40}})
        self.assertEqual((gemini.tokens, gemini.status, gemini.field),
                         (40, 'reported', 'usageMetadata.cachedContentTokenCount'))
        gemini_sdk = parse_cache_usage({}, 100, SimpleNamespace(
            usage_metadata=SimpleNamespace(cached_content_token_count=40)))
        self.assertEqual((gemini_sdk.tokens, gemini_sdk.status, gemini_sdk.field),
                         (40, 'reported', 'usage_metadata.cached_content_token_count'))
        usage = parse_cache_usage({'cache_read_input_tokens': 40, 'cache_creation_input_tokens': 15,
                                   'completion_tokens_details': {'reasoning_tokens': 10}}, 100)
        request_id, _ = self.budget.reserve(self.cfg)
        self.budget.settle_response(request_id, self.cfg, ('ok', 100, 20, usage))
        row = self.store.read('costs.jsonl')[-1]
        self.assertEqual((row['cache_creation_input_tokens'], row['reasoning_tokens']), (15, 10))
        self.assertEqual(Decimal(row['amount']), self.budget.usage_amount(self.cfg.provider, 100, 20, 40))
        conflicted = parse_cache_usage(
            {'prompt_cache_hit_tokens': 40, 'cache_read_input_tokens': 30}, 100)
        request_id, _ = self.budget.reserve(self.cfg)
        self.budget.settle(request_id, self.cfg, 100, 20, conflicted)
        row = self.store.read('costs.jsonl')[-1]
        self.assertEqual(row['cache_status'], 'conflicting')
        self.assertIs(row['cache_reported'], False)
        self.assertEqual(row['cached_tokens'], 0)
        self.assertEqual(row['amount'], str((100 * 2 + 20 * 8) / 1_000_000))

    def test_cache_display_includes_all_direct_model_categories(self):
        for category in ('chat', 'autonomy', 'glance', 'delegate'):
            request_id, _ = self.budget.reserve(self.cfg, category=category)
            self.budget.settle(request_id, self.cfg, 100, 20, 50, category=category)

        text = self.budget.cost_lines()[1]
        self.assertIn('50%', text)
        self.assertIn('200 / 已报告输入 400 tokens', text)
        self.assertIn('聊天、自主、瞄一眼和委派', text)


if __name__ == '__main__':
    unittest.main()
