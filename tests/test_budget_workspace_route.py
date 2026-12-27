import json
from urllib.parse import urlparse
"""Budget summary uses the running budget and does not write the ledger."""
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from veil.core.veil_agent import ActivityState, Budget, Store
from veil.server.local_http import LocalRequestHandler


class BudgetWorkspaceRouteTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = Store(Path(folder.name) / 'data')
        self.budget = Budget(store, daily=Decimal('10'), monthly=Decimal('25'),
                             clock=lambda: '2026-11-25T14:00:00+08:00')
        for row in (
            {'type': 'reserve', 'id': 'fixture-settled', 'category': 'autonomy', 'amount': '2',
             'character': 'fixture', 'model': 'fictional-model', 'period': self.budget.clock()},
            {'type': 'settle', 'id': 'fixture-settled', 'amount': '1.25'},
            {'type': 'reserve', 'id': 'fixture-pending', 'category': 'glance', 'amount': '0.5',
             'character': 'fixture', 'model': 'fictional-model', 'period': '2026-11-24T14:00:00+08:00'},
        ):
            store.append('costs.jsonl', row)
        self.hub = SimpleNamespace(
            activity=ActivityState(store.root / 'fixture' / 'resident-state.json'),
            chat=SimpleNamespace(budget=self.budget, cfg=SimpleNamespace(
                id='fixture', models=None, autonomy={'daily_budget_cny': Decimal('2'), 'daily_max_runs': 12, 'run_budget_cny': Decimal('0.25'),
                                                   'max_tool_steps': 60}, tools={}, glance=None)))
        self.request = LocalRequestHandler.__new__(LocalRequestHandler)
        self.request.server = SimpleNamespace(hub=self.hub, token='fictional-token', gateway_token=None, server_address=('127.0.0.1', 65000))
        self.request.headers = {'Host': '127.0.0.1:65000', 'X-Token': 'fictional-token'}

        self.request.path = '/api/budget/summary'

    def _summary(self):
        response = self.request._get_budget_summary(urlparse(self.request.path))
        self.assertEqual(200, response.status_code)
        return json.loads(response.body)

    def test_summary_reports_real_consumer_totals_without_writing(self):
        path = self.budget.store.root / 'costs.jsonl'
        before = path.read_bytes()
        data = self._summary()
        self.assertEqual({'spent_cny': '1.25', 'limit_cny': '10', 'base_limit_cny': '10',
                          'remaining_cny': '8.25'}, data['daily'])
        self.assertEqual({'spent_cny': '1.25', 'limit_cny': '25', 'base_limit_cny': '25',
                          'remaining_cny': '23.25'}, data['monthly'])
        self.assertEqual('0.5', data['pending_cny'])
        self.assertFalse(data['ledger_unverified'])
        self.assertIn('fictional-model', data['model_summary'])
        self.assertTrue(any(row['model'] == 'fictional-model' for row in data['breakdown']))
        categories = {row['id']: row for row in data['categories']}
        self.assertEqual('0.5', categories['glance']['pending_cny'])
        self.assertEqual('1.25', categories['autonomy']['spent_cny'])
        self.assertEqual(before, path.read_bytes())

    def test_summary_projects_one_day_and_ledger_across_midnight(self):
        self.budget.clock = Mock(side_effect=['2026-11-25T23:59:59+08:00',
                                               '2026-11-26T00:00:00+08:00'])
        data = self._summary()
        self.assertEqual('2026-11-25', data['day'])
        self.assertEqual('1.25', data['daily']['spent_cny'])
        self.assertEqual('0.75', data['autonomy_limits']['remaining_cny'])

    def test_summary_keeps_base_and_effective_caps_from_one_snapshot(self):
        from unittest.mock import patch

        def settings_changed_after_ledger_read(*args, **kwargs):
            self.budget.daily = Decimal('8')
            return {'available': False}

        with patch('veil.brain.brain_p4_api.consolidation_status', settings_changed_after_ledger_read):
            self.assertEqual('10', self._summary()['daily']['base_limit_cny'])
        self.assertEqual(Decimal('8'), self.budget.daily)

    def test_daily_categories_count_each_request_once_including_older_holds(self):
        store = self.budget.store
        for key, category, amount in [('chat', 'chat', '1.25'), ('image', 'image_gen', '0.50'),
                                      ('wake', 'autonomy', '0.10')]:
            store.append('costs.jsonl', dict(type='reserve', id=key, category=category, amount=amount,
                                             character='fixture', model='fake', period=self.budget.clock(),
                                             module_category='image_gen' if key == 'wake' else category))
            store.append('costs.jsonl', dict(type='settle', id=key, amount=amount))
        data = self._summary()
        rows = {r['id']: r for r in data['categories']}
        self.assertEqual(Decimal(rows['chat']['spent_cny']), Decimal('1.25'))
        self.assertEqual(Decimal(rows['image_gen']['spent_cny']), Decimal('0.50'))
        self.assertEqual(sum(Decimal(r['spent_cny']) for r in rows.values()), Decimal(data['daily']['spent_cny']))
        self.assertEqual(sum(Decimal(r['pending_cny']) for r in rows.values()), Decimal(data['pending_cny']))

    def test_summary_includes_module_model_token_breakdown_with_cache_and_estimate_truth(self):
        store = self.budget.store
        day = self.budget.clock()
        for row in (
            {'type': 'reserve', 'id': 'chat-1', 'category': 'chat', 'amount': '0.5',
             'character': 'fixture', 'model': 'model-a', 'period': day},
            {'type': 'settle', 'id': 'chat-1', 'amount': '0.12',
             'prompt_tokens': 1000, 'completion_tokens': 200, 'cached_tokens': 600,
             'cache_reported': True, 'cache_status': 'reported'},
            {'type': 'reserve', 'id': 'chat-2', 'category': 'chat', 'amount': '0.5',
             'character': 'fixture', 'model': 'model-a', 'period': day},
            {'type': 'settle', 'id': 'chat-2', 'amount': '0.08',
             'prompt_tokens': 500, 'completion_tokens': 100, 'cached_tokens': 0,
             'cache_reported': False, 'cache_status': 'unreported'},
            {'type': 'reserve', 'id': 'emb-1', 'category': 'experience_memory', 'amount': '0.02',
             'character': 'fixture', 'model': 'text-emb', 'period': day,
             'accounting': 'embedding-estimate', 'estimated_tokens': 2500},
            {'type': 'settle', 'id': 'emb-1', 'amount': '0.02', 'accounting': 'embedding-estimate',
             'usage_tokens': 2400},
            {'type': 'reserve', 'id': 'zero-exp', 'category': 'chat', 'amount': '0.00000000',
             'character': 'fixture', 'model': 'model-z', 'period': day},
            {'type': 'settle', 'id': 'zero-exp', 'amount': '0.00000000',
             'prompt_tokens': 10, 'completion_tokens': 0, 'cached_tokens': 0},
        ):
            store.append('costs.jsonl', row)

        data = self._summary()
        rows = {(r['date'], r['category'], r['model']): r for r in data['breakdown']}
        chat_row = rows[(day[:10], 'chat', 'model-a')]
        self.assertEqual(2, chat_row['calls'])
        self.assertEqual('0.20', chat_row['spent_cny'])
        self.assertEqual(1500, chat_row['prompt_tokens'])
        self.assertEqual(300, chat_row['completion_tokens'])
        self.assertEqual(600, chat_row['cached_tokens'])
        self.assertEqual(1000, chat_row['cache_reported_input_tokens'])
        self.assertEqual(1, chat_row['cache_reported_calls'])
        self.assertEqual(1, chat_row['cache_unknown_calls'])

        emb_row = rows[(day[:10], 'experience_memory', 'text-emb')]
        self.assertEqual(1, emb_row['estimated_calls'])
        self.assertEqual(2400, emb_row['estimated_tokens'])
        zero_row = rows[(day[:10], 'chat', 'model-z')]
        self.assertEqual(('0', '0'), (zero_row['spent_cny'], zero_row['pending_cny']))

    def test_route_holds_survive_midnight_until_settled(self):
        cfg = SimpleNamespace(id='fixture', provider_name='test', provider={
            'model': 'night', 'base_url': 'https://fixture.invalid/v1', 'api_key_env': 'FAKE',
            'cny_per_call': Decimal('1.25')})
        hold = self.budget.reserve(cfg)
        self.budget.mark_dispatched(hold[0])
        self.budget.clock = lambda: '2026-11-26T00:00:01+08:00'
        route = next(key for key in self.budget.spend_by_route() if key[1] == 'night')
        row = next(r for r in self._summary()['breakdown'] if r['model'] == 'night')
        self.assertEqual(self.budget.spend_by_route()[route][2], Decimal(row['pending_cny']))
        self.budget.settle_estimate(hold)
        self.assertNotIn(route, self.budget.spend_by_route())
        self.assertEqual(self._summary()['daily']['spent_cny'], '0')

    def test_breakdown_and_inspect_use_the_same_route_for_each_protocol(self):
        for protocol, amount in [('openai', '0.50'), ('gemini_native', '0.20')]:
            provider = dict(model='same', base_url='https://fixture.invalid/v1', api_key_env='FAKE_KEY',
                            protocol=protocol, cny_per_call=Decimal(amount))
            cfg = SimpleNamespace(id='fixture', provider=provider, provider_name='same')
            hold = self.budget.reserve(cfg)
            self.budget.mark_dispatched(hold[0])
            self.budget.settle_estimate(hold)
        rows = {r['cache_route']: Decimal(r['spent_cny']) for r in self._summary()['breakdown'] if r['model'] == 'same'}
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows, {k[:12]: v[0] for (k, model), v in self.budget.spend_by_route().items() if model == 'same'})

    def test_cache_breakdown_separates_same_model_routes_and_excludes_unreliable_totals(self):
        store = self.budget.store
        day = self.budget.clock()
        for key, route, prompt, hits, usage in (
            ('a1', 'a', 1000, 600, 'reported'),
            ('a2', 'a', 2000, 1900, 'unreliable_underreported'),
            ('b1', 'b', 500, 0, 'reported'),
        ):
            store.append('costs.jsonl', {
                'type': 'reserve', 'id': key, 'category': 'chat', 'amount': '0.5',
                'character': 'fixture', 'model': 'same-model', 'period': day, 'provider_key': route * 64,
            })
            store.append('costs.jsonl', {
                'type': 'settle', 'id': key, 'amount': '0.1', 'prompt_tokens': prompt, 'completion_tokens': 20,
                'cached_tokens': hits, 'cache_reported': True, 'usage_status': usage,
            })
        data = self._summary()
        rows = {row['cache_route']: row for row in data['breakdown']}
        a, b = rows['a' * 12], rows['b' * 12]
        self.assertEqual((a['prompt_tokens'], a['cache_reported_input_tokens'], a['cached_tokens'],
                          a['cache_unknown_calls'], a['spent_cny']), (3000, 1000, 600, 1, '0.2'))
        self.assertEqual((b['cache_reported_input_tokens'], b['cached_tokens'],
                          b['cache_unknown_calls']), (500, 0, 0))
        self.assertNotIn('provider_key', a)
        self.assertNotIn('cancelled_calls', a)
        self.assertIn('40%', self.budget.cost_lines()[1])
        self.assertIn('600 / 已报告输入 1500 tokens', self.budget.cost_lines()[1])

    def test_summary_marks_active_wake_until_its_allocation_has_settled(self):
        self.hub.autonomy = SimpleNamespace()
        for active in (True, False):
            self.hub.autonomy.active = active
            self.assertIs(self._summary()['autonomy_limits']['wake_active'], active)

    def test_denies_unauthenticated_and_query_override(self):
        self.request.path += '?role=another'
        response = self.request._get_budget_summary(urlparse(self.request.path))
        self.assertEqual(400, response.status_code)
        from starlette.applications import Starlette
        from starlette.testclient import TestClient
        app = Starlette(routes=type(self.request).routes(self.request.server))
        with TestClient(app, base_url='http://127.0.0.1:65000') as client:
            self.assertEqual(403, client.get(self.request.path).status_code)

    def test_live_settings_preserve_total_caps_and_pending_reservations(self):
        from veil.core.veil_agent import BudgetExceeded
        self.hub.activity.bind(self.hub.chat)
        self.hub.activity.set_budget_limits({'autonomy': '100'})
        for daily, monthly, reason in (('2', '25', '全程序日额度'), ('10', '2', '全程序月额度')):
            self.budget.daily, self.budget.monthly = Decimal(daily), Decimal(monthly)
            before = self.budget.store.read('costs.jsonl')
            with self.budget.autonomous('fixture'):
                with self.assertRaisesRegex(BudgetExceeded, reason):
                    self.budget.reserve_amount('fixture', 'fake-model', '0.5', 'fixture')
            self.assertEqual(before, self.budget.store.read('costs.jsonl'))
        self.budget.daily, self.budget.monthly = Decimal(10), Decimal(25)
        self.hub.activity.set_budget_limits({'autonomy': '1.5'})
        with self.budget.autonomous('fixture'):
            with self.assertRaisesRegex(BudgetExceeded, '自主活动'):
                self.budget.reserve_amount('fixture', 'fake-model', '0.5', 'fixture')

    def test_summary_preserves_null_when_consolidation_budget_unavailable(self):
        from unittest.mock import patch

        fake_cons = {
            'available': True,
            'settings': {'enabled': True, 'daily_budget_cny': 1.5, 'interval_hours': 24, 'max_runs_per_day': 2},
            'settings_revision': 4,
            'budget': {'daily_cap_cny': '1.5', 'spent_cny': None, 'pending_cny': None, 'remaining_cny': None, 'unavailable': True},
            'effective': {'code': 'budget_unavailable', 'status_text': '今日费用账本暂不可读', 'runs_today': 0},
            'totals': {'cognition_written': 0, 'cognition_revised': 0},
        }
        self.hub.chat.experience = Mock()
        self.hub.chat.experience.status.return_value = {'daily_budget_cny': '0.75'}
        with patch('veil.brain.brain_p4_api.consolidation_status', return_value=fake_cons):
            data = self._summary()
        caps = {row['id']: row['limit_cny'] for row in data['categories']}
        self.assertEqual(caps['experience_memory'], '0.75')
        self.assertEqual(caps['cognitive_consolidation'], '1.5')
        cons = data['cognitive_consolidation']
        self.assertIsNone(cons['spent_cny'])
        self.assertIsNone(cons['pending_cny'])
        self.assertIsNone(cons['remaining_cny'])
        self.assertTrue(cons['budget_unavailable'])
        self.assertEqual(cons['effective_code'], 'budget_unavailable')
