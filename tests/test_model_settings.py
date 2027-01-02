import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from openai import OpenAI

from tests.chat_fixture import save_fallbacks, save_role_options
from veil.chat import tool_dispatch as chat_dispatch
from veil.chat import tool_schemas as chat_tools
from veil.core.agent_types import BudgetExceeded, UserError
from veil.core.model_settings import (
    FOLLOW_CHAT,
    ModelSettings,
    SettingsConflict,
    SettingsError,
)
from veil.core.veil_agent import Budget, Chat, Store, load_character, make_model

TOML = '''name = "Test"
provider = "fake"
persona = "persona/test.md"
history_rounds = 20
max_output_tokens = 50
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[providers.other]
model = "other-model"
base_url = "https://other.invalid/v1"
api_key_env = "OTHER_KEY"
max_input_tokens = 6000
input_cny_per_million = "4"
cached_input_cny_per_million = "1"
output_cny_per_million = "16"
'''

CHARACTER_HEADER, FAKE_API_CONFIG = TOML.split('[providers.fake]', 1)
FAKE_API_CONFIG = '[providers.fake]' + FAKE_API_CONFIG.split('[providers.other]', 1)[0]
RETIRED_CC = '''
[providers.claude_agent]
kind = "claude_agent"
model = "sonnet"
base_url = "https://claude.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 200000
input_cny_per_million = "1"
cached_input_cny_per_million = "1"
output_cny_per_million = "1"
'''
BROKEN_API = '\n[providers.broken]\nmodel = "broken-model"\n'

RELAY = {'endpoints': [{'name': 'relay', 'base_url': 'https://relay.invalid/v1/', 'key': 'sk-fake-relay-1234'}],
         'models': [], 'limits': {'daily_cny': '30', 'monthly_cny': '600'}}


def _request_payload(request):
    return json.loads(request.content)


def _capture_model_requests(requests):
    def transport(request):
        requests.append(request)
        model = _request_payload(request)['model']
        return httpx.Response(200, json={
            'id': 'fixture', 'object': 'chat.completion', 'created': 0, 'model': model,
            'choices': [{'index': 0, 'finish_reason': 'stop',
                         'message': {'role': 'assistant', 'content':
                                     '{"action":"none"}' if 'response_format' in _request_payload(request)
                                     else 'Fixture reply.'}}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 20, 'total_tokens': 120},
        })

    def client(**kwargs):
        kwargs.pop('http_client', None)
        return OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(transport)))

    return patch('openai.OpenAI', side_effect=client)


class ModelSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('Fictional test persona', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text(TOML, encoding='utf-8')
        (self.root / '.env').write_text('FAKE_KEY=fake\n', encoding='utf-8')

    def test_chatgpt_subscription_routes_text_roles_and_keeps_credentials_out_of_catalog(self):
        from veil.core.model_settings import PLAN_PROTOCOL, PLAN_URL, request_config

        cfg = load_character(self.root, 'test')
        paid_cfg = request_config(cfg, 'peter', 50)
        with patch('veil.core.chatgpt_plan.connected', return_value=True):
            view = cfg.models.save({'endpoints': [{'name': 'ChatGPT subscription', 'auth': PLAN_PROTOCOL,
                                                   'base_url': PLAN_URL}], 'models': []})
            endpoint = view['endpoints'][0]
            self.assertTrue(endpoint['key_set'])
            self.assertNotIn('key_hint', endpoint)
            view = cfg.models.save({'endpoints': [endpoint], 'models': [{'endpoint': endpoint['id'],
                                     'model': 'gpt-6.3-astra', 'label': 'Subscription Astra',
                                     'billing': 'subscription', 'max_input_tokens': 100000}]})
            mid = next(m['id'] for m in view['models'] if not m['builtin'])
            save_fallbacks(cfg.models, ['builtin:fake'])
            save_role_options(cfg.models, 'peter', {'max_tokens': 73})
            cfg.models.use('peter', mid)
            cfg.models.use('glance', FOLLOW_CHAT)
            save_role_options(cfg.models, 'peter', {'reasoning_effort': 'high'})
            cfg = load_character(self.root, 'test')
            self.assertEqual(cfg.models.public()['request_options']['peter'], {'reasoning_effort': 'high'})
            self.assertEqual([c['id'] for c in cfg.models.authorized_candidates()], [mid])
            for role in ('autonomy', 'glance', 'delegate'):
                self.assertEqual([c['id'] for c in cfg.models.authorized_candidates(role)], [mid])
                self.assertEqual(cfg.models.primary_id(role), mid)
            self.assertEqual(request_config(cfg, 'peter', 50).provider['protocol'], PLAN_PROTOCOL)
            for role in ('autonomy', 'dream', 'glance', 'delegate'):
                cfg.models.use(role, mid)
                self.assertEqual(request_config(cfg, role, 50).provider['protocol'], PLAN_PROTOCOL)
                self.assertEqual([c['id'] for c in cfg.models.authorized_candidates(role)], [mid])
            _, _, provider = cfg.models.chosen('peter')
            self.assertEqual(provider['protocol'], PLAN_PROTOCOL)
            self.assertEqual(provider['input_cny_per_million'], Decimal(0))
            store = Store(self.root / 'data')
            budget = Budget(store)
            reservation, amount = budget.reserve(cfg)
            self.assertEqual(amount, Decimal(0))
            budget.mark_dispatched(reservation)
            budget.settle_response(reservation, cfg, ('reply', 100, cfg.max_output_tokens + 1, 0))
            receipt = store.read('costs.jsonl')[-1]
            self.assertNotIn('usage-over-bound', receipt.get('accounting', ''))
            self.assertEqual(Decimal(receipt['amount']), Decimal(0))
            paid_hold, _ = budget.reserve(paid_cfg)
            budget.daily = budget.monthly = Decimal(0)
            with budget.autonomous(cfg.id):
                self.assertEqual(budget.fit_request(cfg, 50, messages=[{'role': 'user', 'content': 'fixture'}],
                                                  tools=None, remaining_cny=Decimal(-1))[0], 50)
                free_hold, amount = budget.reserve(cfg, category_daily=Decimal(0))
                self.assertEqual(amount, Decimal(0))
                budget.release_not_sent(free_hold)
                with self.assertRaises(BudgetExceeded):
                    budget.reserve(paid_cfg)
            budget.release_not_sent(paid_hold)
            with self.assertRaises(SettingsError):
                cfg.models.use('image_gen', mid)
            self.assertEqual(request_config(cfg, 'peter', 50).provider['model'], 'gpt-6.3-astra')
            with patch('veil.core.chatgpt_plan.models', return_value=[('gpt-6.3-astra', 'Astra')]):
                self.assertEqual(cfg.models.fetch_models(endpoint['id']), [{'id': 'gpt-6.3-astra', 'display_name': 'Astra'}])
            with patch('veil.core.chatgpt_plan.access_token', return_value='fixture'), \
                    patch('veil.core.chatgpt_plan.httpx.get', side_effect=httpx.ConnectError('offline')):
                with self.assertRaisesRegex(SettingsError, '检查网络'):
                    cfg.models.fetch_models(endpoint['id'])
            from openai import RateLimitError

            from veil.core.model_client import SubscriptionLimit, call_model

            clients, call = make_model(self.root, cfg)
            response = httpx.Response(429, request=httpx.Request('POST', PLAN_URL))
            with clients, patch('veil.core.chatgpt_plan.access_token', return_value='fixture'):
                for code, failure in [(SubscriptionLimit.code, SubscriptionLimit), ('other', RateLimitError)]:
                    error = RateLimitError('limit', response=response, body={'code': code})
                    with patch('veil.core.model_client._call_responses', side_effect=error), self.assertRaises(failure):
                        call_model(call, [{'role': 'user', 'content': 'test'}], cfg, 'peter')
            self.assertNotIn('VEIL_KEY_', (self.root / '.env').read_text())
            with self.assertRaises(SettingsError):
                cfg.models.save({'endpoints': [{**endpoint, 'base_url': 'https://relay.invalid/v1'}], 'models': []})

        self.assertIn('chatgpt_plan login', cfg.models.public()['migration_notice'])
        with self.assertRaisesRegex(SettingsError, '输出上限'):
            save_role_options(cfg.models, 'peter', {'max_tokens': 100})
        cfg.models.use('peter', 'builtin:fake')
        self.assertEqual(cfg.models.public()['request_options']['peter']['max_tokens'], 73)

    def test_other_quota_endpoint_uses_same_billing_boundary(self):
        cfg = load_character(self.root, 'test')
        view = cfg.models.save(RELAY)
        endpoint = view['endpoints'][0]
        view = cfg.models.save({'endpoints': [endpoint], 'models': [{'endpoint': endpoint['id'],
                            'model': 'quota-model', 'billing': 'subscription', 'max_input_tokens': 6000}]})
        mid = next(m['id'] for m in view['models'] if not m['builtin'])
        save_fallbacks(cfg.models, ['builtin:fake'])
        cfg.models.use('autonomy', mid)
        cfg.models.use('glance', mid)
        _, _, p = cfg.models.chosen('autonomy')
        self.assertEqual((p['protocol'], p['billing'], p['input_cny_per_million'], p['output_cny_per_million']),
                         ('openai', 'subscription', Decimal(0), Decimal(0)))
        self.assertEqual([c['id'] for c in cfg.models.authorized_candidates('autonomy')], [mid])

        from veil.autonomy.glance import GlanceController
        glance = GlanceController.__new__(GlanceController)
        store = Store(self.root / 'data')
        glance.chat = Chat(cfg, store, Budget(store, glance_daily=Decimal(0)), Mock())
        glance._budget_day = ''
        self.assertTrue(glance._budget_available()[1])

    def test_official_api_zero_prices_require_explicit_subscription_for_builtin_and_custom(self):
        from veil.core.model_settings import TOKEN_PRICES, is_subscription_route, request_config

        cfg = load_character(self.root, 'test')
        for url in ('https://api.openai.com/v1', 'https://api.deepseek.com/v1'):
            for price in ('input_cny_per_million', 'output_cny_per_million'):
                with self.subTest(url=url, price=price):
                    with self.assertRaises(SettingsError):
                        cfg.models.save({'builtin_overrides': {'fake': {'base_url': url, price: '0'}}})
                    view = cfg.models.save({'endpoints': [{'name': 'official', 'base_url': url, 'key': 'fake'}], 'models': []})
                    ep = view['endpoints'][0]
                    model = {'endpoint': ep['id'], 'model': 'official', 'billing': 'tokens',
                             'input_cny_per_million': '2', 'output_cny_per_million': '8', price: '0'}
                    with self.assertRaises(SettingsError):
                        cfg.models.save({'endpoints': [ep], 'models': [model]})
            view = cfg.models.save({'endpoints': [ep], 'models': [{**model, 'billing': 'subscription'}],
                                    'builtin_overrides': {'fake': {'base_url': url, 'billing': 'subscription'}}})
            mid = next(m['id'] for m in view['models'] if not m['builtin'])
            for model_id in ('builtin:fake', mid):
                row = next(m for m in view['models'] if m['id'] == model_id)
                self.assertEqual(row['billing'], 'subscription')
                self.assertEqual({Decimal(row[k]) for k in TOKEN_PRICES}, {Decimal(0)})
                cfg.models.use('peter', model_id)
                reloaded = load_character(self.root, 'test')
                provider = request_config(reloaded, 'peter', 50).provider
                self.assertTrue(is_subscription_route(provider))
                self.assertEqual({provider[k] for k in TOKEN_PRICES}, {Decimal(0)})
            cfg.models.use('peter', 'builtin:other')
            cfg.models.save({'builtin_overrides': {}, 'models': []})
        for billing in ('call', 'free', ''):
            with self.assertRaises(SettingsError):
                cfg.models.save({'builtin_overrides': {'fake': {'billing': billing}}})

    def test_budget_rejects_unmarked_zero_pricing_but_keeps_free_embeddings(self):
        from dataclasses import replace

        from veil.core.agent_types import RequestNotSent
        from veil.core.budget import UsageUnavailable
        from veil.core.model_settings import TOKEN_PRICES

        cfg = load_character(self.root, 'test')
        budget = Budget(Store(self.root / 'data'))
        messages = [{'role': 'user', 'content': 'fixture'}]
        for url in ('https://api.openai.com/v1', 'https://api.deepseek.com/v1'):
            for prices in (dict.fromkeys(TOKEN_PRICES, Decimal(0)), {'input_cny_per_million': Decimal(0)},
                           {'output_cny_per_million': Decimal(0)}):
                broken = replace(cfg, provider={**cfg.provider, **prices, 'base_url': url})
                with self.subTest(url=url, prices=prices):
                    with self.assertRaises(RequestNotSent):
                        budget.fit_request(broken, 50, messages=messages, tools=None)
                    with self.assertRaises(RequestNotSent):
                        budget.reserve(broken)
                    model = Mock()
                    with self.assertRaises(RequestNotSent):
                        budget.request_model(broken, model, messages, category='chat', accounting='fixture')
                    model.assert_not_called()
                    with self.assertRaises(UsageUnavailable):
                        budget.settle('not-dispatched', broken, 0, 0, 0)
        self.assertEqual(budget.store.read('costs.jsonl'), [])
        reservation = budget.estimate(cfg.id, 'BAAI/bge-m3', 100, 0)
        budget.settle_estimate(reservation)
        self.assertEqual(budget.totals(), (0, 0, 0))

    def test_plan_limit_recognizes_sdk_and_nested_error_codes(self):
        from openai import RateLimitError

        from veil.core.model_client import SubscriptionLimit, call_model
        from veil.core.model_routing import classify_provider_error
        from veil.core.model_settings import PLAN_PROTOCOL, PLAN_URL

        cfg = load_character(self.root, 'test')
        with patch('veil.core.chatgpt_plan.connected', return_value=True):
            ep = cfg.models.save({'endpoints': [{'name': 'plan', 'auth': PLAN_PROTOCOL, 'base_url': PLAN_URL}], 'models': []})['endpoints'][0]
            view = cfg.models.save({'endpoints': [ep], 'models': [{'endpoint': ep['id'], 'model': 'plan', 'billing': 'subscription'}]})
            cfg.models.use('peter', next(m['id'] for m in view['models'] if not m['builtin']))
            cfg = load_character(self.root, 'test')
        clients, model = make_model(self.root, cfg)
        response = httpx.Response(429, request=httpx.Request('POST', PLAN_URL))
        cases = [(SubscriptionLimit.code, None, SubscriptionLimit),
                 (None, {'code': SubscriptionLimit.code}, SubscriptionLimit),
                 (None, {'error': {'code': SubscriptionLimit.code}}, SubscriptionLimit),
                 (None, {'error': 'ordinary rate limit'}, RateLimitError), (None, None, RateLimitError)]
        with clients, patch('veil.core.chatgpt_plan.access_token', return_value='fixture'):
            for code, body, expected in cases:
                with self.subTest(code=code, body=body):
                    exc = RateLimitError('fixture', response=response, body=body)
                    exc.code = code
                    with patch('veil.core.model_client._call_responses', side_effect=exc), self.assertRaises(expected):
                        call_model(model, [{'role': 'user', 'content': 'fixture'}], cfg, 'peter')
        self.assertEqual(classify_provider_error(SubscriptionLimit()), ('subscription_limit', False, None))

    def test_removing_active_quota_model_requires_explicit_route_change(self):
        cfg = load_character(self.root, 'test')
        for role in ('peter', 'dream', 'autonomy', 'glance', 'delegate'):
            view = cfg.models.save(RELAY)
            endpoint = view['endpoints'][0]
            view = cfg.models.save({'endpoints': [endpoint], 'models': [{'endpoint': endpoint['id'],
                                   'model': 'quota-model', 'billing': 'subscription', 'max_input_tokens': 6000}]})
            mid = next(m['id'] for m in view['models'] if not m['builtin'])
            cfg.models.use(role, mid)
            reason = '请先切换 Dream 模型' if role == 'dream' else '再删除当前订阅'
            with self.assertRaisesRegex(SettingsError, reason):
                cfg.models.save({'endpoints': [], 'models': []})
            self.assertEqual(load_character(self.root, 'test').models.primary_id(role), mid)
            cfg.models.use(role, 'builtin:fake')
            cfg.models.save({'endpoints': [], 'models': []})

    def test_chatgpt_subscription_translates_function_calls_and_completion(self):
        from types import SimpleNamespace

        from veil.core.model_client import _call_responses

        final = SimpleNamespace(output_text='Fixture answer',
                                output=[SimpleNamespace(type='function_call', call_id='call_test', name='lookup', arguments='{}')],
                                usage=SimpleNamespace(input_tokens=32, output_tokens=8))
        event = SimpleNamespace(type='response.completed', response=final)
        client = Mock()
        client.responses.create.return_value.__enter__ = lambda self: iter([event])
        client.responses.create.return_value.__exit__ = lambda *args: None
        tools = [{'type': 'function', 'function': {'name': 'lookup', 'description': 'Read fixture',
                   'parameters': {'type': 'object', 'properties': {}}}}]
        messages = [{'role': 'system', 'content': 'Fixture persona'}, {'role': 'user', 'content': 'Read data'},
                    {'role': 'assistant', 'tool_calls': [{'id': 'call_old', 'function': {'name': 'lookup', 'arguments': '{}'}}]},
                    {'role': 'tool', 'tool_call_id': 'call_old', 'content': 'fixture result'}]
        result = _call_responses(client, 'gpt-6.3-astra', messages, tools, {}, want_message=True, detail=True)
        self.assertEqual(result[0].tool_calls[0].function.name, 'lookup')
        self.assertEqual(result[1:3], (32, 8))
        payload = client.responses.create.call_args.kwargs
        self.assertFalse(payload['store'])
        self.assertTrue(payload['stream'])
        self.assertEqual(payload['input'][-1]['type'], 'additional_tools')
        self.assertEqual(payload['input'][0]['role'], 'developer')
        self.assertEqual(payload['input'][-2], {'type': 'function_call_output', 'call_id': 'call_old', 'output': 'fixture result'})


    def test_official_responses_replays_reasoning_only_on_the_same_tool_route(self):
        from veil.core.model_request import _portable_history
        from veil.system.request_snapshots import for_request

        path = self.root / 'characters/test/character.toml'
        path.write_text(TOML.replace('fake-model', 'future-model').replace('example.invalid', 'api.openai.com')
                        .replace('6000', '32000') + '\n[tools]\nenabled = true\nmax_steps = 2\n', encoding='utf-8')
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        requests = []
        reasoning = {'type': 'reasoning', 'id': 'rs_1', 'summary': [], 'encrypted_content': 'opaque-fixture'}
        later_reasoning = {'type': 'reasoning', 'id': 'rs_2', 'summary': [], 'encrypted_content': 'opaque-later'}
        lookup = {'type': 'function_call', 'id': 'fc_1', 'call_id': 'call_1',
                  'name': 'my_log', 'arguments': '{"view":"capabilities"}', 'status': 'completed'}

        def transport(request):
            self.assertEqual(request.url.path, '/v1/responses')
            body = _request_payload(request)
            requests.append(body)
            first = len(requests) == 1
            text = 'Checking.<heart>Private' if first else 'Finished.'
            message = {'type': 'message', 'role': 'assistant', 'id': f'msg_{len(requests)}', 'status': 'completed',
                       'phase': 'commentary' if first else 'final_answer',
                       'content': [{'type': 'output_text', 'text': text, 'annotations': []}]}
            continued = {**message, 'id': 'msg_continued',
                         'content': [{'type': 'output_text', 'text': ' fixture.</heart>More.', 'annotations': []}]}
            progress = {**message, 'id': 'msg_update', 'phase': 'commentary',
                        'content': [{'type': 'output_text', 'text': 'Still checking.', 'annotations': []}]}
            result = {'id': 'resp_1', 'object': 'response', 'model': body['model'], 'status': 'completed',
                      'output': [reasoning, message, later_reasoning, continued, lookup] if first else [progress, message],
                      'usage': {'input_tokens': 4500, 'output_tokens': 12, 'total_tokens': 4512,
                                'input_tokens_details': {'cached_tokens': 40}, 'output_tokens_details': {'reasoning_tokens': 3}}}
            event = json.dumps({'type': 'response.completed', 'sequence_number': 1, 'response': result})
            return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, text=f'data: {event}\n\n')

        clients, model = make_model(self.root, cfg)
        chat = Chat(cfg, store, Budget(store), model, output=lambda _: None)
        with clients, patch('veil.core.model_client.connection_pool',
                            return_value=httpx.Client(transport=httpx.MockTransport(transport))):
            self.assertEqual(chat.send('Check the notes.', message_id='source'), 'Finished.')
            snapshots = for_request(store.root, 'test', chat.turn.request_id)
            self.assertEqual(chat.send('Next question.'), 'Finished.')
        first, second, fresh = requests
        self.assertFalse(first['store'])
        self.assertEqual(first['max_output_tokens'], 50)
        self.assertNotIn('previous_response_id', second)
        self.assertEqual(len(snapshots['steps']), 2)
        self.assertEqual(store.read('test/context-log.jsonl')[-1]['cached_tokens'], 40)
        self.assertTrue(any(t['name'] == 'my_log' for t in first['input'][-1]['tools']))
        self.assertEqual(second['tool_choice'], 'none')
        items = second['input']
        idx = items.index(reasoning)
        self.assertEqual(items[:idx], first['input'])
        self.assertEqual(items[idx + 1], {'role': 'assistant', 'content': 'Checking.', 'phase': 'commentary'})
        self.assertEqual(items[idx + 2], later_reasoning)
        self.assertEqual(items[idx + 3], {'role': 'assistant', 'content': 'More.', 'phase': 'commentary'})
        self.assertNotIn('Private fixture.', str(second))
        self.assertEqual(items[idx + 4], lookup)
        self.assertEqual(items[idx + 5]['call_id'], 'call_1')
        self.assertEqual(items[idx + 5]['type'], 'function_call_output')
        self.assertTrue(items[idx + 6]['content'].startswith('Tool steps are finished.'))
        self.assertNotIn('opaque-fixture', str((fresh, snapshots, store.read(chat.path))))
        self.assertNotIn('response_items', _portable_history([{'role': 'assistant', 'response_items': items}])[0])

    def test_responses_private_note_crosses_final_phase_with_or_without_tools(self):
        path = self.root / 'characters/test/character.toml'

        def transport(request):
            body = _request_payload(request)
            messages = [
                {'type': 'message', 'id': f'msg_{i}', 'role': 'assistant', 'status': 'completed',
                 'phase': phase, 'content': [{'type': 'output_text', 'text': text, 'annotations': []}]}
                for i, (phase, text) in enumerate([
                    ('commentary', 'Checking.<heart>Private'),
                    ('final_answer', ' fixture.</heart>Done.'),
                ])
            ]
            response = {'id': 'resp_fixture', 'object': 'response', 'model': body['model'], 'status': 'completed',
                        'output': messages, 'usage': {'input_tokens': 200, 'output_tokens': 12, 'total_tokens': 212}}
            event = json.dumps({'type': 'response.completed', 'sequence_number': 1, 'response': response})
            return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, text=f'data: {event}\n\n')

        for enabled in (True, False):
            with self.subTest(tools=enabled):
                path.write_text(TOML.replace('fake-model', 'future-model').replace('example.invalid', 'api.openai.com')
                                .replace('6000', '32000') + f'\n[tools]\nenabled = {str(enabled).lower()}\nmax_steps = 2\n',
                                encoding='utf-8')
                cfg = load_character(self.root, 'test')
                store = Store(self.root / f'data-{enabled}')
                clients, model = make_model(self.root, cfg)
                chat = Chat(cfg, store, Budget(store), model, output=lambda _: None)
                with clients, patch('veil.core.model_client.connection_pool',
                                    return_value=httpx.Client(transport=httpx.MockTransport(transport))):
                    self.assertEqual(chat.send('Check the notes.'), 'Done.')
                self.assertEqual(chat.history_events[-1]['heart_note'], 'Private fixture.')

    def test_nested_private_note_replay_keeps_public_prefix(self):
        from veil.chat.reply_text import separate_heart_parts

        parts = ['Hi <heart>one', '<heart>two</heart> Bye']
        self.assertEqual(separate_heart_parts(None, parts), ['Hi', ''])
        nested = '<heart>outer <heart>inner</heart> still private</heart>'
        self.assertEqual(separate_heart_parts(None, ['Hi ' + nested, nested]), ['Hi', ''])
        parts = ['  <hea', 'rt>secret</heart> A ', ' B ', '<heart/>  ']
        self.assertEqual(separate_heart_parts(None, parts), ['', 'A ', ' B', ''])

    def test_responses_tool_discovery_replays_declarations_in_place(self):
        from veil.core.model_client import _call_responses

        schema = [{'type': 'function', 'function': {'name': name, 'description': name, 'parameters': {'type': 'object'}}}
                  for name in ('expand_capability', 'lookup')]
        for cap in (None, 50):
            with self.subTest(max_output_tokens=cap):
                requests = []

                def transport(request):
                    body = _request_payload(request)
                    requests.append(body)
                    n = len(requests)
                    items = [{'type': 'reasoning', 'id': f'rs_{n}', 'summary': [], 'encrypted_content': f'opaque-{n}'},
                             {'type': 'function_call', 'id': f'fc_{n}', 'call_id': f'call_{n}',
                              'name': 'expand_capability' if n == 1 else 'lookup', 'arguments': '{}', 'status': 'completed'}]
                    if n == 3:
                        items = [{'type': 'message', 'id': 'msg_3', 'role': 'assistant', 'status': 'completed',
                                  'phase': 'final_answer', 'content': [{'type': 'output_text', 'text': 'Done.', 'annotations': []}]}]
                    response = {'id': f'resp_{n}', 'object': 'response', 'model': body['model'], 'status': 'completed',
                                'output': items, 'usage': {'input_tokens': 100, 'output_tokens': 10, 'total_tokens': 110}}
                    event = json.dumps({'type': 'response.completed', 'sequence_number': 1, 'response': response})
                    return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, text=f'data: {event}\n\n')

                messages = [{'role': 'user', 'content': 'Find the answer.'}]
                with OpenAI(api_key='fixture', http_client=httpx.Client(transport=httpx.MockTransport(transport))) as client:
                    for offered in (schema[:1], schema, None):
                        reply, *_ = _call_responses(client, 'gpt-6.3-astra', messages, offered, {},
                                                   want_message=True, detail=True, max_output_tokens=cap)
                        if reply.tool_calls:
                            messages.extend([reply.model_dump(), {'role': 'tool', 'tool_call_id': reply.tool_calls[0].id, 'content': 'result'}])
                first, second, third = requests
                self.assertEqual(second['input'][:len(first['input'])], first['input'])
                self.assertEqual(third['input'][:len(second['input'])], second['input'])
                self.assertEqual([tool['name'] for tool in second['input'][-1]['tools']], ['lookup'])
                self.assertEqual(second['input'][-2]['type'], 'function_call_output')
                self.assertEqual(third['tool_choice'], 'none')
                self.assertEqual(reply.content, 'Done.')

    def test_official_responses_too_small_output_is_not_sent(self):
        from veil.core.agent_types import RequestNotSent
        from veil.core.model_client import call_model

        path = self.root / 'characters/test/character.toml'
        path.write_text(TOML.replace('fake-model', 'future-model').replace('example.invalid', 'api.openai.com')
                        .replace('max_output_tokens = 50', 'max_output_tokens = 10').replace('6000', '32000')
                        + '\n[tools]\nenabled = true\nmax_steps = 4\n', encoding='utf-8')
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        clients, model = make_model(self.root, cfg)
        chat = Chat(cfg, store, Budget(store), model, output=lambda _: None)
        transport = Mock(side_effect=AssertionError('Invalid Responses request was sent'))
        with clients, patch('veil.core.model_client.connection_pool',
                            return_value=httpx.Client(transport=httpx.MockTransport(transport))):
            with self.assertRaises(BudgetExceeded):
                chat.send('Synthetic check', message_id='source')
            with self.assertRaises(RequestNotSent):
                call_model(model, [{'role': 'user', 'content': 'Synthetic check'}], cfg, 'peter')
        transport.assert_not_called()
        self.assertFalse(any(row.get('type') == 'dispatch' for row in store.read('costs.jsonl')))

    def add_relay(self, per_call=True):
        cfg = load_character(self.root, 'test')
        view = cfg.models.save(RELAY)
        endpoint = view['endpoints'][0]['id']
        model = {'endpoint': endpoint, 'model': '[k]fake-sonnet', 'label': 'Sonnet', 'thinking': True,
                 'max_input_tokens': 64000}
        model.update({'billing': 'call', 'cny_per_call': '0.06'} if per_call else
                     {'billing': 'tokens', 'input_cny_per_million': '20', 'output_cny_per_million': '100'})
        payload = {**RELAY, 'endpoints': [{k: v for k, v in view['endpoints'][0].items()
                                           if k in ('id', 'name', 'base_url')}], 'models': [model]}
        view = cfg.models.save(payload)
        return cfg, next(m['id'] for m in view['models'] if not m['builtin'])

    def test_stale_catalog_or_presets_cannot_remove_another_devices_changes(self):
        settings = load_character(self.root, 'test').models
        before = settings.public()['revision']
        after = settings.save({**RELAY, 'revision': before, 'presets': {'desk': {'top_p': 0.6}}})
        settings = load_character(self.root, 'test').models
        for change in ({'endpoints': [], 'models': []}, {'presets': {'phone': {}}}):
            with self.assertRaises(SettingsConflict):
                settings.save({**change, 'revision': before})
        self.assertEqual(settings.public(), after)

    def test_dream_follows_chat_effort_or_remembers_its_own_route(self):
        from veil.core.model_settings import request_config
        cfg, relay = self.add_relay()
        settings = cfg.models
        save_role_options(settings, 'peter', {'reasoning_effort': 'high', 'max_tokens': 80})
        def dream():
            return request_config(cfg, 'dream', None, chat_limit=False).provider
        self.assertEqual(dream()['_request_options'], {'reasoning_effort': 'high'})
        settings.use('dream', relay)
        save_role_options(settings, 'dream', {'reasoning_effort': 'low'})
        cfg = load_character(self.root, 'test')
        self.assertEqual(dream()['model'], '[k]fake-sonnet')
        self.assertEqual(dream()['_request_options']['reasoning_effort'], 'low')
        cfg.models.use('dream', 'follow-chat')
        self.assertEqual(dream()['_request_options']['reasoning_effort'], 'high')
        cfg.models.use('peter', relay)
        self.assertEqual(dream()['model'], '[k]fake-sonnet')
        self.assertNotIn('reasoning_effort', dream()['_request_options'])
        cfg.models.use('dream', relay)
        self.assertEqual(dream()['_request_options']['reasoning_effort'], 'low')

    def test_role_options_preserve_other_roles_and_reject_stale_edits(self):
        cfg, model = self.add_relay()
        settings = cfg.models
        previous = settings.public()['use']['peter']
        patch = {'role_options': {'role': 'peter', 'model': previous,
                                  'previous': {}, 'values': {'temperature': 0.4}}}
        save_role_options(settings, 'glance', {'top_p': 0.7})
        settings.save(patch)
        expected = {'peter': {'temperature': 0.4}, 'glance': {'top_p': 0.7}}
        with self.assertRaises(SettingsConflict):
            settings.save(patch)
        self.assertEqual(load_character(self.root, 'test').models.public()['request_options'], expected)
        settings.use('peter', model)
        with self.assertRaises(SettingsConflict):
            settings.save(patch)

    def test_role_parameters_preserve_route_options_from_quick_selector(self):
        cfg, _ = self.add_relay()
        desktop = {'extra_body': {'seed': 17}, 'extra_headers': {'X-Name': 'local'}}
        save_role_options(cfg.models, 'peter', {**desktop, 'temperature': 0.4})
        save_role_options(cfg.models, 'glance', {'top_p': 0.7})
        values = {'temperature': 0, 'top_p': 0.75, 'max_tokens': 12, 'reasoning_effort': 'high'}
        expected = {'peter': {**desktop, **values}, 'glance': {'top_p': 0.7}}
        self.assertEqual(save_role_options(cfg.models, 'peter', expected['peter'])['request_options'], expected)
        self.assertEqual(load_character(self.root, 'test').models.public()['request_options'], expected)
        persisted = cfg.models.path.read_bytes()
        for retired in ({'request_parameters': {'role': 'peter', 'values': {}}}, {'request_options': {}},
                        {'use': {'peter': 'builtin:fake'}}, {'authorized_models': ['builtin:fake']}):
            with self.assertRaises(SettingsError):
                cfg.models.save(retired)
        self.assertEqual(cfg.models.path.read_bytes(), persisted)
        self.assertEqual(cfg.models.public()['request_options'], expected)
        self.assertEqual(save_role_options(cfg.models, 'peter', desktop)['request_options'],
                         {'peter': desktop, 'glance': {'top_p': 0.7}})

    def test_settings_edit_preserves_hidden_modalities_only_for_the_same_model(self):
        cfg, model_id = self.add_relay()
        self.assertNotIn('reasoning_field', cfg.models.chosen('peter')[2])
        payload = {key: json.loads(json.dumps(cfg.models.data[key])) for key in ('endpoints', 'models')}
        payload['models'][0]['input_modalities'] = ['text', 'image']
        cfg.models.save(payload)
        cfg.models.use('peter', model_id)
        self.assertEqual(cfg.models.chosen('peter')[2]['input_modalities'], ['text', 'image'])
        payload['models'][0].pop('input_modalities')  # Desktop editor does not submit this hidden field.
        cfg.models.save(payload)
        self.assertEqual(cfg.models.data['models'][0]['input_modalities'], ['text', 'image'])
        payload['models'][0]['input_modalities'] = ['text']
        cfg.models.save(payload)
        self.assertEqual(cfg.models.data['models'][0]['input_modalities'], ['text'])
        payload['models'][0].pop('input_modalities')
        payload['models'][0]['model'] = 'different-text-model'
        cfg.models.save(payload)
        self.assertNotIn('input_modalities', cfg.models.data['models'][0])

    def test_subagent_follows_chat_model_by_default_and_uses_selected_delegate_model(self):
        from dataclasses import replace
        cfg, model_id = self.add_relay()
        chat_cfg = replace(cfg, tools={'enabled': True, 'max_steps': 2, 'tool_groups': ('lab',)})
        from veil.tools.tools_agent import FilesystemTools
        store = Store(self.root / 'data')
        tools = FilesystemTools(self.root, chat_cfg, store)
        from tests.file_tool_fixture import file_tool_options
        chat = Chat(chat_cfg, store, Budget(store), Mock(), **file_tool_options(tools))
        chat.host_turn.owner_host_turn = True
        try:
            chat_tools.expand_capability(chat, '{"groups":["lab"]}')
            names = {schema['function']['name'] for schema in chat_tools.tool_schemas(chat)}
            self.assertNotIn('delegate', names)
            self.assertIn('minime', names)
            runner = Mock()
            runner.start.side_effect = lambda *_a, deps, **_kw: (
                deps['step_cfg'].provider['model'], deps['step_cfg'].provider['_request_options'].get('reasoning_effort'),
                deps['step_cfg'].provider['_settings_revision'])
            def pick():
                return chat_dispatch._invoke_subagent_tool(chat, {'task': 'Fictional routing check'}, False)[0]
            with patch.object(chat.user_notices, 'subagents', runner):
                models = chat_cfg.models
                save_role_options(models, 'peter', {'reasoning_effort': 'high'})
                save_role_options(models, 'delegate', {'reasoning_effort': 'low'})
                self.assertEqual(pick(), ('fake-model', 'low', models.revision))
                main_model = models.chosen('peter')[0]
                models.use('delegate', main_model)
                self.assertEqual(pick(), ('fake-model', 'low', models.revision))
                models.use('delegate', model_id)
                self.assertEqual(pick()[0], '[k]fake-sonnet')
                self.assertEqual(models.chosen('peter')[0], main_model)
                models.use('delegate', '')
                self.assertEqual(pick(), ('fake-model', 'low', models.revision))
        finally:
            chat.host_turn.owner_host_turn = False

    def test_edit_during_load_cannot_be_overwritten_by_a_stale_save(self):
        settings = load_character(self.root, 'test').models
        settings.use('peter', 'builtin:fake')
        edited = b'{"use":{"peter":"builtin:other"}}'
        clean = settings._clean

        def edit_while_loading(raw):
            settings.path.write_bytes(edited)
            return clean(raw)

        with patch.object(settings, '_clean', edit_while_loading):
            settings.reload()
        with self.assertRaises(SettingsConflict):
            settings.save({'presets': {}})
        self.assertEqual(settings.path.read_bytes(), edited)

    def test_corrupt_existing_config_never_falls_back_or_changes_file(self):
        path = self.root / 'data' / 'test' / 'models.json'
        path.parent.mkdir(parents=True)
        for raw in ('{broken', '[]', '{"models": "bad"}',
                    '{"use": {"peter": "mabcdef"}}',
                    '{"use": {"peter": "builtin:fake", "dream": "not-a-model"}}',
                    '{"endpoints": [{"name": "broken"}]}'):
            with self.subTest(raw=raw):
                path.write_text(raw, encoding='utf-8')
                with self.assertRaises(UserError):
                    load_character(self.root, 'test')
                self.assertEqual(path.read_text(encoding='utf-8'), raw)
        path.write_text('{"endpoints": [], "models": [], "use": {}, "limits": {}}', encoding='utf-8')
        self.assertEqual(load_character(self.root, 'test').provider['model'], 'fake-model')

    def test_valid_older_model_defaults_are_kept(self):
        path = self.root / 'data' / 'test' / 'models.json'
        path.parent.mkdir(parents=True)
        legacy = {'endpoints': [{'id': 'eabcdef', 'name': 'old', 'base_url': 'https://old.invalid/v1'}],
                  'models': [{'id': 'mabcdef', 'endpoint': 'eabcdef', 'model': 'old-model',
                              'billing': 'tokens', 'input_cny_per_million': '1',
                              'output_cny_per_million': '2'}],
                  'use': {'peter': 'mabcdef'}}
        path.write_text(json.dumps(legacy), encoding='utf-8')
        cfg = load_character(self.root, 'test')
        self.assertEqual(cfg.provider['model'], 'old-model')
        self.assertEqual(cfg.provider['cached_input_cny_per_million'], Decimal('1'))
        self.assertEqual(cfg.provider['max_input_tokens'], 32768)

    def _write_legacy_models(self, use, models=None):
        path = self.root / 'data' / 'test' / 'models.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = {'endpoints': [{'id': 'eabcdef', 'name': 'old', 'base_url': 'https://old.invalid/v1'}],
               'models': models if models is not None else [
                   {'id': 'mabcdef', 'endpoint': 'eabcdef', 'model': 'plain-api', 'label': '普通 API',
                    'billing': 'tokens', 'input_cny_per_million': '1', 'output_cny_per_million': '2'}],
               'use': use, 'limits': {'daily_cny': '30', 'monthly_cny': '600'}}
        path.write_text(json.dumps(raw), encoding='utf-8')
        return path, raw

    def test_unset_glance_keeps_legacy_recipient_until_explicit_change(self):
        self._write_legacy_models({}, models=[{
            'id': 'mabcdef', 'endpoint': 'eabcdef', 'model': 'grok-4.6', 'billing': 'tokens',
            'input_cny_per_million': '1', 'output_cny_per_million': '2',
        }])
        settings = load_character(self.root, 'test').models
        self.assertEqual(settings.chosen('glance')[2]['model'], 'grok-4.6')
        settings.use('glance', FOLLOW_CHAT)
        self.assertEqual(settings.chosen('glance')[0], settings.chosen('peter')[0])

    def test_normal_anthropic_api_model_named_claude_is_kept(self):
        toml = TOML + '''
[providers.claude]
model = "claude-api-model"
base_url = "https://claude.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "1"
cached_input_cny_per_million = "1"
output_cny_per_million = "2"
'''
        (self.root / 'characters' / 'test' / 'character.toml').write_text(toml, encoding='utf-8')
        path, _ = self._write_legacy_models({'peter': 'builtin:claude'})
        cfg = load_character(self.root, 'test')
        self.assertEqual(cfg.provider['model'], 'claude-api-model')
        self.assertEqual(cfg.models.public()['use']['peter'], 'builtin:claude')
        self.assertEqual(cfg.models.public()['migration_notice'], '')

    def test_custom_api_model_with_claude_in_its_name_is_kept(self):
        models = [{'id': 'mabcdef', 'endpoint': 'eabcdef', 'model': '[k]claude-sonnet-5.5',
                   'label': 'Claude Sonnet API', 'billing': 'tokens',
                   'input_cny_per_million': '1', 'output_cny_per_million': '2'}]
        path, _ = self._write_legacy_models({'peter': 'mabcdef'}, models)
        cfg = load_character(self.root, 'test')
        self.assertEqual(cfg.provider['model'], '[k]claude-sonnet-5.5')
        self.assertEqual(cfg.models.public()['use']['peter'], 'mabcdef')

    def test_retired_cc_migration_keeps_real_models_and_rejects_broken_api(self):
        for selected, details, expected in (
                ('fake', FAKE_API_CONFIG + RETIRED_CC, 'fake'),
                ('claude_agent', FAKE_API_CONFIG + RETIRED_CC, 'fake'),
                ('claude_agent', RETIRED_CC + BROKEN_API + FAKE_API_CONFIG, 'fake'),
                ('broken', BROKEN_API + FAKE_API_CONFIG, None)):
            with self.subTest(selected=selected, available=details):
                self._write_character_provider(selected, details)
                if expected is None:
                    with self.assertRaises(UserError):
                        load_character(self.root, 'test')
                else:
                    cfg = load_character(self.root, 'test')
                    self.assertEqual((cfg.provider_name, cfg.provider['model']), (expected, 'fake-model'))
                    self.assertNotIn('builtin:claude_agent', {m['id'] for m in cfg.models.public()['models']})

    def _write_character_provider(self, selected, providers=''):
        header = CHARACTER_HEADER.replace('provider = "fake"', f'provider = "{selected}"')
        (self.root / 'characters' / 'test' / 'character.toml').write_text(header + providers, encoding='utf-8')

    def test_character_without_a_providers_table_starts_in_recovery(self):
        self._write_character_provider('claude_agent')
        cfg = load_character(self.root, 'test')
        self.assertTrue(cfg.provider.get('missing'))
        self.assertIsNone(cfg.models.public()['use']['peter'])
        self.assertIn('还没有可用的聊天模型', cfg.models.public()['migration_notice'])

    def test_saving_settings_keeps_a_missing_key_warning(self):
        (self.root / '.env').write_text('UNRELATED=fake\n', encoding='utf-8')
        cfg = load_character(self.root, 'test')
        cfg.models.save({'endpoints': [], 'models': [],
                         'limits': {'daily_cny': '30', 'monthly_cny': '600'}})
        self.assertIn('缺少 API Key', cfg.models.public()['migration_notice'])

    def test_saving_first_endpoint_and_model_works_without_a_chat_model(self):
        from dataclasses import replace

        from veil.core.veil_agent import ActivityState, memory_available
        from veil.server.web_agent import Hub

        self._write_character_provider('claude_agent', RETIRED_CC)
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        hub = Hub('Test', ActivityState(store.root / 'test' / 'resident-state.json'),
                  media_root=store.root / 'test' / 'media')
        model = Mock()
        hub.chat = Chat(cfg, store, Budget(store), model)
        self.assertIn('还没有可用的聊天模型', cfg.models.public()['migration_notice'])
        self.assertFalse(memory_available(replace(cfg, memory={'enabled': True})))
        with self.assertRaises(UserError):
            hub.chat.send('fake')
        model.assert_not_called()
        limits = {'daily_cny': '30', 'monthly_cny': '600'}
        view = hub.save_models({'endpoints': [{'name': 'relay', 'base_url': 'https://relay.invalid/v1',
                                               'key': 'sk-fake'}], 'models': [], 'limits': limits})
        self.assertEqual(len(view['endpoints']), 1)
        endpoint = view['endpoints'][0]['id']
        view = hub.save_models({
            'endpoints': [{'id': endpoint, 'name': 'relay', 'base_url': 'https://relay.invalid/v1'}],
            'models': [{'endpoint': endpoint, 'model': 'relay-model', 'label': 'Relay',
                        'billing': 'call', 'cny_per_call': '0.06'}],
            'limits': limits})
        self.assertEqual(len(view['models']), 1)
        self.assertIsNone(view['use']['peter'])
        hub.use_model('peter', view['models'][0]['id'])
        self.assertEqual(hub.chat.cfg.provider['model'], 'relay-model')

    def test_make_model_starts_without_a_key_but_the_request_explains_why(self):
        (self.root / '.env').write_text('OTHER_KEY=present\n', encoding='utf-8')
        cfg = load_character(self.root, 'test')
        self.assertEqual(cfg.provider['model'], 'fake-model')
        clients, call = make_model(self.root, cfg)
        with clients, self.assertRaises(UserError) as result:
            call([{'role': 'user', 'content': 'fake'}])
        self.assertIn('API Key', str(result.exception))

    def test_initialization_and_save_do_not_deadlock(self):
        import threading

        cfg = load_character(self.root, 'test')
        barrier = threading.Barrier(4)
        errors = []

        def initialize():
            ModelSettings(self.root, 'test', cfg.models.builtins, cfg.provider_name)

        def save():
            with cfg.models.env_lock, cfg.models.lock:
                cfg.models.save(RELAY)

        def select():
            with cfg.models.env_lock, cfg.models.lock:
                cfg.models.use('peter', 'builtin:fake')

        def repeat(action):
            barrier.wait()
            for _ in range(20):
                try:
                    action()
                except Exception as exc:
                    errors.append(exc)

        workers = [threading.Thread(target=repeat, args=(action,), daemon=True)
                   for action in (initialize, save, select)]
        for worker in workers:
            worker.start()
        barrier.wait()
        for worker in workers:
            worker.join(10)
            self.assertFalse(worker.is_alive(), 'model settings lock deadlocked')
        self.assertEqual(errors, [])

    def test_model_settings_conflict_reloads_output_only_changes_for_the_next_request(self):
        from types import SimpleNamespace

        from veil.core.veil_agent import ActivityState
        from veil.server.local_http import LocalRequestHandler
        from veil.server.web_agent import Hub

        with (self.root / '.env').open('a', encoding='utf-8') as env:
            env.write('OTHER_KEY=fixture-second-provider\n')
        writer = load_character(self.root, 'test')
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        hub = Hub('Test', ActivityState(store.root / 'test' / 'resident-state.json'))
        hub.busy = False
        seen = []


        with _capture_model_requests(seen):
            clients, model = make_model(self.root, cfg)
            with clients:
                hub.chat = Chat(cfg, store, Budget(store), model)
                hub.refresh_models()
                writer.models.save({**RELAY, 'output_limits': {'chat': 500, 'tools': 800}})
                writer.models.use('dream', 'builtin:other')
                def post(path, body):
                    return LocalRequestHandler._post_models(
                        SimpleNamespace(hub=hub), SimpleNamespace(path=path), body)
                result = post('/api/models', {'endpoints': [], 'output_limits': {'chat': 300}})
                self.assertEqual(result.status_code, 409)
                view = json.loads(result.body)['models']
                self.assertEqual(view, hub.models_view)
                self.assertEqual(view['endpoints'][0]['name'], 'relay')
                self.assertEqual(view['use']['dream'], 'builtin:other')
                hub.chat.send('fixture after stale save')
                writer.models.save({'output_limits': {'chat': 650, 'tools': 800}})
                writer.models.use('peter', 'builtin:other')
                result = post('/api/models/use', {'role': 'peter', 'model': 'builtin:fake'})
                self.assertEqual(result.status_code, 409)
                self.assertEqual(json.loads(result.body)['models']['use']['peter'], 'builtin:other')
                hub.chat.send('fixture after stale model switch')
                self.assertEqual(post('/api/models/use', {'role': 'peter', 'model': 'builtin:fake'}).status_code, 200)
        self.assertEqual([_request_payload(r)['max_tokens'] for r in seen], [500, 650])
        self.assertEqual(hub.chat.cfg.provider['model'], 'fake-model')

    def test_key_and_model_save_rolls_back_env_or_settings_failure_before_retry(self):
        cfg = load_character(self.root, 'test')
        env = self.root / '.env'
        before = env.read_bytes()
        for stage in ('_write_env', '_write'):
            with self.subTest(stage=stage):
                with self.assertRaises(OSError), patch.object(cfg.models, stage, side_effect=OSError('fixture write failed')):
                    cfg.models.save(RELAY)
                self.assertEqual(env.read_bytes(), before)
                self.assertFalse(cfg.models.path.exists())
                self.assertFalse(cfg.models.journal.exists())
                self.assertEqual(load_character(self.root, 'test').provider['model'], 'fake-model')
        cfg.models.save(RELAY)
        self.assertIn('sk-fake-relay-1234', env.read_text(encoding='utf-8'))
        self.assertEqual(len(load_character(self.root, 'test').models.public()['endpoints']), 1)

    def test_cleanup_sync_failure_does_not_report_committed_save_as_failed(self):
        cfg = load_character(self.root, 'test')
        from veil.paths import sync_directory

        original = sync_directory
        def fail_cleanup(directory):
            if not cfg.models.journal.exists():
                raise OSError('fictional cleanup sync failure')
            original(directory)
        with patch('veil.core.model_settings.sync_directory', side_effect=fail_cleanup):
            view = cfg.models.save(RELAY)
        self.assertEqual(len(view['endpoints']), 1)
        self.assertEqual(len(load_character(self.root, 'test').models.public()['endpoints']), 1)

    def test_second_instance_model_call_waits_for_shared_env_transaction(self):
        import threading
        first = load_character(self.root, 'test')
        second = load_character(self.root, 'test')
        entered = threading.Event()
        finish = threading.Event()
        called = threading.Event()
        requesting_started = threading.Event()
        errors = []
        original = first.models._write
        def paused_write(data):
            entered.set()
            if not finish.wait(5):
                raise AssertionError('save did not resume')
            original(data)
        def save():
            try:
                first.models.save(RELAY)
            except Exception as exc:
                errors.append(exc)
        def request(call):
            requesting_started.set()
            try:
                call([{'role': 'user', 'content': 'fake'}])
                called.set()
            except Exception as exc:
                errors.append(exc)
        fake = Mock()
        fake.chat.completions.create.return_value.usage.prompt_tokens = 1
        fake.chat.completions.create.return_value.usage.completion_tokens = 1
        fake.chat.completions.create.return_value.choices = [Mock(message=Mock(content='ok'))]
        with patch('openai.OpenAI', return_value=fake):
            _, call = make_model(self.root, second)
            with patch.object(first.models, '_write', side_effect=paused_write):
                saving = threading.Thread(target=save)
                saving.start()
                self.assertTrue(entered.wait(5))
                requesting = threading.Thread(target=request, args=(call,))
                requesting.start()
                self.assertTrue(requesting_started.wait(5))
                self.assertFalse(called.wait(0.1))
                finish.set()
                saving.join(5)
                requesting.join(5)
        self.assertFalse(saving.is_alive())
        self.assertFalse(requesting.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(called.is_set())
        self.assertFalse(first.models.journal.exists())

    def test_interrupted_save_rolls_back_on_restart(self):
        cfg = load_character(self.root, 'test')
        initial_env = (self.root / '.env').read_bytes()
        import base64
        record = {'state': 'prepared', 'env': base64.b64encode(initial_env).decode('ascii'), 'models': None}
        from veil.paths import atomic_write_bytes

        atomic_write_bytes(cfg.models.journal, json.dumps(record).encode())
        (self.root / '.env').write_text('FAKE_KEY=half-new\n', encoding='utf-8')
        cfg.models.path.parent.mkdir(parents=True, exist_ok=True)
        cfg.models.path.write_text('{"use": {"peter": "mabcdef"}}', encoding='utf-8')
        restarted = load_character(self.root, 'test')
        self.assertEqual((self.root / '.env').read_bytes(), initial_env)
        self.assertFalse(cfg.models.path.exists())
        self.assertFalse(cfg.models.journal.exists())
        self.assertEqual(restarted.provider['model'], 'fake-model')

    def test_memory_only_startup_needs_no_mode_or_file_permissions(self):
        from tests.chat_fixture import write_character
        from veil.chat.tool_schemas import current_request_tool_schemas
        from veil.core.veil_agent import prepare_chat

        cfg = write_character(self.root, role='notes', input_tokens=50000,
                              config='[memory]\nenabled=true\nmodel="fake-embedding"\ninput_cny_per_million="0"')
        store = Store(self.root / 'data')
        connect, enabled = prepare_chat(self.root, cfg, store, Budget(store))
        self.assertTrue(enabled)
        with connect() as chat:
            self.addCleanup(chat.mcp_services.close)
            offered = {s['function']['name'] for s in current_request_tool_schemas(chat)}
            self.assertTrue({'hold', 'recall', 'read_memory'} <= offered)
            self.assertFalse({'scribble', 'shell'} & offered)

    def test_retired_background_selection_disappears_on_normal_save(self):
        from veil.core.veil_agent import memory_available, prepare_chat
        cfg, model_id = self.add_relay()
        cfg.models.use('peter', model_id)
        save_role_options(cfg.models, 'peter', {'reasoning_effort': 'high'})
        path = cfg.models.path
        data = json.loads(path.read_bytes())
        expected = cfg.models.public()
        expected.pop('revision')
        data['use']['background'] = True
        path.write_text(json.dumps(data), encoding='utf-8')
        original = path.read_bytes()
        cfg = load_character(self.root, 'test')
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual((cfg.provider_name, cfg.provider['model']), ('relay', '[k]fake-sonnet'))
        actual = cfg.models.public()
        actual.pop('revision')
        self.assertEqual(actual, expected)
        self.assertNotIn('background', actual['use'])
        cfg.memory['enabled'] = True
        self.assertTrue(memory_available(cfg))
        store = Store(self.root / 'data')
        with patch('veil.core.veil_agent.make_model', wraps=make_model) as clients:
            prepare_chat(self.root, cfg, store, Budget(store))
        clients.assert_called_once_with(self.root, cfg)
        cfg.models.use('dream', 'builtin:other')
        cfg.models.save({'output_limits': {'chat': 400}})
        saved = json.loads(path.read_bytes())
        self.assertNotIn('background', saved['use'])
        self.assertEqual(saved['route_request_options'], data['route_request_options'])
        self.assertEqual(load_character(self.root, 'test').models.primary_id('dream'), 'builtin:other')
        self.assertEqual(cfg.models.limits(), (Decimal('30'), Decimal('600')))

    def test_deleted_model_falls_back_to_character_default(self):
        cfg, model_id = self.add_relay()
        cfg.models.use('peter', model_id)
        cfg.models.save({'endpoints': [], 'models': [], 'limits': {}})
        self.assertNotIn('VEIL_KEY_', (self.root / '.env').read_text(encoding='utf-8'))
        cfg = load_character(self.root, 'test')
        self.assertEqual(cfg.provider['model'], 'fake-model')

    def test_per_call_price_is_charged_flat(self):
        cfg, model_id = self.add_relay()
        cfg.models.use('peter', model_id)
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        budget = Budget(store)
        model = Mock(return_value=('A fictional reply', 30000, 40, 0))
        Chat(cfg, store, budget, model).send('虚构消息')
        settles = [row for row in store.read('costs.jsonl') if row['type'] == 'settle']
        self.assertEqual([Decimal(row['amount']) for row in settles], [Decimal('0.06')])
        stamp = budget.clock()
        for request_id, accounting in [('not-sent', 'request-not-sent'), ('translation', 'bubble-translation')]:
            store.append('costs.jsonl', {'type': 'reserve', 'id': request_id, 'period': stamp,
                                        'model': 'excluded-model', 'accounting': accounting, 'amount': '1'})
            store.append('costs.jsonl', {'type': 'settle', 'id': request_id,
                                        'accounting': accounting, 'amount': '0'})
        self.assertEqual(budget.cost_lines(stamp=stamp)[2], '今天按模型：[k]fake-sonnet ¥0.0600（1 次）')

    def test_background_route_and_charge_are_frozen_until_the_next_request(self):
        from veil.core.model_settings import request_config
        cfg, relay = self.add_relay()
        store = Store(self.root / 'data')
        budget = Budget(store)
        calls = []

        def model(*args, **kwargs):
            calls.append(kwargs['_provider']['model'])
            if len(calls) == 1:
                cfg.models.use('dream', relay)
            return 'OK', 100, 20, 0

        model.raw = lambda *a, **kw: model(*a, **kw)
        for _ in range(2):
            budget.request_model(request_config(cfg, 'dream', 256), model,
                                 [{'role': 'user', 'content': 'test'}], role='dream',
                                 category='memory', accounting='memory')
        self.assertEqual(calls, ['fake-model', '[k]fake-sonnet'])
        charges = [Decimal(r['amount']) for r in store.read('costs.jsonl') if r['type'] == 'settle']
        self.assertEqual(charges, [Decimal('0.00036'), Decimal('0.06')])
        self.assertEqual(budget.totals()[2], 0)

    def test_switch_applies_on_next_request_and_hits_the_relay(self):
        cfg, model_id = self.add_relay()
        requests = []


        store = Store(self.root / 'data')
        with _capture_model_requests(requests):
            clients, model = make_model(self.root, cfg)
            with clients:
                chat = Chat(cfg, store, Budget(store), model)
                chat.send('第一句')
                first_settlement = [row for row in store.read('costs.jsonl')
                                    if row.get('type') == 'settle' and 'prompt_tokens' in row][-1]
                self.assertIs(first_settlement['cache_reported'], False)
                cfg.models.use('peter', model_id)
                chat.send('第二句')
        first, second = requests
        self.assertEqual(str(first.url), 'https://example.invalid/v1/chat/completions')
        self.assertEqual(first.headers['authorization'], 'Bearer fake')
        self.assertEqual(str(second.url), 'https://relay.invalid/v1/chat/completions')
        self.assertEqual(second.headers['authorization'], 'Bearer sk-fake-relay-1234')
        body = _request_payload(second)
        self.assertEqual(body['model'], '[k]fake-sonnet')
        self.assertNotIn('thinking', body)
        self.assertIn('model "[k]fake-sonnet"', body['messages'][1]['content'])
        models = [row['model'] for row in store.read('costs.jsonl') if row['type'] == 'reserve']
        self.assertEqual(models, ['fake-model', '[k]fake-sonnet'])
        view = cfg.models.public()
        updated = [{**view['endpoints'][0], 'name': 'Renamed'}]
        cfg.models.save({'endpoints': updated, 'models': [m for m in view['models'] if not m['builtin']]})
        routes = chat.model_router.inspect_state(cfg, chat.budget)['candidates']
        route = next(r for r in routes if r['id'] == model_id)
        self.assertEqual(route['pricing']['today_spend_cny'], '0.06')

    def test_switch_sends_only_the_actual_route_options(self):
        cfg, relay = self.add_relay()
        settings = cfg.models
        settings.use('peter', relay)
        vendor = {'extra_body': {'reasoning_effort': 'low', 'relay_mode': 'fixture'},
                  'extra_headers': {'X-Route': 'fixture'}}
        desktop = {'reasoning_effort': 'high', 'max_tokens': 42, 'temperature': 0.4, 'top_p': 0.7, **vendor}
        save_fallbacks(settings, ['builtin:fake'])
        save_role_options(settings, 'peter', desktop)
        self.assertEqual(settings.authorized_candidates()[1]['provider']['_request_options'], {'max_tokens': 42})

        requests = []
        store = Store(self.root / 'data')
        with _capture_model_requests(requests):
            clients, model = make_model(self.root, cfg)
            with clients:
                chat = Chat(cfg, store, Budget(store), model)
                chat.send('fixture A')
                settings.use('peter', 'builtin:fake')
                chat.send('fixture B')
                save_role_options(settings, 'peter', {'max_tokens': 42, 'reasoning_effort': 'medium'})
                chat.send('fixture C')
                settings.use('peter', relay)
                settings.reload()
                chat.send('fixture D')

        first, default, configured, restored = map(_request_payload, requests)
        for request in (first, restored):
            self.assertEqual(request['reasoning_effort'], 'high')
            self.assertNotIn('thinking', request)
            self.assertEqual(request['relay_mode'], 'fixture')
            self.assertEqual(request['temperature'], 0.4)
            self.assertEqual(request['top_p'], 0.7)
        self.assertNotIn('reasoning_effort', default)
        self.assertNotIn('relay_mode', default)
        self.assertNotIn('temperature', default)
        self.assertNotIn('top_p', default)
        self.assertNotIn('X-Route', requests[1].headers)
        self.assertEqual(configured['reasoning_effort'], 'medium')
        self.assertEqual(default['max_tokens'], 42)
        self.assertEqual(settings.public()['request_options']['peter'], desktop)
        with chat.life_records.transaction() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM undo').fetchone())

    def test_old_options_require_offline_conversion_without_rewriting_config(self):
        cfg, relay = self.add_relay()
        settings = cfg.models
        settings.use('peter', relay)
        save_role_options(settings, 'peter', {'reasoning_effort': 'high'})
        raw = json.loads(settings.path.read_text(encoding='utf8'))
        route, options = next(iter(raw['route_request_options']['peter'].items()))
        old_key = json.dumps(json.loads(route)[:3], separators=(',', ':'))
        cases = [
            ({**raw, 'route_request_options': {'peter': {old_key: options}}}, '41d7e65b'),
            ({**raw, 'request_options': {'peter': {'reasoning_effort': 'low'}}}, '41d7e65b'),
            ({**raw, 'request_options': {'background': {'temperature': 0.4}}}, '用途无效'),
            ({**raw, 'route_request_options': {'background': {'legacy-key': options}}}, '专属请求参数格式无效'),
        ]
        for old, error in cases:
            original = json.dumps(old).encode('utf-8')
            settings.path.write_bytes(original)
            with self.assertRaisesRegex(SettingsError, error):
                settings.reload()
            self.assertEqual(settings.path.read_bytes(), original)

    def test_scoped_options_stay_on_original_route_when_model_row_is_reused(self):
        cfg, relay = self.add_relay()
        settings = cfg.models
        settings.use('peter', relay)
        save_role_options(settings, 'peter', {'reasoning_effort': 'high', 'temperature': 0.4, 'max_tokens': 42})
        raw = json.loads(settings.path.read_text(encoding='utf8'))
        settings.reload()
        before = settings.public()
        original_model = raw['models'][0]['model']
        raw['models'][0]['model'] = 'new-gemini'
        payload = {'endpoints': raw['endpoints'], 'models': raw['models']}
        stale = {'role_options': {'role': 'peter', 'model': relay, 'previous': before['request_options']['peter'],
                                  'values': {'reasoning_effort': 'max'}}}
        self.assertEqual(settings.save(payload)['request_options']['peter'], {'max_tokens': 42})
        with self.assertRaises(SettingsConflict):
            settings.save(stale)
        self.assertEqual(load_character(self.root, 'test').models.public()['request_options']['peter'],
                         {'max_tokens': 42})
        payload['models'][0]['model'] = original_model
        self.assertEqual(settings.save(payload)['request_options']['peter'],
                         {'temperature': 0.4, 'reasoning_effort': 'high', 'max_tokens': 42})

    def test_limits_only_save_keeps_configuration_and_selection(self):
        # Ticket 456 review: the budget workspace posts only limits; it must not wipe the rest.
        cfg, model_id = self.add_relay()
        cfg.models.use('peter', model_id)
        before = cfg.models.public()
        view = cfg.models.save({'limits': {'daily_cny': '11', 'monthly_cny': '26'}})
        self.assertEqual(['relay'], [row['name'] for row in view['endpoints']])
        self.assertIn(model_id, [row['id'] for row in view['models']])
        self.assertEqual(model_id, view['use']['peter'])
        self.assertEqual({'daily_cny': '11', 'monthly_cny': '26'}, view['limits'])
        self.assertEqual([row['id'] for row in before['endpoints']], [row['id'] for row in view['endpoints']])
        self.assertIn('sk-fake-relay-1234', (self.root / '.env').read_text(encoding='utf-8'))
        with self.assertRaises(SettingsError):
            cfg.models.save({'limits': {'daily_cny': '50', 'monthly_cny': '20'}})
        with self.assertRaises(SettingsError):
            cfg.models.save({'limits': {'daily_cny': 'abc'}})

    def test_advanced_options_and_presets_persist_and_reject_credentials(self):
        cfg = load_character(self.root, 'test')
        options = {'temperature': 0.4, 'top_p': 0.8, 'max_tokens': 30,
                   'extra_body': {'vendor_mode': 'fast', 'thinking': {'budget_tokens': 500}}, 'extra_headers': {'X-Route': 'test'}}
        cfg.models.save({'presets': {'日常': options}})
        view = save_role_options(cfg.models, 'peter', options)
        self.assertEqual(view['request_options']['peter'], options)
        self.assertEqual(load_character(self.root, 'test').models.public()['presets']['日常'], options)
        for invalid in ({'max_tokens': 2000001}, {'temperature': 3}, {'reasoning_effort': 'made-up'},
                        {'extra_body': {'api_key': 'oops'}}, {'extra_body': {'n': 3}},
                        {'extra_body': {'thinking': {'api_key': 'oops'}}},
                        {'extra_body': {'thinking': {'budget_tokens': 'not an int'}}},
                        {'extra_headers': {'Authorization': 'Bearer secret'}}):
            with self.subTest(invalid=invalid), self.assertRaises(SettingsError):
                save_role_options(cfg.models, 'peter', invalid)
        save_role_options(cfg.models, 'peter', {})
        self.assertEqual(load_character(self.root, 'test').models.public()['request_options'], {})

    def test_legacy_tool_mark_does_not_break_model_settings(self):
        cfg = load_character(self.root, 'test')
        cfg.models.save({'builtin_overrides': {'fake': {'model': 'fixture-model'}}})
        path = self.root / 'data' / 'test' / 'models.json'
        raw = json.loads(path.read_text(encoding='utf-8'))
        raw['builtin_overrides']['fake']['supports_tools'] = False
        path.write_text(json.dumps(raw), encoding='utf-8')
        old_file = path.read_bytes()

        reopened = load_character(self.root, 'test')
        view = reopened.models.public()
        self.assertEqual(view['builtin_overrides']['fake'], {'model': 'fixture-model'})
        self.assertTrue(all('supports_tools' not in model for model in view['models']))
        self.assertEqual(path.read_bytes(), old_file)
        with self.assertRaises(SettingsError):
            reopened.models.save({'builtin_overrides': {'fake': {'supports_tools': False}}})
        reopened.models.save({'limits': {'daily_cny': '11'}})
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['builtin_overrides'],
                         {'fake': {'model': 'fixture-model'}})

    def test_builtin_model_and_reply_limits_are_editable_and_survive_restart(self):
        cfg = load_character(self.root, 'test')
        before = cfg.models.public()
        builtin = next(row for row in before['models'] if row['id'] == 'builtin:fake')
        self.assertEqual(builtin['max_input_tokens'], 6000)
        self.assertEqual(before['output_limits']['chat'], 50)
        edited = {'model': 'fake-large', 'base_url': 'https://relay.invalid/v1',
                  'thinking': 'disabled', 'max_input_tokens': 120000, 'max_output_tokens': 12000,
                  'input_cny_per_million': '3', 'cached_input_cny_per_million': '1',
                  'output_cny_per_million': '9', 'reasoning_field': 'reasoning',
                  'input_modalities': ['text', 'image']}
        view = cfg.models.save({'builtin_overrides': {'fake': edited},
                                'builtin_keys': {'fake': 'sk-isolated-test-key'},
                                'output_limits': {'chat': 4096, 'tools': 6000}})
        self.assertEqual(view['output_limits'], {'chat': 4096, 'tools': 6000})
        self.assertNotIn('sk-isolated-test-key', (self.root / 'data' / 'test' / 'models.json').read_text(encoding='utf-8'))
        self.assertNotIn('sk-isolated-test-key', json.dumps(view))
        self.assertIn('FAKE_KEY', (self.root / '.env').read_text(encoding='utf-8'))
        self.assertIn('sk-isolated-test-key', (self.root / '.env').read_text(encoding='utf-8'))
        restarted = load_character(self.root, 'test')
        self.assertEqual(restarted.max_output_tokens, 4096)
        self.assertEqual(restarted.provider['model'], 'fake-large')
        self.assertEqual(restarted.provider['base_url'], 'https://relay.invalid/v1')
        self.assertEqual(restarted.provider['max_input_tokens'], 120000)
        self.assertEqual(restarted.provider['output_cny_per_million'], Decimal(9))
        self.assertEqual(restarted.provider['api_key_env'], 'FAKE_KEY')
        self.assertEqual(restarted.provider['reasoning_field'], 'reasoning')
        self.assertEqual(restarted.provider['input_modalities'], ['text', 'image'])
        for bad in ({'max_input_tokens': 0}, {'base_url': 'http://unsafe.invalid'},
                    {'api_key_env': 'OTHER_KEY'}, {'cached_input_cny_per_million': '99'},
                    {'reasoning_field': 'unknown'}, {'input_modalities': ['image']}):
            with self.subTest(bad=bad), self.assertRaises(SettingsError):
                restarted.models.save({'builtin_overrides': {'fake': bad}})
        restarted.models.save({'builtin_overrides': {}, 'output_limits': {}})
        reset = load_character(self.root, 'test')
        self.assertEqual(reset.provider['model'], 'fake-model')
        self.assertEqual(reset.max_output_tokens, 50)

    def test_builtin_limits_apply_to_live_chat_budget_and_next_request(self):
        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        hub = Hub('Test', ActivityState(store.root / 'test' / 'resident-state.json'),
                  media_root=store.root / 'test' / 'media')
        hub.chat = Chat(cfg, store, Budget(store), Mock())
        hub.busy = False
        hub.save_models({'output_limits': {'chat': 4000, 'tools': 6000},
                         'builtin_overrides': {'fake': {'max_input_tokens': 120000,
                                                        'max_output_tokens': 12000,
                                                        'output_cny_per_million': '9'}}})
        self.assertEqual(hub.chat.cfg.max_output_tokens, 4000)
        self.assertEqual(hub.chat.cfg.provider['max_input_tokens'], 120000)
        self.assertEqual(hub.chat.cfg.provider['output_cny_per_million'], Decimal(9))
        request_id, amount = hub.chat.budget.reserve(hub.chat.cfg)
        self.assertGreater(amount, Decimal('0.27'))
        self.assertTrue(request_id)
        requests = []

        with _capture_model_requests(requests):
            clients, model = make_model(self.root, hub.chat.cfg)
            with clients:
                model([{'role': 'user', 'content': 'test'}])
        self.assertEqual(_request_payload(requests[0])['max_tokens'], 4000)
        hub.use_model('peter', 'builtin:other')
        self.assertEqual(hub.chat.cfg.max_output_tokens, 4000)
        hub.save_models({'output_limits': {'chat': 500, 'tools': 800}})
        restarted = load_character(self.root, 'test')
        self.assertEqual(restarted.max_output_tokens, 500)
        self.assertEqual(hub.chat.cfg.max_output_tokens, restarted.max_output_tokens)

    def test_advanced_options_reach_the_selected_purpose_request(self):
        cfg = load_character(self.root, 'test')
        save_role_options(cfg.models, 'peter', {'temperature': 0.3, 'top_p': 0.9,
            'max_tokens': 25, 'reasoning_effort': 'xhigh', 'extra_body': {'vendor_mode': 'fast'},
            'extra_headers': {'X-Route': 'local'}})
        save_role_options(cfg.models, 'autonomy', {'temperature': 0.7})
        seen = []

        with _capture_model_requests(seen):
            clients, model = make_model(self.root, cfg)
            with clients:
                model([{'role': 'user', 'content': 'test'}])
                model([{'role': 'user', 'content': 'test'}], _purpose='autonomy')
                model([{'role': 'user', 'content': 'test'}], _purpose='autonomy', max_tokens=777)
        first, background, explicit = map(_request_payload, seen)
        self.assertEqual(seen[0].headers['x-route'], 'local')
        self.assertEqual((first['temperature'], first['top_p'], first['max_tokens']), (0.3, 0.9, 25))
        self.assertEqual(first['vendor_mode'], 'fast')
        self.assertEqual(first['reasoning_effort'], 'xhigh')
        self.assertEqual(background['temperature'], 0.7)
        self.assertNotIn('vendor_mode', background)
        self.assertNotIn('reasoning_effort', background)
        self.assertEqual(explicit['max_tokens'], 777)

    def test_settings_page_requests_save_switch_and_never_return_the_key(self):
        import urllib.error
        import urllib.request

        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub, start_server
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        hub = Hub('Test', ActivityState(store.root / 'test' / 'resident-state.json'),
                  media_root=store.root / 'test' / 'media')
        hub.chat = Chat(cfg, store, Budget(store), Mock(return_value=('A fictional reply', 100, 20, 10)))
        hub.refresh_models()
        server = start_server(hub, 'fake-token', 0)
        port = server.server_address[1]
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def call(path, body=None):
            request = urllib.request.Request(f'http://127.0.0.1:{port}{path}',
                headers={'X-Token': 'fake-token', 'Content-Type': 'application/json'},
                data=None if body is None else json.dumps(body).encode())
            try:
                with urllib.request.urlopen(request, timeout=5) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read() or b'{}')

        status, data = call('/api/models', {'endpoints': [{'name': 'relay', 'base_url': 'ftp://x'}]})
        self.assertEqual(status, 400)
        self.assertIn('https://', data['message'])
        self.assertEqual(call('/api/models', {'endpoints': [{'name': 'relay', 'base_url': 'https://relay.invalid/v1'}]})[0], 400)
        status, data = call('/api/models', RELAY)
        self.assertEqual(status, 200)
        endpoint = data['models']['endpoints'][0]['id']
        relay_models = {'data': [
            {'id': 'gpt-5-mini', 'owned_by': 'openai',
             'context_window': 1_048_576, 'max_output_tokens': 48_576},
            {'id': '[k]fake-sonnet', 'owned_by': 'anthropic', 'context_window': 1_000_000},
            {'id': 'gpt-5-mini', 'owned_by': 'openai'},
        ]}
        path = '/api/models/fetch'
        with patch('httpx.get', side_effect=[httpx.Response(200, json=relay_models),
                                              httpx.Response(404, text='not found')]) as relay:
            status, fetched = call(path, {'endpoint_id': endpoint})
            self.assertEqual((status, fetched['ok']), (200, True))
            self.assertEqual(fetched['models'], [
                {'id': '[k]fake-sonnet', 'owned_by': 'anthropic'},
                {'id': 'gpt-5-mini', 'owned_by': 'openai',
                 'max_input_tokens': 1_000_000, 'max_output_tokens': 48_576},
            ])
            status, unavailable = call(path, {'endpoint_id': endpoint})
            self.assertEqual(status, 400)
            self.assertIn('不支持 /models', unavailable['message'])
            self.assertEqual(relay.call_count, 2)
            for request in relay.call_args_list:
                self.assertEqual(request.args[0], 'https://relay.invalid/v1/models')
                self.assertEqual(request.kwargs['headers']['Authorization'], 'Bearer sk-fake-relay-1234')
                self.assertIs(request.kwargs['follow_redirects'], False)
        status, data = call('/api/models', {
            'endpoints': [{'id': endpoint, 'name': 'relay', 'base_url': 'https://relay.invalid/v1'}],
            'models': [{'endpoint': endpoint, 'model': '[k]fake-sonnet', 'billing': 'call', 'cny_per_call': '0.06'}],
            'limits': {'daily_cny': '30', 'monthly_cny': '600'}})
        self.assertEqual(status, 200)
        self.assertEqual((hub.chat.budget.daily, hub.chat.budget.monthly), (Decimal('30'), Decimal('600')))
        model_id = next(m['id'] for m in data['models']['models'] if not m['builtin'])
        status, data = call('/api/models/use', {'role': 'peter', 'model': model_id})
        self.assertEqual((status, data['models']['use']['peter']), (200, model_id))
        self.assertEqual(hub.chat.cfg.provider['model'], '[k]fake-sonnet')
        status, data = call('/api/models/use', {'role': 'background', 'model': model_id})
        self.assertEqual(status, 400)
        self.assertNotIn('background', hub.chat.cfg.models.public()['use'])
        status, events = call('/api/events?after=0')
        self.assertEqual(events['models']['use']['peter'], model_id)
        key = 'sk-fake-relay-1234'
        self.assertNotIn(key, json.dumps(events))
        self.assertNotIn(key, cfg.models.path.read_text(encoding='utf-8'))
        env = (self.root / '.env').read_text(encoding='utf-8')
        self.assertIn(key, env)
        self.assertIn('FAKE_KEY=fake', env)
        self.assertNotIn('key_hint', events['models']['endpoints'][0])

    def test_fetch_models_does_not_reuse_saved_key_for_an_edited_url(self):
        import httpx
        models = load_character(self.root, 'test').models
        view = models.save({'endpoints': [{'name': 'relay', 'base_url': 'https://relay.invalid/v1',
                                          'key': 'fixture-old-key'}], 'models': []})
        endpoint_id = view['endpoints'][0]['id']
        with patch('httpx.get', return_value=httpx.Response(200, json={'data': [{'id': 'model-a'}]})) as get:
            with self.assertRaisesRegex(SettingsError, '接口地址已变更'):
                models.fetch_models(endpoint_id=endpoint_id, base_url='https://other.invalid/v1')
            get.assert_not_called()

            changed_endpoint = {'id': endpoint_id, 'name': 'relay', 'base_url': 'https://other.invalid/v1'}
            with self.assertRaisesRegex(SettingsError, '接口地址已变更'):
                models.save({'endpoints': [changed_endpoint], 'models': []})
            self.assertEqual(models.public()['endpoints'][0]['base_url'], 'https://relay.invalid/v1')

            models.fetch_models(endpoint_id=endpoint_id, base_url='https://relay.invalid/v1/models')
            self.assertEqual(get.call_args.kwargs['headers']['Authorization'], 'Bearer fixture-old-key')

            models.fetch_models(endpoint_id=endpoint_id, base_url='https://other.invalid/v1',
                                key='fixture-new-key')
            self.assertEqual(get.call_args.args[0], 'https://other.invalid/v1/models')
            self.assertEqual(get.call_args.kwargs['headers']['Authorization'], 'Bearer fixture-new-key')

    def test_protocol_options_use_rollback_safe_storage_and_recover_failed_save(self):
        models = self.add_relay()[0].models
        view = models.public()
        custom = {**models.data['models'][0], 'requires_user_wake': True}
        models.save({
            'endpoints': [{k: v for k, v in x.items() if k in ('id', 'name', 'base_url')}
                          for x in view['endpoints']],
            'models': [custom],
            'builtin_overrides': {'other': {'requires_user_wake': False}},
        })
        saved = models.path.read_bytes()
        self.assertIn(b'requires_user_wake', saved)
        with patch.object(models, '_write', side_effect=OSError('fixture write failed')):
            with self.assertRaises(OSError):
                models.save({'builtin_overrides': {}})
        self.assertEqual(models.path.read_bytes(), saved)
        models = load_character(self.root, 'test').models
        self.assertIs(models._provider(models.data, 'builtin:other')['requires_user_wake'], False)
        self.assertIs(models._provider(models.data, custom['id'])['requires_user_wake'], True)
        models.save({'builtin_overrides': {}})
        self.assertNotIn('requires_user_wake', load_character(self.root, 'test').models.data['builtin_overrides'].get('other', {}))

    def test_separate_autonomy_model_uses_its_own_output_limit(self):
        (self.root / '.env').write_text('FAKE_KEY=fake\nOTHER_KEY=other\n', encoding='utf-8')
        cfg = load_character(self.root, 'test')
        cfg.models.save({
            'builtin_overrides': {
                'fake': {'max_output_tokens': 12000},
                'other': {'max_output_tokens': 2400},
            },
        })
        cfg.models.use('peter', 'builtin:fake')
        cfg.models.use('autonomy', 'builtin:other')
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        requests = []
        with _capture_model_requests(requests):
            clients, model = make_model(self.root, cfg)
            with clients:
                chat = Chat(cfg, store, Budget(store), model)
                chat.send('wake', autonomy=True)
        self.assertEqual(_request_payload(requests[0])['max_tokens'], 2400)
        self.assertEqual(chat.cfg.max_output_tokens, 12000)

    def test_saving_endpoint_while_busy_does_not_reject_unchanged_effective_output_limits(self):
        from veil.server.web_agent import Hub
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        hub = Hub('Test', None, data_root=self.root / 'data', config_root=self.root)
        hub.chat = Chat(cfg, store, Budget(store), Mock())
        hub.busy = True
        view = cfg.models.public()
        result = hub.save_models({
            'endpoints': [{'name': 'relay', 'base_url': 'https://relay.invalid/v1', 'key': 'sk-relay-999'}],
            'models': [],
            'limits': view['limits'],
            'presets': view['presets'],
            'builtin_overrides': view['builtin_overrides'],
            'output_limits': view['output_limits'],
        })
        self.assertEqual(len(result['endpoints']), 1)


if __name__ == '__main__':
    unittest.main()


class ProviderErrorTests(unittest.TestCase):
    def test_failure_says_status_and_logs_redacted_detail(self):
        import tempfile as _tempfile

        from veil.core.agent_types import UserError
        tmp = _tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / 'characters' / 'test').mkdir(parents=True)
        (root / 'persona').mkdir()
        (root / 'persona' / 'test.md').write_text('Fictional', encoding='utf-8')
        (root / 'characters' / 'test' / 'character.toml').write_text(TOML, encoding='utf-8')
        cfg = load_character(root, 'test')
        store = Store(root / 'data')

        class FakeStatusError(Exception):
            status_code = 401
            message = 'Invalid token sk-abcdef123456 for model'

        chat = Chat(cfg, store, Budget(store), Mock(side_effect=FakeStatusError()))
        with self.assertRaises(UserError) as result:
            chat.send('虚构消息')
        self.assertIn('HTTP 401', str(result.exception))
        self.assertNotIn('Invalid token', str(result.exception))
        rows = store.read('test/provider-errors.jsonl')
        self.assertEqual(rows[0]['status'], 401)
        self.assertIn('sk-***', rows[0]['detail'])
        self.assertNotIn('abcdef123456', rows[0]['detail'])
