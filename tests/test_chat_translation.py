import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import httpx

from tests.chat_fixture import write_character
from veil.core.budget import Budget
from veil.core.model_client import SubscriptionLimit, make_model
from veil.core.model_settings import PLAN_PROTOCOL, PLAN_URL
from veil.server.chat_translation import translate_bubble
from veil.system.ledger_recovery import Store


class BubbleTranslationTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.cfg = write_character(self.root)
        (self.root / '.env').write_text('FAKE_KEY=synthetic\nVEIL_TRANSLATION_SILICONFLOW_KEY=old-key\n')
        self.budget = Budget(Store(self.root / 'data'))
        clients, self.model = make_model(self.root, self.cfg)
        self.enterContext(clients)
        self.chat = SimpleNamespace(cfg=self.cfg, budget=self.budget, model=self.model)
        self.requests = []
        self.output = '早上好。'
        self.status, self.finish = 200, 'stop'
        self.enterContext(patch('veil.core.model_client.connection_pool', side_effect=lambda *_: httpx.Client(
            transport=httpx.MockTransport(self.respond))))

    def respond(self, req):
        self.requests.append(json.loads(req.content))
        return httpx.Response(self.status, json={'id': 'fixture', 'object': 'chat.completion', 'created': 0,
            'model': self.requests[-1]['model'], 'choices': [{'index': 0, 'finish_reason': self.finish,
                'message': {'role': 'assistant', 'content': self.output}}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 20, 'total_tokens': 120}})

    def translate(self, text):
        return translate_bubble(text, self.chat)

    def select_paid(self):
        self.cfg.models.use('translation', 'builtin:fake')

    def add_model(self, *, plan=False, protocol=None):
        endpoint = {'name': 'Quota', 'base_url': PLAN_URL, 'auth': PLAN_PROTOCOL} if plan else {
            'name': 'Quota', 'base_url': 'https://quota.invalid/v1', 'key': 'synthetic-quota'}
        view = self.cfg.models.save({'endpoints': [endpoint], 'models': []})
        view = self.cfg.models.save({'endpoints': view['endpoints'], 'models': [
            {'endpoint': view['endpoints'][0]['id'], 'model': 'quota-model', 'billing': 'subscription',
             **({'protocol': protocol} if protocol else {}),
             'max_input_tokens': 6000}]})
        return next(m['id'] for m in view['models'] if not m['builtin'])

    def test_requires_explicit_selection_even_with_legacy_key(self):
        self.assertEqual(self.translate('Good morning.')[0], 503)
        self.assertEqual(self.translate('晚安。'), (200, {'translation': ''}))
        self.assertEqual(self.translate('https://example.net'), (200, {'translation': ''}))
        self.assertEqual(self.requests, [])

    def test_long_bubble_uses_one_budgeted_request(self):
        self.select_paid()
        text = 'word ' * 700
        self.assertEqual(self.translate(text)[0], 200)
        request, = self.requests
        self.assertTrue(request['messages'][-1]['content'].endswith(text))

    def test_sends_only_bubble_and_caches_success_by_selected_model(self):
        self.select_paid()
        source = 'Good morning. Open `go-ios`.'
        self.output = '早上好。打开 `go-ios`。'
        result = (200, {'translation': self.output})
        self.assertEqual(self.translate(source), result)
        self.assertEqual(self.translate(source), result)
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual(request['model'], 'fake-model')
        self.assertEqual(len(request['messages']), 1)
        self.assertNotIn('tools', request)
        self.assertTrue(request['messages'][0]['content'].endswith('\n\n' + source))
        self.assertIn('Copy links and code exactly', request['messages'][0]['content'])
        self.assertEqual(self.budget.store.read('costs.jsonl')[0]['category'], 'translation')
        self.assertGreater(Decimal(self.budget.store.read('costs.jsonl')[-1]['amount']), 0)
        self.assertEqual(self.budget.store.read('test/chat.jsonl'), [])
        quota = self.add_model()
        self.cfg.models.use('translation', quota)
        self.output = '晨安。打开 `go-ios`。'
        self.assertEqual(self.translate(source), (200, {'translation': self.output}))
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[-1]['model'], 'quota-model')
        self.assertEqual(Decimal(self.budget.store.read('costs.jsonl')[-1]['amount']), 0)
        self.cfg.models.save({'endpoints': [], 'models': []})
        self.assertIsNone(self.cfg.models.primary_id('translation'))
        self.assertEqual(self.translate(source)[0], 503)
        self.assertEqual(len(self.requests), 2)

    def test_rotated_key_does_not_reuse_old_route_cache(self):
        self.select_paid()
        self.assertEqual(self.translate('Good morning.'), (200, {'translation': self.output}))
        (self.root / '.env').write_text('FAKE_KEY=new-synthetic\n')
        self.output = '晨安。'
        self.assertEqual(self.translate('Good morning.'), (200, {'translation': self.output}))
        (self.root / '.env').write_text('')
        self.assertEqual(self.translate('Good morning.')[0], 503)
        self.assertEqual(len(self.requests), 2)

    def test_stylized_prose_literal_preservation_and_truncation(self):
        self.select_paid()
        source = '\U0001d470 \U0001d48e\U0001d48a\U0001d494\U0001d494 you. See https://example.net. Code: `go-ios`'
        self.output = '我想你。'
        self.assertEqual(self.translate(source)[0], 502)
        self.output = '我想你。参见 https://example.net。命令：`go-ios`'
        self.finish = 'length'
        self.assertEqual(self.translate(source)[0], 502)
        self.finish = 'stop'
        self.assertEqual(self.translate(source), (200, {'translation': self.output}))
        self.assertTrue(self.requests[-1]['messages'][0]['content'].endswith('I miss you. See https://example.net. Code: `go-ios`'))
        self.assertEqual(len(self.requests), 3)

    def test_failures_never_dispatch_another_route_and_do_not_cache(self):
        self.select_paid()
        self.add_model()
        for status in (429, 402, 401, 403):
            self.status = status
            code, response = self.translate('Try next week.')
            self.assertEqual(code, status)
            self.assertIn('翻译', response['error'])
        self.assertEqual(len(self.requests), 4)
        self.assertEqual({r['model'] for r in self.requests}, {'fake-model'})

    def test_native_translation_timeout_reports_failure_without_switching_or_retry(self):
        self.cfg.models.use('translation', self.add_model(protocol='gemini_native'))
        self.respond = Mock(side_effect=httpx.ReadTimeout('synthetic'))
        status, response = self.translate('A slow bubble.')
        self.assertEqual(status, 504)
        self.assertIn('超时', response['error'])
        self.respond.assert_called_once()

    def test_paid_model_respects_money_budget_and_subscription_does_not(self):
        self.select_paid()
        self.budget.daily = self.budget.monthly = Decimal(0)
        self.assertEqual(self.translate('Good morning.')[0], 429)
        self.assertEqual(self.requests, [])
        quota = self.add_model()
        self.cfg.models.use('translation', quota)
        self.assertEqual(self.translate('Good morning.'), (200, {'translation': self.output}))
        self.assertEqual(Decimal(self.budget.store.read('costs.jsonl')[-1]['amount']), 0)

    def test_official_subscription_uses_existing_transport_and_zero_rmb(self):
        with patch('veil.core.chatgpt_plan.connected', return_value=True):
            self.cfg.models.use('translation', self.add_model(plan=True))
        self.budget.daily = self.budget.monthly = Decimal(0)
        with patch('veil.core.chatgpt_plan.access_token', return_value='fixture'), \
             patch('veil.core.model_client._call_responses', return_value=('晚安。', 100, 20, 0, 'stop')) as call:
            self.assertEqual(self.translate('Goodnight!'), (200, {'translation': '晚安。'}))
            self.assertEqual(call.call_args.args[1], 'quota-model')
            self.assertEqual(len(call.call_args.args[2]), 1)
            self.assertIsNone(call.call_args.args[3])
            call.side_effect = SubscriptionLimit()
            self.assertEqual(self.translate('Second bubble.')[0], 429)
        self.assertEqual(self.requests, [])
        self.assertEqual({Decimal(r['amount']) for r in self.budget.store.read('costs.jsonl') if 'amount' in r}, {Decimal(0)})

    def test_all_subscription_translation_routes_preserve_cash_grants_when_budget_is_exhausted(self):
        for kind in ('builtin', 'gift', 'plan'):
            with patch('veil.core.chatgpt_plan.connected', return_value=True):
                self.cfg.models.use('translation', None)
                if kind == 'builtin':
                    self.cfg.models.save({'builtin_overrides': {'fake': {'billing': 'subscription'}}})
                    mid = 'builtin:fake'
                else:
                    mid = self.add_model(plan=kind == 'plan')
                self.cfg.models.use('translation', mid)
            for exhausted in (False, True):
                with self.subTest(kind=kind, exhausted=exhausted):
                    self.budget.daily = self.budget.monthly = Decimal(100)
                    if exhausted:
                        self.budget.settle_estimate(self.budget.reserve_amount(self.cfg.id, 'earlier-paid', Decimal(1), 'fixture'))
                    self.budget.daily = self.budget.monthly = Decimal(1 if exhausted else 0)
                    before = self.budget.totals()
                    released = Mock()
                    with self.budget.granted(Decimal(1), claim_id='fixture-translation', release_unused=released), \
                         patch('veil.core.chatgpt_plan.access_token', return_value='fixture'), \
                         patch('veil.core.model_client._call_responses', return_value=(self.output, 100, 20, 0, 'stop')):
                        self.assertEqual(self.translate(f'Good morning, {kind} {exhausted}.'), (200, {'translation': self.output}))
                    self.assertEqual(self.budget.totals(), before)
                    released.assert_called_once()
        self.assertTrue(all('grant_claim' not in row for row in self.budget.store.read('costs.jsonl')))

    def test_unverified_ledger_blocks_fresh_translation(self):
        from veil.system.ledger_recovery import mark_unverified

        self.select_paid()
        mark_unverified(self.budget.store.root, 'fixture', 1, 'pending.jsonl')
        result = self.translate('Translate this fresh bubble.')
        self.assertEqual((result[0], result[1]['code']), (429, 'translation_budget_blocked'))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.budget.store.read('costs.jsonl'), [])

    def test_parallel_requests_coalesce_duplicate_and_do_not_block_another_bubble(self):
        self.select_paid()
        slow_started, release_slow, fast_finished = Event(), Event(), Event()
        def run(req):
            response = self.respond(req)
            if 'Slow original' in json.loads(req.content)['messages'][0]['content']:
                slow_started.set()
                self.assertTrue(release_slow.wait(5))
            else:
                fast_finished.set()
            return response
        with patch('veil.core.model_client.connection_pool', side_effect=lambda *_: httpx.Client(transport=httpx.MockTransport(run))), \
             ThreadPoolExecutor(max_workers=3) as executor:
            slow = executor.submit(self.translate, 'Slow original')
            try:
                self.assertTrue(slow_started.wait(3))
                duplicate = executor.submit(self.translate, 'Slow original')
                fast = executor.submit(self.translate, 'Fast original')
                self.assertTrue(fast_finished.wait(3))
                self.assertEqual(fast.result(timeout=2)[0], 200)
                self.assertFalse(slow.done())
            finally:
                release_slow.set()
            self.assertEqual(slow.result(timeout=3), duplicate.result(timeout=3))
        self.assertEqual(len(self.requests), 2)

    def test_real_local_http_endpoint_and_settings_use_same_model(self):
        from veil.core.veil_agent import Chat
        from veil.server.web_agent import Hub, start_server

        hub = Hub('Test', None, media_root=self.budget.store.root / 'test' / 'media')
        hub.chat = Chat(self.cfg, self.budget.store, self.budget, self.model)
        hub.ready = True
        server = start_server(hub, 'test-token', 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        def post(path, body):
            req = Request(f'http://127.0.0.1:{port}{path}', data=json.dumps(body).encode(), headers={
                'X-Token': 'test-token', 'Content-Type': 'application/json', 'Origin': f'http://127.0.0.1:{port}'})
            try:
                with urlopen(req, timeout=5) as reply:
                    return reply.status, json.loads(reply.read())
            except HTTPError as exc:
                return exc.code, json.loads(exc.read())
        self.assertEqual(post('/api/chat/translate', {'text': 'Good morning.'})[0], 503)
        revision = self.cfg.models.public()['revision']
        self.assertEqual(post('/api/models/use', {'role': 'translation', 'model': 'builtin:fake'})[0], 200)
        self.assertEqual(post('/api/chat/translate', {'text': 'Good morning.', 'revision': revision})[0], 409)
        self.assertEqual(self.requests, [])
        revision = self.cfg.models.public()['revision']
        self.assertEqual(post('/api/chat/translate', {'text': 'Good morning.', 'revision': revision}), (200, {'translation': self.output}))
        self.assertEqual(post('/api/models/use', {'role': 'translation', 'model': ''})[0], 200)
        self.assertEqual(post('/api/chat/translate', {'text': 'Good morning.'})[0], 503)
