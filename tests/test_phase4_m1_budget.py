"""Phase 4 M1 regression tests: request-sized budget reservation, three-state settlement, and consolidation recovery."""

import tempfile
import unittest
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from veil.brain.cognitive_consolidation import CognitiveConsolidator
from veil.brain.event_memory import EventMemory
from veil.brain.experience_memory import ExperienceMemory
from veil.brain.recall.recall_judge import RecallJudge
from veil.core.agent_types import RequestFailed
from veil.core.veil_agent import Budget, BudgetExceeded, RequestNotSent, Store
from veil.life.calendar_agreements import CalendarAgreements


@dataclass
class _Cfg:
    id: str
    name: str
    provider: dict
    max_output_tokens: int
    persona_path: Path
    memory_dir: Path
    memory: dict


def _make_cfg(root: Path, *, max_input_tokens: int = 128_000, max_output_tokens: int = 1024):
    return _Cfg(
        id='peter',
        name='Peter',
        provider={
            'model': 'deepseek-chat',
            'max_input_tokens': max_input_tokens,
            'input_cny_per_million': Decimal('2'),
            'cached_input_cny_per_million': Decimal('0.2'),
            'output_cny_per_million': Decimal('8'),
        },
        max_output_tokens=max_output_tokens,
        persona_path=root / 'persona.md',
        memory_dir=root / 'memory',
        memory={},
    )


class Phase4M1BudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir(parents=True, exist_ok=True)
        (self.root / 'persona.md').write_text('Test persona.', encoding='utf-8')
        (self.root / 'memory').mkdir(parents=True, exist_ok=True)
        self.now = '2026-12-03T23:40:00+08:00'
        self.store = Store(self.data)
        self.budget = Budget(self.store, clock=lambda: self.now)
        self.cfg = _make_cfg(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_reservation_uses_one_period_even_if_clock_changes(self):
        for explicit_amount in (False, True):
            with self.subTest(explicit_amount=explicit_amount):
                before, after = '2026-12-31T23:59:59+08:00', '2027-01-01T00:00:00+08:00'
                stamps = iter((before, after))
                self.budget.clock = lambda: next(stamps)
                if explicit_amount:
                    request, _ = self.budget.reserve_amount('peter', 'fixture', '0.001', 'test')
                else:
                    request, _ = self.budget.reserve(self.cfg, estimated_input_tokens=10,
                                                     category='test', category_daily='1')
                row = next(row for row in self.store.read_incremental('costs.jsonl') if row['id'] == request)
                self.assertEqual(row['period'], before)
                self.assertEqual(next(stamps), after)
                self.budget.release_not_sent(request)

    def test_reserve_scales_with_actual_messages_not_context_window(self):
        small_msgs = [{'role': 'system', 'content': 'hi'}, {'role': 'user', 'content': 'hello'}]
        req_small, amt_small = self.budget.reserve(self.cfg, messages=small_msgs)
        self.budget.release_not_sent(req_small)

        req_full, amt_full = self.budget.reserve(self.cfg)
        self.budget.release_not_sent(req_full)

        # Window-based reserve is 128k * 2/1M + 1024 * 8/1M = 0.256 + 0.008192 = 0.264192
        self.assertGreater(amt_full, Decimal('0.25'))
        # Small message reserve is dominated by max_output_tokens (0.008192) + tiny input (< 0.001)
        self.assertLess(amt_small, Decimal('0.01'))
        # Not-sent reservations release to zero
        day, _, pending = self.budget.totals()
        self.assertEqual((day, pending), (Decimal('0'), Decimal('0')))

    def test_experience_memory_distinguishes_not_sent_failed_and_actual_usage(self):
        messages = [{'role': 'user', 'content': '今天天气真好，我们去散步了。'}]

        exp_settings = {'enabled': True, 'daily_budget_cny': Decimal('1')}

        # 1. Not sent -> ¥0
        def raise_not_sent(*_a, **_kw):
            raise RequestNotSent('missing key')

        exp_not_sent = ExperienceMemory(self.cfg, self.store, self.budget, raise_not_sent,
                                        'peter/chat.jsonl', None, exp_settings)
        with self.assertRaises(RequestNotSent):
            exp_not_sent._request(messages, {})
        day_after_not_sent, _, pending = self.budget.totals()
        self.assertEqual((day_after_not_sent, pending), (Decimal('0'), Decimal('0')))

        # 2. Dispatched but failed -> settled at realistic reserved upper bound
        def raise_timeout(*_a, **_kw):
            raise TimeoutError('upstream timeout')

        exp_failed = ExperienceMemory(self.cfg, self.store, self.budget, raise_timeout,
                                      'peter/chat.jsonl', None, exp_settings)
        with self.assertRaises(RequestFailed):
            exp_failed._request(messages, {})
        day_after_fail, _, pending = self.budget.totals()
        self.assertGreater(day_after_fail, Decimal('0'))
        self.assertLess(day_after_fail, Decimal('0.1'))
        self.assertEqual(pending, Decimal('0'))

        # 3. Actual usage -> settled at actual token cost
        def ok_model(*_a, **_kw):
            return ('{"entries": []}', 50, 20, 0, 'stop')

        exp_ok = ExperienceMemory(self.cfg, self.store, self.budget, ok_model,
                                  'peter/chat.jsonl', None, exp_settings)
        exp_ok._request(messages, {})
        day_after_ok, _, pending = self.budget.totals()
        self.assertEqual(pending, Decimal('0'))
        expected_ok_cost = (Decimal(50) * Decimal('2') + Decimal(20) * Decimal('8')) / Decimal(1_000_000)
        self.assertEqual(day_after_ok, day_after_fail + expected_ok_cost)

    def test_recall_judge_and_event_memory_release_not_sent(self):
        class FakeMemory:
            def __init__(self, budget, cfg, store):
                self.budget = budget
                self.cfg = cfg
                self.store = store

        mem = FakeMemory(self.budget, self.cfg, self.store)
        judge = RecallJudge(self.cfg, lambda *_a, **_kw: (_ for _ in ()).throw(RequestNotSent('no key')),
                            {'timeout_seconds': 5.0}, store=self.store, budget=self.budget, embedder=None)
        with self.assertRaises(RequestNotSent):
            judge._ask([{'role': 'user', 'content': 'hi'}])

        ev = EventMemory(mem, self.store,
                         lambda *_a, **_kw: (_ for _ in ()).throw(RequestNotSent('no key')))
        out, finish = ev.story._call_story_model([{'role': 'user', 'content': 'story'}], 400)
        self.assertEqual((out, finish), ('', None))

        day, _, pending = self.budget.totals()
        self.assertEqual((day, pending), (Decimal('0'), Decimal('0')))

    def test_calendar_agreements_releases_not_sent(self):
        class FakeChat:
            def __init__(self, cfg, store, budget):
                self.cfg = cfg
                self.store = store
                self.budget = budget
                self.path = 'peter/chat.jsonl'
                self.life_records = type('LR', (), {'read': lambda _s: [], 'auto_record_enabled': lambda _s: True})()

            def model(self, *_a, **_kw):
                raise RequestNotSent('no key')

        chat = FakeChat(self.cfg, self.store, self.budget)
        cal = CalendarAgreements(chat, lambda *_a: None)
        cal._process('hi', 'hello', [])
        self.assertEqual(self.store.read('peter/calendar-agreements.jsonl')[-1]['error'], 'RequestNotSent')
        day, _, pending = self.budget.totals()
        self.assertEqual((day, pending), (Decimal('0'), Decimal('0')))

    def test_old_dream_cap_does_not_override_shared_budget(self):
        cons = CognitiveConsolidator(self.cfg, self.store, self.budget, None)
        self.store.replace(f'{self.cfg.id}/cognitive-consolidation.json', {'enabled': True, 'daily_budget_cny': 0.25, '_revision': 2})
        self.assertEqual(cons.settings(), {'enabled': True, 'interval_hours': 24})
        self.assertEqual(Decimal(cons.status()['budget']['remaining_cny']), min(self.budget.headroom()))
        self.store.replace(f'{self.cfg.id}/cognitive-consolidation.json', {'enabled': True, 'daily_budget_cny': 0})
        cons.select_batch = self.dream_batch
        cons.model = lambda *a, **kw: ('{"cognition_updates":[]}', 50, 20, 0, 'stop')
        cons._now = self.budget.clock
        self.assertEqual(cons.tick()['reason'], 'disabled')
        self.assertEqual(self.budget.totals(), (0, 0, 0))
        cons.update_settings({'interval_hours': 48})
        self.assertFalse(cons.settings()['enabled'])
        cons.update_settings({'enabled': True})
        self.assertTrue(cons.tick()['ok'])

    @staticmethod
    def dream_batch(*_args, **_kwargs):
        return {
            'batch_key': 'b1',
            'new_count': 1,
            'new_memories': [{
                'id': 'm1', 'fingerprint': 'fp1', 'kind': 'fact', 'title': 'Tea',
                'created': '2026-12-03T11:00:00+08:00', 'importance': 3, 'pinned': False,
                'deliveries': 0, 'distinct_days': 1, 'event_story': '', 'body': 'Lan likes tea.',
                'why_remembered': '', 'meaning': '', 'event_id': '', 'stage_count': 0, 'chat_refs': [],
            }],
            'anchor_memories': [],
            'autonomy_items': [],
            'existing_cognition': {'identity': '', 'facts': '', 'relationship': '', 'relationship_items': [],
                                   'ongoing_items': [], 'growth': ''},
            'existing_experiences': [],
            'autonomy_audit_stats': {},
        }

    def test_consolidation_budget_exhausted_backs_off_and_recovers_when_raised(self):
        model = lambda *_a, **_kw: ('{"cognition_updates": []}', 50, 20, 0, 'stop')
        cons = CognitiveConsolidator(self.cfg, self.store, self.budget, model, now_fn=lambda: self.now)
        cons.update_settings({'enabled': True})
        self.budget.daily = Decimal('0.001')

        # Seed a pending memory batch directly via select_batch stub
        cons.select_batch = self.dream_batch

        # 1. First run fails with budget_exhausted (0.001 < output reserve ~0.016)
        res1 = cons.run_once(trigger='scheduled', force=False)
        self.assertFalse(res1['ok'])
        self.assertEqual(res1['status'], 'budget_exhausted')

        state = cons._load_state()
        self.assertEqual(state['consecutive_failures'], 0)
        self.assertTrue(bool(state['cooldown_until']))

        # 2. Immediate retry does NOT spin (blocked by backoff)
        res2 = cons.run_once(trigger='scheduled', force=False)
        self.assertEqual(res2['status'], 'skipped')
        self.assertEqual(res2['reason'], 'failure_backoff')

        # 3. Raising the shared limit clears backoff and recovers immediately
        self.budget.daily = Decimal('1')
        res3 = cons.run_once(trigger='scheduled', force=False)
        self.assertTrue(res3['ok'])
        self.assertEqual(res3['status'], 'completed')

    def test_reserve_blocks_oversized_steered_or_retried_payload(self):
        small_msgs = [{'role': 'user', 'content': 'hi'}]
        large_msgs = [{'role': 'user', 'content': 'x' * 40_000}]
        small_amt = self.budget.estimate_reserve_amount(self.cfg, messages=small_msgs)
        self.budget.daily = small_amt + Decimal('0.0005')
        req_id, _ = self.budget.reserve(self.cfg, messages=small_msgs)
        with self.assertRaises(BudgetExceeded):
            self.budget.reserve(self.cfg, hold=req_id, messages=large_msgs)
        day, _, pending = self.budget.totals()
        self.assertEqual((day, pending), (Decimal('0'), Decimal('0')))

    def test_dream_rejected_payload_uses_the_settlement_in_its_receipt(self):
        from veil.core.model_client import ProviderHTTPError

        def rejected(*args, **kwargs):
            raise ProviderHTTPError(422, 'Failed to deserialize the JSON body into the target type: fixture')

        self.cfg.provider.update(base_url='https://api.deepseek.com/v1', model='deepseek-test')
        dream = CognitiveConsolidator(self.cfg, self.store, self.budget, rejected, now_fn=lambda: self.now)
        dream.update_settings({'enabled': True, 'daily_budget_cny': 1, 'min_new_items': 1})
        dream.select_batch = self.dream_batch
        result = dream.run_once(trigger='scheduled')
        self.assertFalse(result['ok'])
        self.assertEqual(result['cost_cny'], 0)
        self.assertEqual(dream.recent_runs()[0]['cost_cny'], 0)
        self.assertEqual(self.budget.totals(), (0, 0, 0))

    def test_consolidation_provider_error_includes_redacted_root_cause(self):
        def boom(*_a, **_kw):
            raise RuntimeError('upstream 502 with sk-secretkey1234567890abcdef')

        cons = CognitiveConsolidator(self.cfg, self.store, self.budget, boom, now_fn=lambda: self.now)
        cons.update_settings({'enabled': True, 'daily_budget_cny': 1.0, 'min_new_items': 1})
        cons.select_batch = self.dream_batch
        res = cons.run_once(trigger='scheduled', force=False)
        self.assertFalse(res['ok'])
        self.assertIn('provider_error: RuntimeError:', res['reason'])
        self.assertIn('[已隐藏]', res['reason'])
        self.assertNotIn('sk-secretkey1234567890abcdef', res['reason'])


if __name__ == '__main__':
    unittest.main()
