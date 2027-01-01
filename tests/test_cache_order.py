import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.timeline_support import timeline_payload
from veil import prompts
from veil.core.facts import parse_cache_usage
from veil.core.veil_agent import Budget, Character, Chat, Store
from veil.prompts.store import PromptStore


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
        earlier = second[len(prefix):len(prefix) + 3]
        self.assertEqual([row['role'] for row in earlier], ['user', 'system', 'assistant'])
        self.assertEqual(timeline_payload(earlier[0]['content']), 'one')
        self.assertTrue(earlier[1]['content'].startswith('History clock (next assistant message):'))
        self.assertEqual(earlier[2]['content'], 'reply')
        # Time and ledger sit right before the user's message, not in the prefix.
        for message in second[:-2]:
            self.assertNotIn('Local time', message['content'])
            self.assertNotIn('ledger', message['content'])
        self.assertIn('Local time: 2026-10-19T09:05', second[-2]['content'])
        self.assertEqual(second[-1]['role'], 'user')
        self.assertEqual(timeline_payload(second[-1]['content']), 'two')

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

    def test_peter_config_keeps_80_rounds(self):
        import tomllib
        from pathlib import Path
        cfg = tomllib.loads((Path(__file__).resolve().parents[1] / 'characters/peter/character.toml')
                            .read_text(encoding='utf-8'))
        self.assertEqual(cfg['history_rounds'], 80)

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


if __name__ == '__main__':
    unittest.main()
