import json
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from openai import OpenAI

from tests.chat_fixture import (
    ModelCase,
    completion_json,
    provider_toml,
    save_fallbacks,
    save_role_options,
)
from tests.file_tool_fixture import file_tool_options
from veil.autonomy.autonomy import AutonomyController
from veil.chat import reply_cadence
from veil.chat import tool_schemas as chat_tools
from veil.chat.turn import BackgroundContext
from veil.core.agent_types import (
    BudgetExceeded,
    RequestFailed,
    RequestNotSent,
    TruncatedToolResult,
    UserError,
)
from veil.core.budget import Budget
from veil.core.model_client import ProviderHTTPError, SubscriptionLimit
from veil.core.model_settings import PLAN_PROTOCOL, PLAN_URL, request_config
from veil.core.veil_agent import Chat, make_model, run_chat
from veil.server.chat_timeline import post_message_action
from veil.server.web_agent import ChatAction, Hub
from veil.system import ledger_recovery
from veil.system.ledger_recovery import Store
from veil.tools import user_notices

CHARACTER_TOML = '''name = "Peter"
provider = "primary"
persona = "persona/test.md"
max_output_tokens = 128
'''


def _provider(name, label, key, model, price, cached, output, images=True):
    return provider_toml(name, model, f'{key}.example.invalid', f'{key.upper()}_KEY',
                         (price, cached, output), label=label, images=images)


CHARACTER_TOML += ''.join([
    _provider('primary', 'Primary Model', 'primary', 'fake-primary', 2, 1, 8),
    _provider('backup', 'Backup Model', 'backup', 'fake-backup', 1, 0.5, 4),
    _provider('keyed_unauth', 'Keyed Unauthorized', 'unauth', 'fake-unauth', 1, 0.5, 4),
    _provider('unknown_caps', 'Unknown Caps', 'unknown', 'fake-unknown-caps', 1, 0.5, 4, images=False),
    _provider('expensive', 'Expensive Model', 'expensive', 'fake-expensive', 9000, 4500, 9000),
]) + '''
[tools]
enabled = true
max_steps = 6
max_output_tokens = 128
'''


def _reply(req, text='', *, tool_calls=None, **usage):
    return httpx.Response(200, json=completion_json(req['model'], text, tool_calls, **usage))


def _error(status=503, message='offline'):
    return httpx.Response(status, json={'error': {'message': message}})


def _write_note():
    return _tool_call('write', 'scribble', {'path': 'note.txt', 'content': 'hello'})


def _reasoning_cutoff(model, field, *, completion_tokens):
    result = completion_json(model, completion_tokens=completion_tokens)
    choice, = result['choices']
    choice['finish_reason'] = 'length'
    choice['message'][field] = 'Fictional interrupted reasoning, not a reply.'
    return httpx.Response(200, json=result)


def _run_inputs(chat, *actions):
    inputs, output = iter((*actions, '/quit')), []
    run_chat(chat, lambda _: next(inputs), output.append, drop=lambda: False, start_notes=False)
    return output


def _tool_call(call_id, name, arguments):
    return dict(id=call_id, type='function', function=dict(name=name, arguments=json.dumps(arguments, ensure_ascii=False)))


def _tool_reply(req, call_id, name, arguments):
    return _reply(req, tool_calls=[_tool_call(call_id, name, arguments)])


def resume_claimed(chat, task, output, *, runner=None):
    chat.paused_tasks.resume(chat, task, output, runner, reply_cadence.resume_receipt)


class FakeTools:
    """Minimal workspace tool stub recording side-effect invocations."""

    def __init__(self):
        self.tools = [
            SimpleNamespace(name='scribble', description='Write a workspace file.',
                            inputSchema={'type': 'object', 'properties': {
                                'path': {'type': 'string'}, 'content': {'type': 'string'}},
                                'required': ['path', 'content']}),
        ]
        self.capability_event = None
        self.capability_event_model = None
        self.description = 'Tools available.'
        self.invocations = []
        self.next_state = '成功'

    def begin_request(self, autonomy=False):
        pass

    def preview_summary(self, name, args):
        return str(args.get('path') or name)

    def invoke(self, name, args, approval=None, **_kwargs):
        self.invocations.append((name, dict(args)))
        if self.next_state == '结果未知':
            return 'Write timed out after dispatch; outcome unknown.', '结果未知', str(args.get('path') or name)
        return f"Wrote {args.get('path')}", '成功', str(args.get('path') or name)


class G202ModelRoutingTests(ModelCase):
    character_toml = CHARACTER_TOML
    persona = 'Test persona: concise companion.'
    keys = ''.join(f'{k.upper()}_KEY=sk-{k}-test\n' for k in ('primary', 'backup', 'unauth', 'unknown', 'expensive'))

    def setUp(self):
        super().setUp()
        self.now_dt = datetime.fromisoformat('2026-12-07T15:00:00+08:00')

    def _write_character(self, content):
        self.character.write_text(content, encoding='utf-8')

    def _primary_provider(self, model, url='https://primary.example.invalid/v1', *options):
        fields = '\n'.join((f'model = "{model}"', *options))
        self._write_character(CHARACTER_TOML.replace('model = "fake-primary"', fields)
                              .replace('https://primary.example.invalid/v1', url))

    def _advance(self, seconds):
        self.now_dt += timedelta(seconds=seconds)

    def sent_models(self):
        return [r['model'] for r in self.calls]

    def _transport(self, request):
        body = json.loads(request.content)
        entry = {**body, 'url': str(request.url), 'auth': request.headers.get('authorization', ''),
                 'effort': body.get('reasoning_effort'), 'seed': body.get('seed'),
                 'tools': body.get('tools'), 'thinking': body.get('thinking')}
        self.calls.append(entry)
        return self.handlers[body['model']](entry)

    def _openai(self, **kwargs):
        kwargs['http_client'] = httpx.Client(transport=httpx.MockTransport(self._transport))
        return OpenAI(**kwargs)

    def _make_chat(self, handlers=None, *, authorized=('builtin:backup',), daily=Decimal('10'),
                   tools=None, plain=False, real_files=False, data_dir='data'):
        if handlers is not None:
            self.calls = []
            self.handlers = dict.fromkeys(('fake-primary', 'fake-backup'), handlers) if callable(handlers) else handlers
        cfg = self.load()
        if authorized is not None:
            save_fallbacks(cfg.models, authorized)
        store = Store(self.root / data_dir)
        budget = Budget(store, daily=daily, monthly=Decimal('300'), clock=lambda: self.now_dt.isoformat())
        budget.bind_model_settings(cfg.models)
        if daily != Decimal('10'):
            cfg.models.save({'limits': {'daily_cny': str(daily), 'monthly_cny': '300'}})
        options = {'tools': None if plain else tools or FakeTools()}
        if real_files:
            from veil.tools.tools_agent import FilesystemTools
            options = file_tool_options(FilesystemTools(self.root, cfg, store))
        with patch('openai.OpenAI', side_effect=self._openai):
            clients, model = make_model(self.root, cfg)
        self.addCleanup(clients.close)
        chat = Chat(cfg, store, budget, model, output=lambda *_: None, **options)
        chat.model_router.clock = lambda: self.now_dt
        return chat

    def _offline_chat(self, text, **options):
        def recover():
            self.handlers = dict.fromkeys(self.handlers, lambda req: _reply(req, text))

        return self._make_chat(lambda _: _error(), **options), recover

    def _priced_chat(self, respond, *, cap='10', alias=False, data_dir='data'):
        handlers = dict.fromkeys(('standard', 'large', 'quota'), respond)
        hub = self.hub(self._make_chat(handlers, authorized=(), daily=Decimal(cap), data_dir=data_dir))
        ep = hub.save_models({'endpoints': [{'name': 'fixture', 'base_url': 'https://fixture.invalid/v1',
                                             'key': 'fixture'}], 'models': []})['endpoints'][0]
        models = [dict(endpoint=ep['id'], model=name, label=name, max_input_tokens=64000,
                       billing='call' if price else 'subscription', cny_per_call=str(price))
                  for name, price in [('standard', 1), ('large', 2), ('quota', 0)]]
        if alias:
            models.append(dict(models[0], label='alias'))
        saved = hub.save_models({'endpoints': [ep], 'models': models})
        ids = {m['label']: m['id'] for m in saved['models'] if not m['builtin']}
        hub.use_model('peter', ids['standard'])
        return hub, ids

    def _authorize(self, hub, *ids):
        for mid in ids:
            hub.save_models({'fallback': {'id': mid, 'enabled': True}})

    def _writing_chat(self, cap='10', *, switch=False):
        def respond(req):
            if len(self.calls) == 1:
                if switch:
                    hub.use_model('peter', ids['standard'])
                return _reply(req, tool_calls=[_write_note()])
            return _reply(req, 'Done.')

        hub, ids = self._priced_chat(respond, cap=cap)
        return hub, ids

    def test_role_keeps_its_subscription_when_chat_changes_between_tool_steps(self):
        hub, ids = self._writing_chat(switch=True)
        for role in ('peter', 'autonomy', 'glance'):
            hub.use_model(role, ids['quota'])
        for role in ('autonomy', 'glance'):
            self.calls.clear()
            hub.use_model('peter', ids['quota'])
            with hub.chat.background_turn(role + ':wake', run_budget=Decimal('2'),
                                          glance_steps=4 if role == 'glance' else None):
                hub.chat.send('Write a note', autonomy=True)
            self.assertEqual(self.sent_models(), ['quota', 'quota'])
            self.assertTrue(any(m.get('tool_call_id') == 'write' for m in self.calls[1]['messages']))
            self.assertEqual(hub.chat.turn.actual_model['model'], 'quota')
        self.assertEqual(Budget(Store(hub.chat.store.root), clock=hub.chat.budget.clock).totals(), (0, 0, 0))

    def test_next_request_uses_new_default_even_if_old_model_is_still_authorized(self):
        hub, ids = self._writing_chat('3', switch=True)
        hub.use_model('peter', ids['large'])
        self._authorize(hub, ids['large'])
        self.assertEqual(hub.chat.send('Write a note'), 'Done.')
        self.assertEqual(self.sent_models(), ['large', 'standard'])
        self.assertEqual(hub.chat.budget.totals(), (3, 3, 0))

    def _plan_then_fallback(self, hub, fallback):
        catalog = hub.chat.cfg.models.public()
        endpoints = [*catalog['endpoints'], {'name': 'plan', 'auth': PLAN_PROTOCOL, 'base_url': PLAN_URL}]
        models = [m for m in catalog['models'] if not m['builtin']]
        with patch('veil.core.chatgpt_plan.connected', return_value=True):
            plan = hub.save_models({'endpoints': endpoints, 'models': models})['endpoints'][-1]
            models.append({'endpoint': plan['id'], 'model': 'fake-plan', 'billing': 'subscription'})
            saved = hub.save_models({'endpoints': [catalog['endpoints'][0], plan], 'models': models})
            plan_id = next(m['id'] for m in saved['models'] if m['model'] == 'fake-plan')
            self._authorize(hub, plan_id, fallback)

    def test_paid_fallback_only_allowed_when_subscription_was_skipped(self):
        def respond(req):
            if req['model'] == 'large':
                return _reply(req, 'Done.')
            if req['model'] == 'quota' and case == 'refused':
                raise httpx.ConnectError('connection refused')
            return _error()

        for case in ('disconnected', '503', 'refused'):
            with self.subTest(case=case), patch('veil.core.model_routing._internet_connected', return_value=True):
                hub, ids = self._priced_chat(respond, data_dir=case)
                if case == 'disconnected':
                    self._plan_then_fallback(hub, ids['large'])
                    with patch('veil.core.chatgpt_plan.connected', return_value=False):
                        self.assertEqual(hub.chat.send('Continue.', autonomy=True), 'Done.')
                    self.assertEqual(self.sent_models(), ['standard', 'large'])
                else:
                    self._authorize(hub, ids['quota'], ids['large'])
                    self.assertRaises(RequestFailed, hub.chat.send, 'Continue.', autonomy=True)
                    self.assertEqual(self.sent_models(), ['standard', 'quota'])
                    self.assertEqual(hub.chat.budget.totals(), (1, 1, 0))

    def test_tool_continuation_can_use_an_authorized_subscription_at_the_daily_limit(self):
        hub, ids = self._writing_chat('1')
        self._plan_then_fallback(hub, ids['quota'])
        with patch('veil.core.chatgpt_plan.connected', return_value=False):
            self.assertEqual(hub.chat.send('Write a note'), 'Done.')
        self.assertEqual(len(hub.chat.tools.invocations), 1)
        self.assertEqual(self.sent_models(), ['standard', 'quota'])
        self.assertTrue(any(m.get('tool_call_id') == 'write' for m in self.calls[-1]['messages']))
        self.assertEqual(hub.chat.budget.totals(), (1, 1, 0))

    def test_same_model_id_on_a_new_endpoint_drops_private_reasoning_but_keeps_receipts(self):
        def respond(req):
            if len(self.calls) == 1:
                body = completion_json('standard', tool_calls=[_write_note()])
                body['choices'][0]['message']['reasoning_content'] = 'private-fixture'
                return httpx.Response(200, json=body)
            return _reply(req, 'Done.')

        hub, _ = self._priced_chat(respond)
        view = hub.chat.cfg.models.public()
        ep = dict(view['endpoints'][0], base_url='https://other.invalid/v1', key='new-fixture')
        def change_endpoint(*args, **kwargs):
            hub.save_models({'endpoints': [ep], 'models': [m for m in view['models'] if not m['builtin']]})
            return 'written', '成功', 'note.txt'

        with patch.object(hub.chat.tools, 'invoke', side_effect=change_endpoint):
            self.assertEqual(hub.chat.send('Write a note'), 'Done.')
        self.assertIn('other.invalid', self.calls[1]['url'])
        self.assertNotIn('private-fixture', json.dumps(self.calls[1]['messages']))
        self.assertTrue(any(m.get('tool_call_id') == 'write' for m in self.calls[1]['messages']))
        self.assertEqual(len(hub.chat.budget.spend_by_route()), 2)

    def test_gemini_signature_stays_on_its_original_route(self):
        hub, ids = self._priced_chat(lambda req: _reply(req, 'Done.'))
        view = hub.chat.cfg.models.public()
        models = [m for m in view['models'] if not m['builtin']]
        next(m for m in models if m['id'] == ids['standard'])['protocol'] = 'gemini_native'
        hub.save_models({'endpoints': view['endpoints'], 'models': models})
        part = {'functionCall': {'name': 'scribble', 'args': {'path': 'note.txt', 'content': 'hello'}},
                'thoughtSignature': 'native-only-fixture'}
        response = {'candidates': [{'content': {'parts': [part]}, 'finishReason': 'STOP'}],
                    'usageMetadata': {'promptTokenCount': 100, 'candidatesTokenCount': 20}}
        with patch('veil.core.model_client.connection_pool') as pool:
            pool.return_value.post.return_value = httpx.Response(200, json=response)
            def switch(*args, **kwargs):
                hub.use_model('peter', ids['large'])
                return 'written', '成功', 'note.txt'

            with patch.object(hub.chat.tools, 'invoke', side_effect=switch):
                self.assertEqual(hub.chat.send('Write a note'), 'Done.')
        self.assertEqual(self.sent_models(), ['large'])
        self.assertNotIn('native-only-fixture', json.dumps(self.calls[0]['messages']))
        self.assertTrue(any(m.get('tool_call_id') == 'call_0' for m in self.calls[0]['messages']))

    def test_fallback_replaces_the_failed_override_for_inspect_and_the_next_hold(self):
        def respond(req):
            if req['model'] == 'large':
                return _error()
            if len(self.calls) == 5:
                receipt = next(m['content'] for m in reversed(req['messages']) if m.get('role') == 'tool')
                self.assertEqual(json.loads(receipt)['active']['model'], 'standard')
                return _reply(req, 'Done.')
            args = {'action': 'select', 'model_id': ids['large']} if len(self.calls) == 2 else {'action': 'inspect'}
            return _tool_reply(req, str(len(self.calls)), 'swap_brain', args)

        hub, ids = self._priced_chat(respond, cap='6')
        self._authorize(hub, ids['large'])
        hub.activity.set_budget_limits({'autonomy': '10'})
        with hub.chat.background_turn('wake', run_budget=Decimal(6)):
            self.assertEqual(hub.chat.send('Inspect and switch', autonomy=True), 'Done.')
        self.assertEqual(self.sent_models(), ['standard', 'standard', 'large', 'standard', 'standard'])
        self.assertEqual(hub.chat.budget.totals(), (6, 6, 0))

    def _select_from_inspection(self, req, model, *, mixed=False, at_limit=False):
        if len(self.calls) == 1:
            return _tool_reply(req, '1', 'swap_brain', {'action': 'inspect'})
        view = json.loads(next(m['content'] for m in reversed(req['messages']) if m['role'] == 'tool'))
        target = next(c for c in view['candidates'] if c['model'] == model)
        if at_limit:
            self.assertEqual(view['budget']['daily_room_cny'], target['pricing'].get('cny_per_call', '0'))
        if model == 'quota':
            self.assertEqual(target['pricing']['billing'], 'subscription')
            self.assertIs(target['pricing']['rmb_budget'], False)
        select = _tool_call('2', 'swap_brain', {'action': 'select', 'model_id': target['id']})
        return _reply(req, tool_calls=[_write_note(), select] if mixed else [select])

    def test_subscription_failures_never_fall_back_to_cash_after_visible_swap(self):
        def respond(req):
            if req['model'] == 'quota':
                if isinstance(failure, int):
                    return _error(failure, 'fixture outage')
                raise failure
            self.assertEqual(req['model'], 'standard')
            self.assertLessEqual(len(self.calls), 2, 'A paid model was dispatched after the subscription failed')
            return self._select_from_inspection(req, 'quota')

        hub, ids = self._priced_chat(respond, cap='100')
        chat = hub.chat
        chat.budget.autonomy_daily = Decimal(100)
        self._authorize(hub, ids['quota'], ids['large'])
        failures = [SubscriptionLimit(), httpx.ConnectError('fixture connection refused'),
                    httpx.ReadTimeout('fixture timeout'), 429, 503]
        for autonomy, swapped, failure in product((False, True), (False, True), failures):
            with self.subTest(autonomy=autonomy, swapped=swapped, failure=str(failure)):
                self._advance(4000)
                self.calls.clear()
                selected = ids['standard'] if swapped else ids['quota']
                hub.use_model('peter', selected)
                scope = chat.background_turn('fixture-wake', run_budget=Decimal(10)) if autonomy else nullcontext()
                with patch('veil.core.model_routing._internet_connected', return_value=True), scope:
                    with self.assertRaises((RequestFailed, RequestNotSent)) as caught:
                        chat.send('Inspect available models and use the subscription.', autonomy=autonomy)
                self.assertEqual(self.sent_models(), ['standard', 'standard', 'quota'] if swapped else ['quota'])
                if isinstance(failure, int):
                    self.assertIn('外部费用以供应商账单为准', str(caught.exception))
                if isinstance(failure, SubscriptionLimit):
                    self.assertFalse(caught.exception.all_candidates_unavailable)
                    self.assertEqual(caught.exception.failed_candidates[-1]['reason'], 'subscription_limit')
                self.assertEqual(chat.cfg.models.primary_id(), selected)
        ledger = chat.store.read('costs.jsonl')
        self.assertNotIn('large', {r.get('model') for r in ledger})
        self.assertEqual(sum(Decimal(r['amount']) for r in ledger if r['type'] == 'settle'), Decimal(20))

    def test_swap_at_exact_balance_replaces_hold_for_paid_or_subscription_route(self):
        def respond(req):
            if len(self.calls) == 3:
                receipt = next(m['content'] for m in reversed(req['messages']) if m['role'] == 'tool')
                self.assertIn('Temporarily switched', receipt)
                return _reply(req, 'Done.')
            return self._select_from_inspection(req, model, mixed=model == 'large', at_limit=True)

        for model, cap in (('large', 4), ('quota', 2)):
            with self.subTest(model=model):
                hub, ids = self._priced_chat(respond, cap=cap, data_dir=model)
                self._authorize(hub, ids[model])
                self.assertEqual(hub.chat.send('Check and switch'), 'Done.')
                self.assertEqual(self.sent_models(), ['standard', 'standard', model])
                self.assertEqual(hub.chat.budget.totals(), (cap, cap, 0))
                self.assertEqual(hub.chat.cfg.models.primary_id(), ids['standard'])

    def test_next_step_after_midnight_uses_the_new_day_and_month(self):
        hub, _ = self._writing_chat()
        hub.save_models({'limits': {'daily_cny': '2', 'monthly_cny': '2'}})
        self.now_dt = datetime.fromisoformat('2026-12-31T23:59:57+08:00')
        chat = hub.chat
        original = chat.tools.invoke

        def slow_tool(*args, **kwargs):
            self._advance(6)
            return original(*args, **kwargs)

        with patch.object(chat.tools, 'invoke', side_effect=slow_tool):
            self.assertEqual(chat.send('Write a note'), 'Done.')
        self.assertEqual(chat.budget.totals(), (1, 1, 0))
        chat.send('Second January request')
        self.assertRaises(BudgetExceeded, chat.send, 'Over limit')
        self.assertEqual(len(self.calls), 3)
        fresh = Budget(Store(chat.store.root), clock=chat.budget.clock)
        self.assertEqual(fresh.totals(), (2, 2, 0))
        self.assertEqual(fresh.totals('2026-12-31T23:59:59+08:00'), (1, 1, 0))

    def test_final_text_still_arrives_without_money_for_a_followup(self):
        for explicit, texts in ((True, ['Finished.']), (False, ['One', 'Two'])):
            with self.subTest(explicit=explicit):
                def respond(req):
                    batch = [_tool_call(text, 'bubble_up', dict(text=text, done=True) if explicit else {'text': text})
                             for text in texts]
                    return _reply(req, tool_calls=batch)

                hub, _ = self._priced_chat(respond, cap='1', data_dir=str(explicit))
                reply = hub.chat.send('Finish')
                rows = hub.chat.store.read(hub.chat.path)
                if explicit:
                    self.assertEqual(reply, rows[-1]['content'])
                self.assertEqual([r['content'] for r in rows if r.get('role') == 'assistant'], texts)
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(hub.chat.budget.totals(), (1, 1, 0))

    def test_blocked_wake_has_no_model_receipt(self):
        hub, ids = self._priced_chat(lambda _: self.fail('over budget'), cap='1')
        hub.use_model('peter', ids['quota'])
        hub.use_model('autonomy', ids['large'])
        hub.activity.set(True)
        controller = AutonomyController(hub.chat, hub)
        controller.run()
        self.assertFalse(self.calls)
        self.assertEqual(controller.status()['activity_history'][-1]['model'], '')

    def test_changing_only_a_response_field_does_not_retry_a_paid_request(self):
        hub, ids = self._priced_chat(lambda _: _error(400, 'bad input'), alias=True)
        view = hub.chat.cfg.models.public()
        models = [m for m in view['models'] if not m['builtin']]
        next(m for m in models if m['id'] == ids['alias'])['reasoning_field'] = 'reasoning'
        hub.save_models({'endpoints': view['endpoints'], 'models': models})
        self._authorize(hub, ids['alias'])
        with hub.chat.background_turn('wake', run_budget=Decimal(2)), self.assertRaises(RequestFailed):
            hub.chat.send('Try once', autonomy=True)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(hub.chat.budget.totals(), (1, 1, 0))

    def test_alias_skipped_and_failed_wake_reports_the_actual_paid_route(self):
        hub, ids = self._priced_chat(lambda _: _error(503, 'down'), alias=True)
        hub.use_model('peter', ids['quota'])
        hub.use_model('autonomy', ids['standard'])
        self._authorize(hub, ids['alias'], ids['large'])
        hub.activity.set(True)
        controller = AutonomyController(hub.chat, hub)
        hub.activity.set_budget_limits({'autonomy': '12', 'daily_max_runs': 3})
        controller.run()
        self.assertEqual(self.sent_models(), ['standard', 'large'])
        last = controller.status()['activity_history'][-1]
        self.assertEqual((last['model'], Decimal(last['cost_cny'])), ('large', 3))
        self.assertIn('已尝试 2 条线路', last['result_reason'])
        self.assertIn('按预留上限结算', last['result_reason'])
        restarted = self._make_chat({}, authorized=None)
        self.assertTrue(restarted.model_router.all_routes_cooling(restarted, 'autonomy'))
        self.assertEqual(restarted.budget.totals(), (3, 3, 0))

    def test_automatic_steps_deliver_after_forty_real_tool_calls(self):
        import tomllib
        role_path = Path(__file__).resolve().parents[1] / 'characters' / 'peter' / 'character.toml'
        with role_path.open('rb') as f:
            defaults = tomllib.load(f)['tools']
        self._write_character(CHARACTER_TOML.replace('max_steps = 6', f"max_steps = {defaults['max_steps']}"))

        def reply(request):
            current = len(self.calls)
            if current <= 42 and any(t['function']['name'] == 'scribble' for t in request['tools'] or []):
                args = {'path': f'part-{current}.txt', 'content': 'done'}
                return _tool_reply(request, f'write-{current}', 'scribble', args)
            return _reply(request, 'Finished.')

        chat = self._make_chat({'fake-primary': reply}, authorized=[], real_files=True)
        files = chat.files
        self.assertEqual(chat.send('Prepare all 42 parts.'), 'Finished.')
        self.assertEqual(len(self.calls), 43)
        self.assertEqual((files.workspace / 'part-42.txt').read_text(encoding='utf-8'), 'done')

    def test_uncapped_steps_pause_alternating_unchanged_reads_without_another_request(self):
        self._write_character(CHARACTER_TOML.replace('max_steps = 6', 'max_steps = 0'))

        def reply(req):
            current = len(self.calls)
            if current == 10:
                return _reply(req, 'Gave up.')
            return _tool_reply(req, f'read-{current}', 'read_notes', {'path': f'unchanged-{current % 2}.txt'})

        chat = self._make_chat({'fake-primary': reply}, authorized=[], real_files=True)
        files = chat.files
        for index in (0, 1):
            (files.workspace / f'unchanged-{index}.txt').write_text('No changes.', encoding='utf-8')
        self.assertRaisesRegex(RequestFailed, '已暂停', chat.send, 'Find out what changed.')
        self.assertEqual([r['role'] for r in chat.store.read(chat.path)], ['user'])
        self.assertEqual(len(self.calls), 8)
        self.assertEqual(chat.budget.totals()[2], Decimal(0))

    def test_failed_command_loop_pauses_without_publishing_the_existing_bubble_twice(self):
        self._write_character(CHARACTER_TOML.replace('max_steps = 6', 'max_steps = 0\nhost_execution = true'))
        bubble = 'I started checking the files.'

        def reply(request):
            current = len(self.calls)
            if current == 1:
                calls = [_tool_call('bubble', 'bubble_up', {'text': bubble, 'done': False})]
            else:
                self.assertTrue(any(t['function']['name'] == 'shell' for t in request['tools']))
                if current >= 3:
                    self.assertTrue(any('positive integer seconds' in str(m.get('content')) for m in request['messages']))
                if current >= 10:
                    return _reply(request, 'Gave up.')
                calls = [_tool_call(f'command-{current}', 'shell', {'command': 'unused', 'timeout': 0})]
            return _reply(request, tool_calls=calls)

        chat = self._make_chat({'fake-primary': reply}, authorized=[], real_files=True)
        self.assertEqual(chat.send('Check my files.'), bubble)
        self.assertTrue(chat.turn.tool_stop_reason)
        self.assertEqual(len(self.calls), 8)
        self.assertEqual(sum(row.get('role') == 'assistant' and row.get('content') == bubble
                             for row in chat.store.read('test/chat.jsonl')), 1)
        self.assertEqual(chat.budget.totals()[2], Decimal(0))

    def test_autonomy_cutoff_keeps_receipts_without_a_second_request(self):
        self._primary_provider("deepseek-flash", "https://api.deepseek.com")
        chat = self._make_chat({
            'deepseek-flash': lambda _: _reasoning_cutoff('deepseek-flash', 'reasoning_content', completion_tokens=128),
            'fake-backup': lambda _: self.fail('An output limit is not a provider outage.'),
        })
        self.assertEqual(chat.send('Check what can be done.', autonomy=True), '')
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(chat.turn.tool_stop_reason)
        self.assertEqual(sum(row['type'] == 'dispatch' for row in chat.store.read('costs.jsonl')), 1)
        self.assertEqual(chat.budget.totals()[2], Decimal(0))

    def test_autonomy_respects_model_thinking_and_stops_at_tool_limit(self):
        self._primary_provider("deepseek-flash", "https://api.deepseek.com")

        def primary(request):
            self.assertNotEqual(request.get('thinking'), {'type': 'disabled'})
            step = len(self.calls)
            if step == 3:
                self.assertFalse(request.get('tools'))
                self.assertEqual(request['messages'][-1]['role'], 'tool')
                return _reply(request, 'Both results received.')
            self.assertTrue(request['tools'])
            self.assertEqual(request['max_tokens'], 4096 if step == 1 else 8192)
            chat.cfg.models.data['output_limits']['tools'] = 8192
            return _tool_reply(request, f'save-{step}', 'scribble', {'path': f'note-{step}.txt', 'content': 'done'})

        chat = self._make_chat({'deepseek-flash': primary}, authorized=[])
        chat.cfg.models.data['output_limits']['tools'] = 4096
        chat.cfg.autonomy['max_tool_steps'] = 2
        self.assertEqual(chat.send('Write the note.', autonomy=True), 'Both results received.')
        self.assertEqual(chat.tools.invocations, [
            ('scribble', {'path': f'note-{step}.txt', 'content': 'done'}) for step in (1, 2)])
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(chat.turn.autonomy_limit, 'steps')
        self.assertEqual(chat.budget.totals()[2], Decimal(0))

    def test_glance_truncation_does_not_send_a_second_request(self):
        self._primary_provider("deepseek-flash")

        def primary(_):
            return _reasoning_cutoff('deepseek-flash', 'reasoning_content', completion_tokens=20)

        chat = self._make_chat({'deepseek-flash': primary}, authorized=[])
        chat.bg = BackgroundContext(glance_steps=4)
        chat.send('Take a look.', autonomy=True)
        self.assertEqual(len(self.calls), 1)

    def test_automatic_output_uses_selected_model_on_tool_closing_step(self):
        self._write_character(CHARACTER_TOML.replace('max_steps = 6', 'max_steps = 2')
                          .replace('[providers.primary]\n', '[providers.primary]\nmax_output_tokens = 9000\n')
                          .replace('[providers.backup]\n', '[providers.backup]\nmax_output_tokens = 120000\n'))

        def backup(request):
            if request['tools']:
                return _tool_reply(request, 'write', 'scribble', {'path': 'note.txt', 'content': 'result'})
            self.assertTrue(any(row['role'] == 'system' and 'Tool steps are finished' in row['content']
                                for row in request['messages']))
            return _reply(request, 'Saved after switching.')

        chat = self._make_chat({'fake-primary': lambda _: _error(429, 'rate limited'), 'fake-backup': backup})
        chat.cfg.models.use('peter', 'builtin:backup')
        self.assertEqual(chat.send('Write the note.'), 'Saved after switching.')
        self.assertEqual([(c['model'], c['max_tokens'], bool(c['tools'])) for c in self.calls], [
            ('fake-backup', 120000, True), ('fake-backup', 120000, False),
        ])
        self.assertEqual(len(chat.tools.invocations), 1)
        costs = chat.store.read('costs.jsonl')
        reserves = {r['id']: Decimal(r['amount']) for r in costs if r['type'] == 'reserve'}
        for request, dispatch in zip(self.calls, (r for r in costs if r['type'] == 'dispatch'), strict=True):
            rate = Decimal(8 if request['model'] == 'fake-primary' else 4)
            self.assertGreater(reserves[dispatch['id']], rate * request['max_tokens'] / Decimal(1_000_000))
        self.assertEqual(chat.budget.totals()[2], Decimal(0))

    def test_near_limit_does_not_spend_the_last_cent_based_only_on_a_token_estimate(self):
        chat = self._make_chat({'fake-primary': lambda req: _reply(req, 'Unexpected.')}, daily=Decimal('0.014'), authorized=[])
        chat.cfg.models.save({'output_limits': {'tools': 1024}})
        self.assertRaises(BudgetExceeded, chat.send, 'offline test')
        self.assertFalse(self.calls)
        self.assertEqual(chat.budget.totals(), (0, 0, 0))

    def test_plain_chat_supplement_refits_output_after_first_attempt_settles(self):
        self._write_character(CHARACTER_TOML.replace('[providers.primary]\n',
                                                 '[providers.primary]\nmax_output_tokens = 9000\n').split('[tools]')[0])

        def primary(request):
            if len(self.calls) == 1:
                hub.submit('One more detail.', 'supplement')
                return _reply(request, 'Old draft.', completion_tokens=250)
            self.assertIn('One more detail.', str(request['messages'][-1]['content']))
            return _reply(request, 'Updated reply.')

        chat = self._make_chat({'fake-primary': primary}, daily=Decimal('0.03'), authorized=[], plain=True)
        self.assertFalse(chat.tool_mode)
        hub = self.hub(chat)
        chat.claim_steer = hub.claim_steer
        with patch.object(hub.input_coordinator, 'wait_for_complete_expression'):
            self.assertEqual(chat.send('Hello.', message_id='first'), 'Updated reply.')
        first, second = self.calls
        self.assertFalse(first['tools'] or second['tools'])
        self.assertGreater(first['max_tokens'], second['max_tokens'])
        self.assertGreater(second['max_tokens'], 128)
        self.assertEqual([row['content'] for row in chat.store.read(chat.path) if row['role'] == 'assistant'],
                         ['Updated reply.'])
        self.assertLessEqual(chat.budget.totals()[0], Decimal('0.03'))
        self.assertEqual(chat.budget.totals()[2], Decimal(0))

    def test_automatic_output_fits_cash_or_wake_limit_before_dispatch(self):
        for autonomy, maximum, amount in ((False, 9000, '0.035'), (True, 16000, '0.04')):
            with self.subTest(autonomy=autonomy):
                self._primary_provider('fake-primary', 'https://primary.example.invalid/v1', f'max_output_tokens = {maximum}')
                answer = 'No new work.' if autonomy else 'Done.'
                cap = Decimal(amount)
                chat = self._make_chat({'fake-primary': lambda req: _reply(req, answer)}, authorized=[],
                                       daily=Decimal(10) if autonomy else cap, data_dir=str(autonomy))
                if autonomy:
                    chat.bg = BackgroundContext(run_id='fixture-wake', run_budget=cap)
                with chat.budget.autonomous(chat.cfg.id, daily=Decimal('0.10')) if autonomy else nullcontext():
                    self.assertEqual(chat.send('Continue.', autonomy=autonomy), answer)
                self.assertGreater(self.calls[0]['max_tokens'], 128)
                self.assertLess(self.calls[0]['max_tokens'], maximum)
                costs = chat.store.read('costs.jsonl')
                request_id, = [r['id'] for r in costs if r['type'] == 'dispatch']
                reserve = next(r for r in costs if r['id'] == request_id and r['type'] == 'reserve')
                if autonomy:
                    self.assertEqual(reserve['category'], 'autonomy')
                self.assertLessEqual(Decimal(reserve['amount']), cap)
                self.assertEqual(chat.budget.totals()[2], 0)

    def test_schema_rejection_wrapped_as_429_does_not_retry_same_route(self):
        error = "functionDeclaration mcp__nowhere__open_door intent schema didn't specify the schema type field"
        chat = self._make_chat({'fake-primary': lambda _: _error(429, error)}, authorized=[])
        self.assertRaisesRegex(RequestFailed, '工具的参数定义', chat.send, 'Use a tool')
        self.assertEqual(self.sent_models(), ['fake-primary'])
        self.assertEqual(len(chat.store.read('test/provider-errors.jsonl')), 1)

    def test_tool_continuation_uses_new_saved_chat_model(self):
        def write(req):
            return _tool_reply(req, 'first', 'scribble', {'path': 'note.txt', 'content': 'ok'})

        chat = self._make_chat({'fake-primary': write, 'fake-backup': lambda req: _reply(req, 'Done.')})
        invoke = chat.tools.invoke

        def use_backup_after_tool(*args, **kwargs):
            result = invoke(*args, **kwargs)
            chat.cfg.models.use('peter', 'builtin:backup')
            return result

        with patch.object(chat.tools, 'invoke', side_effect=use_backup_after_tool):
            self.assertEqual(chat.send('Write a note.'), 'Done.')
        first, second = self.calls
        self.assertEqual((first['model'], second['model']), ('fake-primary', 'fake-backup'))
        self.assertTrue(any(m.get('tool_call_id') == 'first' for m in second['messages']))
        self.assertEqual(len(chat.tools.invocations), 1)

    def test_switched_route_keeps_tool_receipts_but_not_other_routes_reasoning(self):
        def tool_reply(model, call_id, field):
            result = completion_json(model, tool_calls=[
                _tool_call(call_id, 'scribble', {'path': call_id + '.txt', 'content': 'ok'})])
            result['choices'][0]['message'][field] = call_id + '-fixture'
            return httpx.Response(200, json=result)

        chat = self._make_chat(Mock(side_effect=[
            tool_reply('fake-primary', 'first', 'reasoning_content'), _error(),
            tool_reply('fake-backup', 'second', 'reasoning'),
            httpx.Response(200, json=completion_json('fake-backup', 'Done.'))]))
        chat.cfg.models.save({'builtin_overrides': {'backup': {'reasoning_field': 'reasoning'}}})
        self.assertEqual(chat.send('Write both notes.', autonomy=True), 'Done.')
        self.assertEqual(self.sent_models(), ['fake-primary', 'fake-primary', 'fake-backup', 'fake-backup'])
        self.assertIn('first-fixture', json.dumps(self.calls[1]['messages']))
        for request in self.calls[2:]:
            self.assertNotIn('first-fixture', json.dumps(request['messages']))
            self.assertTrue(any(m.get('tool_call_id') == 'first' for m in request['messages']))
        self.assertTrue(any(m.get('reasoning') == 'second-fixture' for m in self.calls[3]['messages']))

    def test_length_finish_never_executes_even_a_parseable_write(self):
        result = completion_json('fake-primary', tool_calls=[
            _tool_call('cut', 'scribble', {'path': 'never.txt', 'content': 'partial'})])
        result['choices'][0]['finish_reason'] = 'length'
        chat = self._make_chat({'fake-primary': lambda _: httpx.Response(200, json=result)})
        self.assertRaisesRegex(RequestFailed, '本步工具没有执行', chat.send, 'Write a note.')
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(chat.tools.invocations, [])
        self.assertEqual(chat.store.read('test/context-log.jsonl')[-1]['finish_reason'], 'length')

    def test_missing_usage_ends_only_the_tool_turn_and_does_not_dispatch_tools(self):
        def respond(req):
            if len(self.calls) <= 2:
                payload = completion_json(req['model'], tool_calls=[_tool_call('bad', 'bubble_up', {'text': 'discard me'})])
                if len(self.calls) == 1:
                    del payload['usage']
                else:
                    payload['usage'] = {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}
                return httpx.Response(200, json=payload)
            return _reply(req, 'Next round works.')

        chat = self._make_chat({'fake-primary': respond})

        output = _run_inputs(chat, 'first', '/cost', 'zero usage', 'again')
        self.assertEqual(len(self.calls), 3)
        self.assertTrue(any('未返回有效用量' in str(item) for item in output))
        self.assertEqual([r['content'] for r in chat.store.read(chat.path) if r['role'] == 'assistant'], ['Next round works.'])
        bills = [r for r in chat.store.read('costs.jsonl') if r['type'] == 'settle']
        self.assertEqual(len(bills), 3)
        for row in bills[:2]:
            self.assertEqual(row['accounting'], 'request-usage-unknown')
            self.assertGreater(Decimal(row['amount']), 0)

    def test_sent_plain_reply_is_accounted_once_even_without_usage_or_when_interrupted(self):
        self._write_character(CHARACTER_TOML.split('[tools]')[0])
        for case in ('status-write-error', 'no-provider-usage', 'interrupt-settlement'):
            with self.subTest(case=case):
                reply = completion_json('fake-primary', 'Done.')
                if case == 'no-provider-usage':
                    reply.pop('usage')
                handlers = {'fake-primary': lambda _: httpx.Response(200, json=reply)}
                chat = self._make_chat(handlers, authorized=[], plain=True, data_dir=case)
                self.assertFalse(chat.tool_mode)
                if case == 'status-write-error':
                    with (patch.object(chat.model_router, 'record_success',
                                       side_effect=OSError('route state unavailable')),
                          self.assertRaisesRegex(OSError, 'route state unavailable')):
                        chat.send('Plain reply')
                elif case == 'interrupt-settlement':
                    with (patch.object(chat.budget, 'settle_response', side_effect=KeyboardInterrupt),
                          self.assertRaises(KeyboardInterrupt)):
                        chat.send('Plain reply')
                else:
                    self.assertEqual(chat.send('Plain reply'), 'Done.')
                    rows = chat.store.read(chat.path)
                    self.assertEqual([r['content'] for r in rows if r['role'] == 'assistant'], ['Done.'])
                costs = chat.store.read('costs.jsonl')
                dispatched, = [r['id'] for r in costs if r['type'] == 'dispatch']
                settled, = [r for r in costs if r['type'] == 'settle']
                self.assertEqual(settled['id'], dispatched)
                if case == 'status-write-error':
                    self.assertEqual(settled['prompt_tokens'], 100)
                else:
                    self.assertEqual(settled['accounting'], 'request-usage-unknown')
                self.assertGreater(Decimal(settled['amount']), 0)
                self.assertEqual(chat.budget.totals()[2], 0)

    def test_sdk_httpx2_connection_refusal_releases_reserve(self):
        import httpx2

        cfg = self.load()
        store = Store(self.root / 'data')
        budget = Budget(store)
        clients, model = make_model(self.root, cfg)
        with (clients, patch('veil.core.model_client.connection_pool', return_value=None),
              patch.object(httpx2.Client, 'send', side_effect=httpx2.ConnectError('refused')),
              self.assertRaises(RequestNotSent)):
            budget.request_model(cfg, model, [{'role': 'user', 'content': 'fixture'}], category='chat', accounting='chat')
        self.assertEqual(store.read('costs.jsonl')[-1]['accounting'], 'request-not-sent')
        self.assertEqual(Budget(Store(store.root)).totals(), (0, 0, 0))

    def test_resetting_to_current_route_preserves_its_continuation_field(self):
        response = completion_json('fake-primary', tool_calls=[_tool_call('reset', 'swap_brain', {'action': 'reset'})])
        response['choices'][0]['message']['reasoning_content'] = 'continuation-fixture'
        chat = self._make_chat({'fake-primary': Mock(side_effect=[
            httpx.Response(200, json=response), httpx.Response(200, json=completion_json('fake-primary', 'Done.'))])})
        self.assertEqual(chat.send('Reset to your current route.'), 'Done.')
        self.assertEqual(self.sent_models(), ['fake-primary', 'fake-primary'])
        self.assertTrue(any(m.get('reasoning_content') == 'continuation-fixture' for m in self.calls[1]['messages']))

    def test_background_dispatch_rejects_a_stale_settings_snapshot(self):
        chat = self._make_chat({})
        snapshot = request_config(chat.cfg, 'dream', 512)
        chat.cfg.models.save({'limits': {'daily_cny': '9', 'monthly_cny': '300'}})
        with self.assertRaises(RequestNotSent):
            chat.budget.request_model(snapshot, chat.model, [{'role': 'user', 'content': 'Synthetic background task'}],
                                 category='fixture', accounting='fixture', role='dream')
        self.assertEqual(self.calls, [])
        self.assertEqual(chat.budget.totals(), (Decimal(0), Decimal(0), Decimal(0)))
        self.assertEqual(chat.store.read('costs.jsonl')[-1]['accounting'], 'request-not-sent')

    def test_same_route_underreported_input_is_not_calibration_evidence(self):
        replies = iter([
            completion_json('fake-primary', tool_calls=[
                _tool_call('write', 'scribble', {'path': 'order.txt', 'content': 'done'}),
            ], prompt_tokens=7500),
            completion_json('fake-primary', 'Done.', prompt_tokens=3000),
        ])
        chat = self._make_chat({'fake-primary': lambda _: httpx.Response(200, json=next(replies))}, authorized=[])
        self.assertEqual(chat.send('Check this order: ' + 'synthetic packing list. ' * 800), 'Done.')
        settled = [row for row in chat.store.read('costs.jsonl') if row['type'] == 'settle']
        observed = [(row['prompt_tokens'], row['usage_status']) for row in settled if 'prompt_tokens' in row]
        self.assertEqual(observed, [(7500, 'reported'), (3000, 'unreliable_underreported')])

    def test_invalid_cached_tokens_settle_at_full_price(self):
        reply = completion_json('fake-primary', 'Done.')
        reply['usage']['prompt_tokens_details'] = {'cached_tokens': 101}
        chat = self._make_chat(lambda _: httpx.Response(200, json=reply), authorized=[])
        self.assertEqual(chat.send('Check usage.'), 'Done.')
        entry, = [r for r in chat.store.read('costs.jsonl') if r['type'] == 'settle']
        self.assertEqual((entry['cache_status'], entry['cached_tokens']), ('invalid', 0))
        self.assertFalse(entry['cache_reported'])
        self.assertEqual(Decimal(entry['amount']), Decimal('0.00036'))
        self.assertEqual(chat.budget.totals()[2], 0)

    def test_failover_settles_each_dispatch_and_releases_unsent_costs(self):
        def primary(_):
            if case == 'refused':
                raise httpx.ConnectError('fixture refused before connection')
            if case == 'timeout':
                raise httpx.ReadTimeout('test timeout')
            return _error(429, 'rate limited')

        for case in ('refused', 'timeout', 'rate_limit'):
            with self.subTest(case=case):
                backup = primary if case == 'timeout' else lambda req: _reply(req, 'Recovered.')
                chat = self._make_chat({'fake-primary': primary, 'fake-backup': backup}, data_dir=case)
                if case == 'timeout':
                    self.assertRaises(RequestFailed, chat.send, 'Try both', autonomy=True)
                else:
                    self.assertEqual(chat.send('Try both', autonomy=True), 'Recovered.')
                self.assertEqual(self.sent_models(), ['fake-primary', 'fake-backup'])
                costs = chat.store.read('costs.jsonl')
                sent = [r['id'] for r in costs if r['type'] == 'dispatch']
                self.assertEqual(len(set(sent)), 2)
                self.assertEqual(len(sent), 2)
                for kind in ('reserve', 'settle'):
                    self.assertCountEqual([r['id'] for r in costs if r['type'] == kind], sent)
                self.assertEqual(chat.budget.totals()[2], 0)
                first, second = [r for r in costs if r['type'] == 'settle']
                if case != 'timeout':
                    self.assertEqual(second['id'], sent[1])
                    self.assertEqual(second['prompt_tokens'], 100)
                if case == 'refused':
                    self.assertEqual(Decimal(first['amount']), 0)
                if case == 'rate_limit':
                    self.assertEqual(first['accounting'], 'failover-rate_limit')
                    self.assertGreater(Decimal(first['amount']), 0)

    def test_user_can_regenerate_during_cooldown_but_chat_never_auto_retries(self):
        from veil.chat import processing

        chat = self._make_chat({
            'fake-primary': lambda req: _reply(req, 'First answer.'),
            'fake-backup': lambda req: _reply(req, 'Unexpected fallback.'),
        })
        chat.send('Answer this.', message_id='parent')
        original = next(r for r in chat.store.read('test/chat.jsonl') if r['role'] == 'assistant')
        self.handlers['fake-primary'] = lambda _: _error(524, 'upstream timeout')
        def regenerate():
            return chat.send(**processing.prepare_regeneration(chat, original['message_id']))

        self.assertRaises(RequestFailed, regenerate)
        self.assertEqual(self.sent_models(), ['fake-primary', 'fake-primary'])
        self.assertTrue(chat.model_router.candidate_health(chat.cfg.provider)['in_cooldown'])
        self.assertIsNone(chat.paused_tasks.claim_due_paused_task(chat))
        self.assertFalse(chat.turn.regeneration_replaced_ids)
        self.assertIn(original['message_id'], [r['message_id'] for r in chat.store.read('test/chat.jsonl')])
        self.handlers['fake-primary'] = lambda req: _reply(req, 'Replacement.')
        self.assertEqual(regenerate(), 'Replacement.')
        self.assertEqual(self.sent_models(), ['fake-primary'] * 3)
        rows = chat.store.read('test/chat.jsonl')
        self.assertEqual([r['content'] for r in rows if r['role'] == 'assistant'], ['Replacement.'])
        self.assertEqual(sum(r['role'] == 'user' for r in rows), 1)

    def test_truncated_regeneration_keeps_the_old_reply_with_or_without_tools(self):
        for plain in (True, False):
            with self.subTest(plain=plain):
                self._write_character(CHARACTER_TOML.partition('[tools]')[0] if plain else CHARACTER_TOML)
                chat = self._make_chat({
                    'fake-primary': lambda req: _reply(req, 'Complete original.'),
                }, authorized=[], plain=plain, data_dir=f'data-{plain}')
                chat.send('Answer this.', message_id='input')
                original = next(row for row in chat.store.read(chat.path) if row['role'] == 'assistant')
                truncated = completion_json('fake-primary', 'Incomplete replacement')
                truncated['choices'][0]['finish_reason'] = 'length'
                self.handlers['fake-primary'] = lambda _: httpx.Response(200, json=truncated)
                hub = self.hub(chat)
                hub.busy = False

                status, result = post_message_action(hub, {'action': 'regenerate', 'message_id': original['message_id']})
                self.assertEqual((status, result['message']), (200, '已开始重新生成。'))
                output = _run_inputs(chat, hub.input_coordinator.take())

                self.assertEqual(len(self.calls), 2)
                self.assertEqual([bool(call['tools']) for call in self.calls], [not plain, not plain])
                self.assertEqual([row for row in chat.store.read(chat.path) if row['role'] == 'assistant'], [original])
                self.assertTrue(any(getattr(item, 'is_error', False) and '旧回复已保留' in item for item in output))

    def test_same_name_backup_cannot_reuse_another_protocols_price(self):

        chat = self._make_chat({}, authorized=[])
        ep = chat.cfg.models.save({'endpoints': [{'name': 'shared', 'base_url': 'https://shared.invalid/v1',
                                             'key': 'fake'}], 'models': []})['endpoints'][0]
        common = dict(endpoint=ep['id'], model='same', billing='call', max_input_tokens=50000)
        view = chat.cfg.models.save({'endpoints': [ep], 'models': [
            dict(common, protocol='openai', cny_per_call='0.50'),
            dict(common, protocol='gemini_native', cny_per_call='0.20')]})
        ids = {m['protocol']: m['id'] for m in view['models'] if not m['builtin']}
        chat.cfg.models.use('peter', ids['openai'])
        save_fallbacks(chat.cfg.models, [ids['gemini_native']])
        chat.model_router.record_failure(ids['openai'], 'rate_limit', ProviderHTTPError(429, 'limit'),
                                         retry_after=60, cfg=request_config(chat.cfg, 'peter', None))
        with patch('veil.core.model_client.connection_pool') as pool, chat.budget.autonomous(chat.cfg.id, wake_id='test-wake'):
            pool.return_value.post.return_value = httpx.Response(200, json={
                'candidates': [{'content': {'parts': [{'text': 'done'}]}, 'finishReason': 'STOP'}]})
            self.assertRaisesRegex(RequestFailed, '用量', chat.send, 'continue', autonomy=True)
        self.assertEqual(pool.return_value.post.call_count, 1)
        rows = chat.model_router.inspect_state(chat.cfg, chat.budget)['candidates']
        costs = {r['id']: Decimal(r['pricing']['today_spend_cny']) for r in rows}
        self.assertEqual((costs[ids['openai']], costs[ids['gemini_native']]), (0, Decimal('0.20')))
        self.assertEqual(len([r for r in chat.store.read('costs.jsonl') if r['type'] == 'dispatch']), 1)

    def test_failover_to_backup_persists_cooldown_across_restart_without_probing(self):
        def backup_handler(req):
            # Persona and user input must survive failover intact.
            text = json.dumps(req['messages'], ensure_ascii=False)
            self.assertIn(self.persona, text)
            self.assertIn('Need continuity', text)
            return _reply(req, 'Served by backup.')

        chat = self._make_chat({'fake-primary': lambda _: _error(), 'fake-backup': backup_handler})
        chat.cfg.models.use('peter', 'builtin:backup')
        save_role_options(chat.cfg.models, 'peter', {'reasoning_effort': 'medium', 'extra_body': {'seed': 19}})
        chat.cfg.models.use('peter', 'builtin:primary')
        save_role_options(chat.cfg.models, 'peter', {'reasoning_effort': 'high'})

        reply = chat.send('Need continuity', autonomy=True)

        self.assertEqual(reply, 'Served by backup.')
        self.assertEqual(self.sent_models(), ['fake-primary', 'fake-backup'])
        self.assertEqual(chat.turn.actual_model['model'], 'fake-backup')

        # Simulate restart: cooldown persists on disk, no paid probe sent to primary.
        self.calls.clear()
        restarted_chat = self._make_chat(authorized=None)
        self.assertTrue(restarted_chat.model_router.candidate_health(restarted_chat.cfg.provider)['in_cooldown'])
        self.assertEqual(restarted_chat.send('Need continuity again', autonomy=True), 'Served by backup.')
        self.assertEqual(self.sent_models(), ['fake-backup'])

    def test_auth_error_never_blind_retried_and_local_unverified_ledger_stops_dispatch(self):
        def primary(req):
            if any(msg['role'] == 'tool' for msg in req['messages']):
                return _error(401, 'bad key sk-secret123')
            return _tool_reply(req, 'write', 'scribble', {'path': 'safe.txt', 'content': 'hello'})

        def backup(req):
            self.assertTrue(req['tools'])
            self.assertEqual([(msg['tool_call_id'], msg['content']) for msg in req['messages'] if msg['role'] == 'tool'],
                             [('write', 'Wrote safe.txt')])
            return _reply(req, 'Backup ok.')

        chat = self._make_chat({'fake-primary': primary, 'fake-unknown-caps': backup}, authorized=[])
        hub = self.hub(chat)
        original_role = chat.cfg.models.primary_id('autonomy')
        hub.save_models({'fallback': {'id': 'builtin:unknown_caps', 'enabled': True}})
        view = hub.save_models({'fallback': {'id': 'builtin:backup', 'enabled': True}})
        self.assertEqual(view['authorized_models'], ['builtin:unknown_caps', 'builtin:backup'])
        view = hub.save_models({'fallback': {'id': 'builtin:backup', 'enabled': False}})
        self.assertEqual(view['authorized_models'], ['builtin:unknown_caps'])
        persisted = self.load().models
        self.assertEqual(persisted.primary_id('autonomy'), original_role)
        self.assertEqual(persisted.public()['authorized_models'], ['builtin:unknown_caps'])

        self.assertEqual(chat.send('Auth failover', autonomy=True), 'Backup ok.')
        # The authorized backup takes the step with tools even without a capability flag.
        self.assertEqual(self.sent_models(), ['fake-primary', 'fake-primary', 'fake-unknown-caps'])
        self.assertEqual(chat.tools.invocations, [('scribble', {'path': 'safe.txt', 'content': 'hello'})])

        # Now mark ledger unverified: must stop before ANY dispatch or failover.
        ledger_recovery.mark_unverified(chat.store.root, 'test_corrupt_ledger', 'test', 'costs.jsonl')
        self.calls.clear()
        self.assertRaises(BudgetExceeded, chat.send, 'Should not dispatch')
        self.assertEqual(self.calls, [])

    def test_unauthorized_and_revoked_keys_are_rejected(self):
        chat = self._make_chat({
            'fake-primary': lambda _r: _error(503, 'down'),
            'fake-unauth': lambda req: _reply(req, 'SHOULD NOT RUN'),
            'fake-unknown-caps': lambda _r: _error(401, 'invalid key'),
            'fake-backup': lambda req: _reply(req, 'Authorized backup ok.'),
        }, authorized=['builtin:unknown_caps', 'builtin:backup'])

        def select(mid, **kwargs):
            choice = {'action': 'select', 'model_id': 'builtin:' + mid}
            return chat.model_router.invoke_tool(chat.cfg, chat.budget, chat.model, choice, **kwargs)

        reason, state, _ = select('keyed_unauth')
        self.assertEqual(state, '被拒绝')
        self.assertIn('not an authorized candidate', reason)
        self.assertEqual(select('unknown_caps', tools=chat_tools.tool_schemas(chat))[1], '成功')
        chat.model_router.invoke_tool(chat.cfg, chat.budget, chat.model, {'action': 'reset'})
        self.assertEqual(chat.send('Run with tools', autonomy=True), 'Authorized backup ok.')
        self.assertEqual(self.sent_models(), ['fake-primary', 'fake-unknown-caps', 'fake-backup'])

        self.assertEqual(select('backup', tools=chat_tools.tool_schemas(chat))[1], '成功')
        save_fallbacks(chat.cfg.models, [])
        self.calls.clear()
        self.assertRaises(RequestFailed, chat.send, 'After revocation')
        # A fresh user message can try the primary, never the newly revoked backup.
        self.assertEqual(self.sent_models(), ['fake-primary'])

    def test_budget_insufficient_skips_expensive_or_blocks_all(self):
        chat = self._make_chat({
            'fake-expensive': lambda req: _reply(req, 'Too pricey'),
            'fake-backup': lambda req: _reply(req, 'Cheap backup ok.'),
        }, daily=Decimal('1'))
        chat.cfg.models.use('peter', 'builtin:expensive')

        self.assertEqual(chat.send('Stay under 1 CNY'), 'Cheap backup ok.')
        self.assertEqual(self.sent_models(), ['fake-backup'])

        # With tiny budget where even backup cannot fit -> BudgetExceeded, zero calls.
        self.calls.clear()
        chat.cfg.models.save({'limits': {'daily_cny': '0.0001', 'monthly_cny': '300'}})
        self.assertRaises(BudgetExceeded, chat.send, 'No budget left')
        self.assertEqual(self.calls, [])

    def _retry_chat(self, first, retry, **options):
        return self._make_chat({
            'fake-primary': Mock(side_effect=[httpx.Response(200, json=completion_json('fake-primary', tool_calls=first)),
                                              _error()]),
            'fake-backup': Mock(side_effect=[httpx.Response(200, json=completion_json('fake-backup', tool_calls=retry)),
                                             httpx.Response(200, json=completion_json('fake-backup', 'Done.'))]),
        }, **options)

    def test_mid_turn_failure_preserves_receipts_for_manual_retry_on_another_model(self):
        for state in ('成功', '结果未知'):
            with self.subTest(state=state):
                tools = FakeTools()
                tools.next_state = state
                call = {'path': 'note.txt', 'content': 'v1'}
                chat = self._retry_chat([_tool_call('first', 'scribble', call)],
                                        [_tool_call('duplicate', 'scribble', call)], tools=tools, data_dir='data-' + state)
                chat.cfg.models.use('peter', 'builtin:primary')
                self.assertRaises(RequestFailed, chat.send, 'Write note.txt and report')
                self.assertEqual(self.sent_models(), ['fake-primary'] * 2)
                original = next(r for r in chat.store.read('test/chat.jsonl') if r['role'] == 'user')
                chat.cfg.models.use('peter', 'builtin:backup')
                self.assertEqual(chat.send('Try again.', persist_user=False,
                                           retry_of_request_id=original['request_id']), 'Done.')
                self.assertEqual(len(tools.invocations), 1)
                result = next(m['content'] for m in self.calls[-1]['messages'] if m.get('tool_call_id') == 'duplicate')
                self.assertIn('already completed' if state == '成功' else 'unconfirmed', result)
                self.assertNotIn('unconfirmed' if state == '成功' else 'already completed', result)

    def test_request_reply_only_reuses_the_matching_append(self):
        def write(*entries):
            return [_tool_call(f'write-{i}', 'scribble', dict(operation='append', path=path, content=text))
                    for i, (path, text) in enumerate(entries)]

        chat = self._retry_chat(write(('note.txt', 'A')),
                                write(('./note.txt', 'A'), ('./note.txt', 'B'), ('other.txt', 'A')), real_files=True)
        first, second = (chat.files.workspace / name for name in ('note.txt', 'other.txt'))
        first.write_text('')
        second.write_text('')
        chat.cfg.models.use('peter', 'builtin:primary')
        self.assertRaises(RequestFailed, chat.send, 'Append A and B to note.txt, then A to other.txt.')
        self.assertEqual(first.read_text(), 'A')
        chat.cfg.models.use('peter', 'builtin:backup')
        _run_inputs(chat, ChatAction('request_reply', {}))
        self.assertEqual((first.read_text(), second.read_text()), ('AB', 'A'))

    def _activity_runner(self, chat):
        hub = self.hub(chat)
        hub.activity.set(True)
        return AutonomyController(chat, hub)

    def _resume_due(self, chat, runner=None):
        task = chat.paused_tasks.claim_due_paused_task(chat)
        self.assertIsNotNone(task)
        resume_claimed(chat, task, runner.hub.output if runner else chat.output, runner=runner)
        return task

    def _paused_alarm(self, *extra):
        self.now_dt = datetime.now().astimezone()
        chat, recover = self._offline_chat('Done.')
        runner = self._activity_runner(chat)
        at = (self.now_dt - timedelta(minutes=1)).isoformat()
        alarms = [dict(alarm_id=str(i), state='pending', reason=note, at=at)
                  for i, note in enumerate(('SYNTHETIC_ALARM_TEST', *extra))]
        chat.store.replace('test/autonomy-alarm.json', {'alarms': alarms})
        self.assertTrue(runner.claim_due())
        runner.run()
        task = chat.paused_tasks.paused_task()
        self.assertEqual(task['status'], 'waiting')
        self.assertEqual(runner._read_alarms()[0]['state'], 'claimed')
        self.assertEqual(runner._missed_alarm_text(), '')
        saved = json.loads(chat.paused_tasks.path.read_text(encoding='utf-8'))
        self.assertFalse(saved['alarms'])
        self.assertEqual([a['reason'] for a in saved['paused_tasks'][0]['alarms']], [a['reason'] for a in alarms])
        self.assertNotIn('paused_tasks', json.loads(chat.model_router.path.read_text(encoding='utf-8')))
        return recover, chat, runner, task

    def test_alarm_retry_only_consumes_once_after_restart_and_model_receives_note(self):
        from veil.chat.tool_dispatch import _execute_tool_call

        def invoke(name, **args):
            call = SimpleNamespace(function=SimpleNamespace(name=name, arguments=json.dumps(args)))
            return _execute_tool_call(chat, call, 'request', 'call', False).result

        recover, chat, runner, task = self._paused_alarm('KEEP_THIS_NOTE')
        alarms = list(map(json.loads, json.loads(invoke('my_log', view='alarms'))['text'].splitlines()))
        self.assertEqual([a['state'] for a in alarms], ['waiting_for_recovery'] * 2)
        invoke('set_my_alarm', at='', cancel=alarms[0]['alarm_id'])
        recover()
        self._advance(3600)
        restarted = self._make_chat(authorized=None)
        runner = self._activity_runner(restarted)
        self._resume_due(restarted, runner)
        self.assertEqual(restarted.paused_tasks.paused_task(task['id'])['status'], 'completed')
        self.assertEqual({a['state'] for a in runner._read_alarms()}, {'cancelled', 'consumed'})
        self.assertEqual(len(chat.store.read('test/autonomy.jsonl')), 1)
        payload = str(self.calls[-1]['messages'])
        self.assertIn('Scheduled wake note:', payload)
        self.assertNotIn('Scheduled wake report for', payload)
        self.assertEqual(payload.count('KEEP_THIS_NOTE'), 1)
        self.assertNotIn('SYNTHETIC_ALARM_TEST', payload)

        _, chat, runner, _ = self._paused_alarm()
        invoke('set_my_alarm', at='', cancel='all')
        self.assertFalse(chat.paused_tasks.has_paused_tasks())
        self.assertEqual(runner._read_alarms()[0]['state'], 'cancelled')

    def test_snapshot_and_restart_preserve_claim_when_routing_is_unreadable(self):
        _, chat, runner, _ = self._paused_alarm()
        chat.model_router.path.write_text('{', encoding='utf-8')
        runner.hub.autonomy = runner
        with patch.object(chat.paused_tasks, 'save', side_effect=AssertionError):
            runner.hub.snapshot(0, context='brief')
            self.assertFalse(runner.due())
        restarted = type(runner)(chat, runner.hub)
        self.assertEqual(restarted._read_alarms()[0]['state'], 'claimed')
        self.assertEqual(restarted.set_my_alarm(dict(at='', cancel='all'))[1], '成功')
        self.assertFalse(chat.paused_tasks.has_paused_tasks())
        self.assertEqual(chat.model_router.path.read_text(encoding='utf-8'), '{')

    def test_existing_waiting_work_moves_once_even_after_interrupted_import(self):
        chat, recover = self._offline_chat('Recovered.')
        routes = {'candidates': {}, 'paused_tasks': [{
            'id': 'existing', 'request_id': 'original', 'status': 'waiting', 'autonomy': True, 'role': 'autonomy',
            'autonomy_run_id': self.now_dt.isoformat(), 'wake_reason': 'Existing note', 'failed_candidates': [],
            'resume_attempts': 3, 'max_resume_attempts': 3,
        }]}
        chat.store.replace('test/autonomy-alarm.json', {'alarms': []})
        for _ in range(2):
            chat.model_router.path.write_text(json.dumps(routes), encoding='utf-8')
            chat = self._make_chat(authorized=None)
            self.assertEqual(len(chat.paused_tasks.read()['paused_tasks']), 1)
            self.assertNotIn('paused_tasks', json.loads(chat.model_router.path.read_text(encoding='utf-8')))
        recover()
        self.assertEqual(self._resume_due(chat, self._activity_runner(chat))['id'], 'existing')
        self.assertIn('Existing note', str(self.calls[-1]['messages']))

    def test_cancelled_alarm_recovery_marks_missed_only_after_terminal_state(self):
        _, chat, runner, task = self._paused_alarm()
        chat.paused_tasks.cancel_paused_task(task_id=task['id'])
        self.assertEqual(json.loads(chat.paused_tasks.path.read_text(encoding='utf-8'))['alarms'][0]['state'], 'missed')
        self.assertIn('wake recovery ended before model input', runner._missed_alarm_text())
        self.assertIsNone(chat.paused_tasks.claim_due_paused_task(chat))

    def test_alarm_waits_offline_then_resumes_once_after_restart(self):
        recover, chat, runner, task = self._paused_alarm()
        before = len(self.calls), chat.store.read('costs.jsonl'), chat.paused_tasks.path.read_bytes()
        with patch('veil.core.model_routing._internet_connected', return_value=False):
            for _ in range(6):
                self._advance(3600)
                self.assertIsNone(chat.paused_tasks.claim_due_paused_task(chat))
            self.assertEqual(before, (len(self.calls), chat.store.read('costs.jsonl'), chat.paused_tasks.path.read_bytes()))
            chat = self._make_chat(authorized=None)
            runner = self._activity_runner(chat)
            self.assertIsNone(chat.paused_tasks.claim_due_paused_task(chat))
        recover()
        self.assertEqual(self._resume_due(chat, runner)['id'], task['id'])
        self.assertEqual(len(self.calls), before[0] + 1)
        self.assertEqual(runner._read_alarms()[0]['state'], 'consumed')
        self.assertEqual(len(chat.store.read('test/autonomy.jsonl')), 1)
        self.assertIsNone(chat.paused_tasks.claim_due_paused_task(chat))

    def test_connection_lost_between_claim_and_send_keeps_original_wake(self):
        def disconnect(_):
            online.return_value = False
            raise httpx.ConnectError('offline before send')

        chat = self._make_chat({'fake-primary': disconnect}, authorized=[])
        runner = self._activity_runner(chat)
        with patch('veil.core.model_routing._internet_connected', return_value=True) as online:
            with chat.background_turn(self.now_dt.isoformat()), self.assertRaises(RequestFailed):
                chat.send('Resume after reconnect.', autonomy=True)
            self.assertEqual(chat.budget.totals(), (Decimal(0), Decimal(0), Decimal(0)))
            self.assertIsNone(chat.paused_tasks.claim_due_paused_task(chat))
            online.return_value = True
            self.handlers['fake-primary'] = lambda req: _reply(req, 'Back online.')
            self._resume_due(chat, runner)
            self.assertEqual(chat.paused_tasks.paused_task()['status'], 'completed')

    def test_unsent_connection_failure_yields_before_backup_dispatch(self):
        interrupted = False

        def disconnect(_):
            nonlocal interrupted
            interrupted = True
            raise httpx.ConnectError('fictional connection interrupted')

        chat = self._make_chat({'fake-primary': disconnect,
                                       'fake-backup': lambda req: _reply(req, 'Unexpected backup.')})
        with patch('veil.core.model_routing._internet_connected', return_value=True), chat.background_turn(
                self.now_dt.isoformat(), should_yield=lambda: interrupted):
            chat.send('Synthetic wake', autonomy=True)
        self.assertEqual(self.sent_models(), ['fake-primary'])
        self.assertEqual(chat.budget.totals(), (Decimal(0), Decimal(0), Decimal(0)))

    def test_backup_can_restore_a_file_but_cannot_replay_a_primary_append(self):
        def writes(step, req):
            append = {'operation': 'append', 'path': 'log.txt', 'content': 'entry'}
            version = {'path': 'draft.txt', 'content': 'B' if step == 4 else 'A'}
            calls = [_tool_call(f'write-{step}', 'scribble', version)]
            if step == 1:
                calls.insert(0, _tool_call('draft', 'scribble', {'path': 'draft.txt', 'content': 'B'}))
            if step in (1, 5):
                calls.append(_tool_call(f'append-{step}', 'scribble', append))
            return calls

        chat = self._replay_chat(writes, last=5, real_files=True)
        chat.cfg.autonomy['max_tool_steps'] = 8
        log = chat.files.workspace / 'log.txt'
        log.write_text('')
        invoke = chat.tools.invoke

        def short_receipt(name, args, *pos, **kw):
            text, state, path = invoke(name, args, *pos, **kw)
            if args.get('operation') == 'append':
                text = TruncatedToolResult(text[:5])
            return text, state, path

        runner = self._activity_runner(chat)
        with patch.object(chat.tools, 'invoke', short_receipt):
            runner.run()
        self.assertEqual(self.calls[-1]['model'], 'fake-backup')
        result = next(m['content'] for m in self.calls[-1]['messages'] if m.get('tool_call_id') == 'append-5')
        self.assertIn('already succeeded', result)
        self.assertNotIn('unverified', result)
        self.assertEqual((chat.files.workspace / 'draft.txt').read_text(), 'A')
        self.assertEqual(log.read_text(), 'entry')
        self.assertEqual(runner.status()['activity_history'][-1]['result'], '已结束')
        rows = [r for r in chat.store.read('test/tools.jsonl') if r['state'] != '进行中']
        self.assertEqual([r['state'] for r in rows], ['成功', '成功', '成功', '已存在', '成功', '成功', '已存在'])
        self.assertEqual((rows[2]['fact_status'], rows[2]['result_state']), ('succeeded', '已截断'))
        self._assert_ended_after_restart()

    def test_backup_can_rewrite_after_version_restore(self):
        import re

        def restore(step, req):
            draft = {'path': 'draft.txt'}
            if step == 1:
                calls = [_tool_call(letter, 'scribble', dict(draft, content=letter)) for letter in 'AB']
                calls.append(_tool_call('versions', 'case_the_lab', dict(draft, operation='versions')))
            elif step == 2:
                listing = next(m['content'] for m in req['messages'] if m.get('tool_call_id') == 'versions')
                stamp = re.search(r'\d{8}T\d{12}', listing).group()
                calls = [_tool_call('restore', 'scribble', dict(draft, operation='restore', version=stamp))]
            else:
                calls = [_tool_call('rewrite', 'scribble', dict(draft, content='B'))]
            return calls

        chat = self._replay_chat(restore, fail=3, last=4, real_files=True)
        chat.cfg.autonomy['max_tool_steps'] = 8
        self._activity_runner(chat).run()
        self.assertEqual(self.calls[-1]['model'], 'fake-backup')
        rows = [r for r in chat.store.read('test/tools.jsonl') if r.get('file_operation')]
        self.assertEqual([r['file_operation'] for r in rows], ['write', 'write', 'restore', 'write'])
        self.assertEqual((chat.files.workspace / 'draft.txt').read_text(), 'B')
        self.assertEqual(rows[2]['lab_outputs'], ['draft.txt'])

    def test_missing_file_can_be_created_and_edited_once_across_failover(self):
        def edit(nl):
            return {'operation': 'edit', 'path': 'note.txt',
                    'edits': [{'oldText': 'top' + nl, 'newText': f'top{nl}item{nl}'}]}

        def rewrite(step, req):
            writes = {1: [edit('\n'), {'operation': 'delete', 'path': 'note.txt'}],
                      2: [{'path': 'note.txt', 'content': 'top\r\n'}, edit('\n')],
                      4: [dict(edit('\r\n'), path='./note.txt')]}
            calls = [_tool_call(f'write-{step}-{i}', 'scribble', args) for i, args in enumerate(writes[step])]
            return calls

        chat = self._replay_chat(rewrite, fail=3, last=4, real_files=True)
        runner = self._activity_runner(chat)
        runner.run()
        self.assertEqual(runner.status()['activity_history'][-1]['result'], '已结束')
        self.assertEqual(self.calls[-1]['model'], 'fake-backup')
        states = [r['state'] for r in chat.store.read('test/tools.jsonl') if r['state'] != '进行中']
        self.assertEqual(states, ['被拒绝', '被拒绝', '成功', '成功', '已存在'])
        self.assertEqual((chat.files.workspace / 'note.txt').read_bytes(), b'top\r\nitem\r\n')

    def _replay_chat(self, batch, *, fail=2, last=3, **options):
        def endpoint(req):
            step = len(self.calls)
            if step == fail:
                return _error()
            return _reply(req, tool_calls=batch(step, req)) if step <= last else _reply(req, 'Done.')

        return self._make_chat(endpoint, **options)

    def test_autonomous_failover_reuses_sent_bubble_and_generated_image(self):
        def draw(step, req):
            picture, message = {'prompt': 'boat'}, {'text': 'A', 'done': False}
            if step == 3:
                picture.update(prompt=' boat ', include_self_reference=False)
                message.update(done=True, voice=False)
            return [_tool_call(f'pic-{step}', 'generate_image', picture), _tool_call(f'msg-{step}', 'bubble_up', message)]

        self._primary_provider('fake-primary', 'https://primary.example.invalid/v1', 'provider_output_tokens = 4096')
        png = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='
        usage = {'input_tokens': 14, 'output_tokens': 64}
        cases = [
            (httpx.Response(200, json={'data': [{'b64_json': png}], 'usage': usage}), '成功'),
            (httpx.Response(200, json={'data': [], 'usage': usage}), '结果未确认'),
            (httpx.Response(504, text='gateway timeout'), '结果未确认'),
            (httpx.ReadTimeout('no response'), '结果未确认'),
            (httpx.ConnectError('not dispatched'), '出错'),
        ]
        for i, (outcome, expected) in enumerate(cases):
            with self.subTest(outcome=outcome):
                chat = self._replay_chat(draw, data_dir=f'data-{i}')
                chat.attachment_saver = lambda *_: None
                chat.voice = lambda *_: None
                chat.cfg.models.use('image_gen', 'builtin:primary')
                with patch('veil.core.model_client.connection_pool') as pool:
                    post = pool.return_value.post
                    post.side_effect = [outcome, outcome]
                    with chat.background_turn(self.now_dt.isoformat(), run_budget=Decimal('1')):
                        chat.send('Send a message and draw a boat.', autonomy=True)
                self.assertEqual(self.calls[-1]['model'], 'fake-backup')
                retry = isinstance(outcome, httpx.ConnectError)
                self.assertEqual(post.call_count, 2 if retry else 1)
                charges = [r for r in chat.store.read('costs.jsonl') if r['type'] == 'settle'
                           and r.get('accounting', '').startswith('image-gen') and Decimal(r['amount'])]
                self.assertEqual(len(charges), 0 if retry else 1)
                self.assertEqual([r['content'] for r in chat.store.read(chat.path) if r.get('role') == 'assistant'], ['A'])
                states = [r['state'] for r in chat.store.read('test/tools.jsonl') if r['state'] != '进行中']
                replay = '已存在' if expected == '成功' else '被拒绝'
                self.assertEqual(states, [expected, '成功', expected if retry else replay, '已存在'])

    def test_failover_reuses_the_delivered_virtual_cards_and_caption(self):
        from veil.life import wallet
        from veil.life.virtual_cards import act_on_virtual_card

        def cards(step, req):
            gift = {'content': 'a boat'} if step == 1 else {'content': 'a boat', 'icon': '🎁'}
            text = 'First\nSecond<heart>private</heart>' if step == 1 else 'First\r\nSecond'
            return [_tool_call('pay', 'bubble_up', {'transfer': {'amount': 2 if step == 1 else 2.0}}),
                     _tool_call('gift', 'bubble_up', {'gift': gift, 'text': text})]

        chat = self._replay_chat(cards)
        wallet.update(chat, {'action': 'reward', 'amount_cents': 600}, actor='user')
        with chat.background_turn(self.now_dt.isoformat(), run_budget=Decimal('1')):
            chat.send('Send a transfer and a gift.', autonomy=True)
        self.assertEqual(self.calls[-1]['model'], 'fake-backup')
        sent = [r for r in chat.store.read(chat.path) if r.get('role') == 'assistant']
        self.assertEqual([r.get('virtual_card', {}).get('type') or r['content'] for r in sent],
                         ['transfer', 'gift', 'First', 'Second'])
        act_on_virtual_card(chat, 'user', sent[0]['message_id'], 'receive')
        self.assertEqual(wallet.snapshot(chat)['pocket_cents'], 400)

    def test_failover_does_not_queue_the_same_bubble_twice(self):
        def bubble(step, req):
            text = 'First\nSecond' if step == 1 else 'First\r\nSecond'
            return [_tool_call(f'msg-{step}', 'bubble_up', {'text': text, 'done': False})]

        chat = self._replay_chat(bubble)
        runner = self._activity_runner(chat)
        runner.hub.input_coordinator.set_composing(True)
        runner.run()
        self.assertEqual(runner.status()['activity_history'][-1]['result'], '搁置')
        runner.hub.input_coordinator.set_composing(False)
        self.assertEqual(self.calls[-1]['model'], 'fake-backup')
        self.assertFalse(any(r.get('role') == 'assistant' for r in chat.store.read(chat.path)))
        chat.outbox.flush()
        sent = [r['content'] for r in chat.store.read(chat.path) if r.get('role') == 'assistant']
        self.assertEqual(sent, ['First', 'Second'])
        self.assertEqual(runner.status()['activity_history'][-1]['result'], '已结束')

        self._assert_ended_after_restart()

    def _assert_ended_after_restart(self):
        def history(req):
            if req['messages'][-1]['role'] == 'tool':
                record = req['messages'][-1]['content']
                self.assertIn('Ended:', record)
                self.assertNotIn('deferred', record)
                self.assertNotIn('Partially complete', record)
                return _reply(req, 'Checked.')
            self.assertIn('my_log', [t['function']['name'] for t in req['tools']])
            return _tool_reply(req, 'log', 'my_log', {})

        self._advance(3600)
        restarted = self._make_chat(history, authorized=None)
        self.assertEqual(restarted.send('Check your activity.'), 'Checked.')

    def test_resume_reuses_remaining_steps_but_not_provider_call_ids(self):
        messages, wake = self._resume_bubble(['second', 'over limit'], limit=2)
        self.assertEqual(messages, ['first', 'second'])
        self.assertEqual(len(wake['tools']), 2)
        self.assertIn('2 个工具步骤', wake['result_reason'])

    def test_resume_does_not_repeat_a_delivered_message_when_done_changes(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                messages, wake = self._resume_bubble(['first'], limit=3, legacy=legacy)
                self.assertEqual(messages, ['first'])
                self.assertEqual(wake['result'], '已结束')
                self.assertEqual(wake['tools'][-1]['state'], '已存在')

    def _resume_bubble(self, remaining, *, limit, legacy=False):
        self.now_dt = datetime.now().astimezone()
        self._write_character(CHARACTER_TOML + f'\n[autonomy]\nmax_tool_steps = {limit}\n')
        recovering = False

        def endpoint(req):
            if req['messages'][-1]['role'] == 'tool':
                if not recovering:
                    return _error()
                return _reply(req, 'Done.')
            parts = remaining if recovering else ['first']
            calls = [_tool_call(f'call_{i}', 'bubble_up', {'text': text, 'done': recovering}) for i, text in enumerate(parts)]
            return _reply(req, tool_calls=calls)

        chat = self._make_chat(endpoint, data_dir=f'data-{legacy}')
        runner = self._activity_runner(chat)
        runner.run()
        if legacy:
            ledger = 'test/tools.jsonl'
            chat.store.rewrite_records(ledger, range(len(chat.store.read(ledger))),
                                  lambda _, row: {k: v for k, v in row.items() if k != 'effect_hash'})
        recovering = True
        restarted, task = self._restart_wake(runner, data_dir=f'data-{legacy}')
        self.assertEqual(restarted.paused_tasks.paused_task()['status'], 'completed')
        wake, = chat.store.read('test/autonomy.jsonl')
        return [r['content'] for r in chat.store.read(chat.path) if r.get('role') == 'assistant'], wake

    def test_stop_all_overrides_final_failure_on_initial_and_resumed_wake(self):
        from veil.server.http_chat import ChatRoutes

        def offline(req):
            if len(self.calls) == stop_at:
                response = ChatRoutes._post_stop(SimpleNamespace(hub=runner.hub), {'scope': 'all'})
                self.assertEqual(response.status_code, 200)
            return _error()

        for stop_at in (2, 4):
            with self.subTest(stop_at=stop_at):
                chat = self._make_chat(offline, data_dir=str(stop_at))
                runner = self._activity_runner(chat)
                runner.hub.busy = stop_at == 2
                runner.run()
                if stop_at == 2:
                    self.assertIsNone(chat.paused_tasks.paused_task())
                else:
                    self.assertEqual(chat.paused_tasks.paused_task()['status'], 'waiting')
                    self._advance(3600)
                    chat = self._make_chat(authorized=None, data_dir=str(stop_at))
                    runner = self._activity_runner(chat)
                    chat.activity_enabled = runner.activity.enabled
                    task = chat.paused_tasks.claim_due_paused_task(chat)
                    runner.hub.busy = True
                    resume_claimed(chat, task, runner.hub.output, runner=runner)
                    self.assertEqual(chat.paused_tasks.paused_task(task['id'])['status'], 'cancelled')
                    self.assertEqual(runner.status()['activity_history'][-1]['result'], '被打断')
                    wake, = chat.store.read('test/autonomy.jsonl')
                    self.assertNotIn('503', wake['result_reason'])
                    self.assertEqual(wake['result'], '被打断')
                self.assertEqual(len(self.calls), stop_at)
                self.assertEqual(runner.rows[-1]['result'], '被打断')

    def _restart_wake(self, runner, **options):
        self._advance(3600)
        chat = self._make_chat(authorized=None, **options)
        runner.hub.chat = chat
        chat.activity_enabled = runner.activity.enabled
        return chat, self._resume_due(chat, AutonomyController(chat, runner.hub))

    def test_resuming_an_older_wake_does_not_repeat_its_append(self):
        self.now_dt = datetime.now().astimezone()
        recovering = False

        def endpoint(req):
            if req['messages'][-1]['role'] == 'tool':
                if recovering:
                    self.assertIn('already succeeded', req['messages'][-1]['content'])
                    return _reply(req, 'Done.')
                return _error()
            target = './log.txt' if recovering else 'log.txt'
            return _tool_reply(req, 'append', 'scribble', dict(path=target, operation='append', content='A'))

        chat = self._make_chat(endpoint, real_files=True)
        path = chat.files.workspace / 'log.txt'
        path.write_text('')
        runner = self._activity_runner(chat)
        runner.run()
        original = chat.paused_tasks.paused_task()
        self.assertEqual(path.read_text(), 'A')
        self._advance(15)
        runner.run()
        recovering = True
        restarted, task = self._restart_wake(runner, real_files=True)
        self.assertEqual(task['autonomy_run_id'], original['autonomy_run_id'])
        self.assertEqual(path.read_text(), 'A')
        wake = next(r for r in chat.store.read('test/autonomy.jsonl') if r['started_at'] == task['autonomy_run_id'])
        self.assertEqual(wake['result'], '已结束')
        self.assertEqual(restarted.paused_tasks.paused_task(task['id'])['status'], 'completed')

    def test_resumed_wake_cannot_reopen_tools_after_closing_failure(self):

        def endpoint(request):
            if len(self.calls) == 2:
                return _tool_reply(request, 'write-once', 'scribble', {'path': 'one.txt', 'content': 'done'})
            return _error()

        chat = self._make_chat({'fake-primary': endpoint}, authorized=[])
        chat.cfg.autonomy['max_tool_steps'] = 1
        chat.activity_enabled = lambda: True
        with chat.background_turn('one-wake'), self.assertRaises(RequestFailed):
            chat.send('Write one file.', autonomy=True)
        self._advance(3600)
        task = self._resume_due(chat)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(len(chat.tools.invocations), 1)
        self.assertEqual(chat.paused_tasks.paused_task(task['id'])['status'], 'exhausted')
        chat.cfg.autonomy['max_tool_steps'] = 2
        self._advance(3600)
        self.assertIsNone(chat.paused_tasks.claim_due_paused_task(chat))

    def test_failed_autonomy_resume_does_not_create_another_task(self):
        chat, recover = self._offline_chat('Recovered after the outage.')
        wake_id = 'same-wake'
        chat.activity_enabled = lambda: True
        with chat.background_turn(wake_id), self.assertRaises(RequestFailed):
            chat.send('Continue this wake.', autonomy=True)
        previous = chat.paused_tasks.paused_task()
        self.assertIsNotNone(previous)
        self.assertEqual(Decimal(previous['cost_cny']), chat.budget.wake_cost(chat.cfg.id, wake_id))
        for _ in range(5):
            self._advance(3600)
            self._resume_due(chat)
            current = chat.paused_tasks.paused_task(previous['id'])
            self.assertEqual(current['status'], 'waiting')
            self.assertNotIn('max_resume_attempts', current)
            self.assertIsNone(chat.paused_tasks.claim_due_paused_task(chat))
            self.assertEqual(Decimal(current['cost_cny']), chat.budget.wake_cost(chat.cfg.id, wake_id))
            self.assertEqual(current['request_id'], previous['request_id'])
        recover()
        self._advance(3600)
        self._resume_due(chat)
        self.assertEqual(chat.paused_tasks.paused_task(previous['id'])['status'], 'completed')
        self.assertIsNone(chat.paused_tasks.claim_due_paused_task(chat))

    def test_autonomous_wake_resume_keeps_id_and_delivers_real_bubble(self):
        def endpoint(req):
            if self.sent_models().count('fake-backup') == 1:
                self.assertTrue(reopened_hub.autonomy_busy)
                self.assertFalse(any(m.get('role') == 'tool' for m in req['messages']))
                self.assertTrue(any(t['function']['name'] == 'bubble_up' for t in req['tools']))
                args = {'text': 'A real resumed bubble.\nSecond line.'}
                return _tool_reply(req, 'resume-send', 'bubble_up', args)
            self.assertTrue(any(m.get('role') == 'tool' and 'queued' in str(m.get('content')) for m in req['messages']))
            return _reply(req, 'Finished the wake.')

        chat, recover = self._offline_chat('Back to ordinary chat.')
        controller = self._activity_runner(chat)
        activity = controller.activity
        controller.run()
        waiting = chat.paused_tasks.paused_task()
        self.assertIsNotNone(waiting, controller.rows[-1].get("result_reason"))
        self.assertEqual(waiting['status'], 'waiting')
        self.assertEqual(waiting['autonomy_run_id'], controller.rows[-1]['started_at'])
        self.assertIsNone(chat.bg)

        self.calls.clear()
        self.handlers['fake-backup'] = endpoint
        self._advance(3600)
        restarted = self._make_chat(authorized=None)
        reopened_hub = Hub(restarted.cfg.name, activity)
        reopened_hub.chat = restarted
        reopened = AutonomyController(restarted, reopened_hub)
        restarted.activity_enabled = activity.enabled
        # This independent wake was already waiting when the user paused a different goal.
        restarted.long_tasks.invoke('quest_update', {'action': 'create', 'title': 'Other', 'goal': 'Other goal'})
        restarted.long_tasks.edit_from_desktop(restarted.long_tasks.read()['task_id'], {'state': 'paused'})
        due = restarted.paused_tasks.claim_due_paused_task(restarted)
        self.assertIsNotNone(due)
        normal_output, normal_approval = restarted.output, restarted.approval
        reopened_hub.input_coordinator.set_composing(True)
        resume_claimed(restarted, due, reopened_hub.output, runner=reopened)
        self.assertFalse(reopened_hub.autonomy_busy)
        self.assertEqual(restarted.long_tasks.read()['status'], 'paused')
        from veil.server.activity_view import tool_activity_snapshot
        self.assertEqual(tool_activity_snapshot(reopened_hub)[0][-1]['state'], '已暂缓')
        self.assertEqual(reopened.rows[0]['result'], '搁置')
        self.assertEqual(reopened.rows[0]['tools'][0]['state'], '已暂缓')
        reopened_hub._flush_autonomy_messages()
        self.assertFalse(any(row.get('content') == 'A real resumed bubble.'
                             for row in chat.store.read('test/chat.jsonl')))
        self.assertFalse(any(event.get('text') == 'A real resumed bubble.' for event in reopened_hub.events))
        reopened_hub.input_coordinator.set_composing(False)
        reopened_hub._flush_autonomy_messages()
        reopened_hub._flush_autonomy_messages()
        task = restarted.paused_tasks.paused_task()
        self.assertEqual(task['status'], 'completed', str(restarted.turn.tool_summaries) or task.get('failure_reason'))
        self.assertEqual(Decimal(task['cost_cny']), restarted.budget.wake_cost('test', task['autonomy_run_id']))
        self.assertEqual(task['pending_cny'], '0')
        saved = json.loads(restarted.paused_tasks.path.read_text(encoding='utf-8'))
        self.assertTrue(all({'cost_cny', 'pending_cny'}.isdisjoint(r) for r in saved['paused_tasks']))
        found = [row for row in chat.store.read('test/chat.jsonl') if row.get('content') == 'A real resumed bubble.']
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]['autonomy_run_id'], waiting['autonomy_run_id'])
        history, = chat.store.read('test/autonomy.jsonl')
        self.assertEqual(history, reopened.rows[0])
        self.assertEqual(history['cost_cny'], task['cost_cny'])
        queued = history['tools'][0]['queued_ids']
        sent = [r for r in chat.store.read('test/chat.jsonl') if r.get('autonomy_run_id') == waiting['autonomy_run_id']]
        self.assertEqual(queued, [r['message_id'] for r in sent])
        self.assertEqual([r['content'] for r in sent], ['A real resumed bubble.', 'Second line.'])
        self.assertEqual(tool_activity_snapshot(reopened_hub)[0][-1]['state'], '成功')
        activity_row = reopened.status()['activity_history'][-1]
        self.assertEqual(activity_row['result'], '已结束')
        self.assertEqual([(t['tool'], t['state']) for t in activity_row['tools']], [('bubble_up', '成功')])
        self.assertIn('A real resumed bubble.', [e.get('text') for e in reopened_hub.events if e.get('kind') == 'assistant'])
        self.assertEqual(restarted.turn.actual_model['model'], 'fake-backup')
        self.assertIsNone(restarted.bg)
        self.assertIs(restarted.output, normal_output)
        self.assertIs(restarted.approval, normal_approval)
        recover()
        self.assertEqual(restarted.send('Are you back?'), 'Back to ordinary chat.')
        ordinary = next(row for row in reversed(chat.store.read('test/chat.jsonl')) if row.get('role') == 'assistant')
        self.assertEqual(ordinary['content'], 'Back to ordinary chat.')
        self.assertFalse(ordinary.get('autonomy_run_id'))

    def test_resumed_autonomy_charges_the_same_wake(self):
        self._write_character(CHARACTER_TOML + '\n[autonomy]\nmax_tool_steps = 24\n')

        pages = []

        def endpoint(req):
            check = next(t['function'] for t in req['tools'] if t['function']['name'] == 'my_log')
            self.assertIn('current', check['parameters']['properties']['view']['enum'])
            if len(self.calls) > 1:
                receipt = next(m['content'] for m in reversed(req['messages']) if m.get('role') == 'tool')
                pages.append(json.loads(next(line for line in receipt.splitlines() if line.startswith('{'))))
            offset = pages[-1]['next_offset'] if pages else 0
            if offset is None and sum(p['next_offset'] is None for p in pages) < 2:
                offset = 0
            if offset is not None:
                return _tool_reply(req, f'history-{len(pages)}', 'my_log', dict(view='current', offset=offset))
            return _reply(req, 'Finished.')

        chat = self._make_chat({'fake-primary': endpoint}, real_files=True)
        wake_id = 'wake-original'
        item = chat.pending_approvals.add('Wake grant', kind='budget', amount_cny='1',
                                          target={'activity': 'autonomy'})
        chat.pending_approvals.decide(item['id'], 'approved')
        grant = chat.pending_approvals.take_next_budget_grant(lambda: False, wake_id=wake_id)
        self.assertEqual(grant, 1)
        chat.budget.autonomy_daily = Decimal('0.01')
        with chat.background_turn(wake_id, run_budget=Decimal('0.05')):
            reserve = chat.budget.reserve_amount(chat.cfg.id, 'fake-primary', Decimal('0.01'), 'test')
            chat.budget.settle_estimate(reserve, 'test')
            for index in range(17):
                chat.store.append('test/tools.jsonl', dict(tool='read_notes' if index < 16 else 'scribble',
                             path=f'note-{index}' + '文' * 150, state='成功', result_state='已截断', autonomy_run_id=wake_id))
            with chat.budget.granted(grant):
                chat.paused_tasks.save_paused_task(
                    chat, request_id='original-request',
                    goal='Finish the note', input_text='Finish the note',
                    failure_reason='retry after cooldown',
                )
        self.assertIsNone(chat.bg)
        task = chat.paused_tasks.paused_task()
        self.assertNotIn('completed_results', task)
        context = json.loads(chat.paused_tasks.resume_context(task))
        prior = context['prior_tools'][-1]
        self.assertEqual((context['prior_tool_count'], prior['tool']), (17, 'scribble'))
        self.assertEqual((prior['state'], prior['result_state']), ('succeeded', '已截断'))
        self.assertEqual(Decimal(task['autonomy_base_budget']), 0)
        self.assertEqual(task['autonomy_run_id'], wake_id)
        resume_claimed(chat, task, lambda *_: None)
        self.assertIn('note-16', json.dumps(self.calls[0]))
        half = len(pages) // 2
        self.assertGreater(half, 1)
        self.assertEqual(pages[:half], pages[half:])
        actions = json.loads(''.join(page['text'] for page in pages[:half]))
        self.assertEqual([a['tool'] for a in actions], ['read_notes'] * 16 + ['scribble'])
        self.assertTrue(any(row.get('wake_id') == wake_id for row in chat.store.read('costs.jsonl')))
        self.assertGreater(chat.budget.wake_cost(chat.cfg.id, wake_id), Decimal('0.01'))
        self.assertEqual(chat.budget.current_grant(), 0)
        self.assertIsNone(chat.bg.run_budget if chat.bg else None)

    def test_recalled_message_is_not_resent_when_model_recovers(self):
        marker = 'fixture: retract this'
        chat, recover = self._offline_chat('Recovered.')
        # The recall window in production uses real time; the fake clock must be near it so the
        # stored row time is inside the two-minute window.
        self.now_dt = datetime.now().astimezone()
        self.assertRaises(RequestFailed, chat.send, marker, message_id='recall-test')
        hub = self.hub(chat)
        hub.busy = False
        status, result = post_message_action(hub, {'action': 'recall', 'message_id': 'recall-test'})
        self.assertEqual((status, result['message']), (200, '消息已撤回。'))
        recover()
        self._advance(3600)
        restarted = self._make_chat(authorized=None)
        self.assertIsNone(restarted.paused_tasks.claim_due_paused_task(restarted))
        self.assertEqual(len(self.calls), 1)

    def test_resumed_activity_refreshes_task_calendar_and_keeps_alarm(self):
        self.now_dt = datetime.now().astimezone()
        chat, recover = self._offline_chat('Done.')
        runner = self._activity_runner(chat)
        chat.long_tasks.invoke('quest_update', dict(action='create', title='OLD_TITLE', goal='OLD_GOAL'))
        runner.claimed_wake_reason = 'Meet at the station'
        yesterday = self.now_dt - timedelta(days=1)
        chat.life_records.write(dict(kind='event', title='OLD_EVENT', date=yesterday.date().isoformat()), 'user')
        with patch('veil.autonomy.autonomy.datetime', wraps=datetime) as clock:
            clock.now.return_value = yesterday
            runner.run()
        task = chat.long_tasks.read()
        chat.long_tasks.edit_from_desktop(task['task_id'], dict(title='NEW_TITLE', content='NEW_GOAL'))
        chat.life_records.write(dict(kind='note', title='NEW_TODO', date=self.now_dt.date().isoformat()), 'user')
        self.calls.clear()
        recover()
        self._advance(3600)
        restarted = self._make_chat(authorized=None)
        reopened = self._activity_runner(restarted)
        restarted.activity_enabled = reopened.activity.enabled
        from veil.tools.user_notices import claim_due_scheduled_work
        with patch.object(reopened, 'in_quiet', return_value=True):
            self.assertIsNone(claim_due_scheduled_work(restarted))
        kind, due = claim_due_scheduled_work(restarted)
        self.assertEqual(kind, 'paused_task_resume')
        with patch.object(reopened, 'in_quiet', return_value=True):
            resume_claimed(restarted, due, reopened.hub.output, runner=reopened)
        self.assertFalse(self.calls)
        self.assertEqual(restarted.paused_tasks.paused_task()['status'], 'waiting')
        _, due = claim_due_scheduled_work(restarted)
        resume_claimed(restarted, due, reopened.hub.output, runner=reopened)
        call, = self.calls
        payload = str(call['messages'])
        for expected in ('NEW_TITLE', 'NEW_GOAL', 'NEW_TODO', 'Meet at the station'):
            self.assertIn(expected, payload)
        for stale in ('OLD_TITLE', 'OLD_GOAL', 'OLD_EVENT', 'now: nothing active'):
            self.assertNotIn(stale, payload)
        wake, = chat.store.read('test/autonomy.jsonl')
        self.assertEqual(wake['started_at'], due['autonomy_run_id'])

    def test_garden_continuation_is_not_owned_by_an_unrelated_goal(self):
        chat, recover = self._offline_chat('Back in the forum.')
        runner = self._activity_runner(chat)
        chat.long_tasks.invoke('quest_update', dict(action='create', title='Packing', goal='Pack'))
        with patch.object(runner, 'garden_wake_enabled', return_value=True):
            self.assertIsNotNone(runner.queue_garden_wake('forum_notification_available'))
            self.assertTrue(runner.claim_due())
            runner.run()
            self.assertFalse(chat.paused_tasks.paused_task()['task_id'])
            chat.long_tasks.edit_from_desktop(chat.long_tasks.read()['task_id'], {'state': 'completed'})
            recover()
            self._advance(3600)
            self._resume_due(chat, runner)
        self.assertEqual(chat.paused_tasks.paused_task()['status'], 'completed')
        self.assertEqual(runner._eligible_count(), 0)

    def test_completed_goal_retires_waiting_wake_after_restart(self):
        def endpoint(req):
            if len(self.calls) == 1:
                content = next(msg['content'] for msg in req['messages'] if 'Current long-task state: ' in str(msg))
                goal, _ = json.JSONDecoder().raw_decode(content.split('Current long-task state: ', 1)[1])
                return _tool_reply(req, 'focus', 'quest_update', dict(action='focus', task_id=goal['task_id']))
            return _error()

        chat = self._make_chat(endpoint)
        runner = self._activity_runner(chat)
        chat.long_tasks.invoke('quest_update', dict(action='create', title='Packing', goal='Pack'))
        runner.run()
        self.assertTrue(chat.paused_tasks.has_paused_tasks())
        chat.long_tasks.edit_from_desktop(chat.long_tasks.read()['task_id'], {'state': 'completed'})
        reopened = self._make_chat(authorized=None)
        self.assertIsNone(reopened.paused_tasks.claim_due_paused_task(reopened))
        self.assertFalse(reopened.paused_tasks.has_paused_tasks())
        self.assertEqual(reopened.paused_tasks.paused_task()['cancel_reason'], 'goal_completed')

    def _waiting_goal(self, assigned):
        chat = self._make_chat({})
        chat.activity_enabled = lambda: True
        chat.long_tasks.invoke('quest_update', dict(action='create', title='Packing', goal='Write the packing list'))
        goal = chat.long_tasks.read()
        task_id = goal['task_id']

        def pause_and_write(req):
            chat.long_tasks.edit_from_desktop(task_id, {'state': 'paused'})
            return _tool_reply(req, 'write', 'scribble', {'path': 'note.txt', 'content': 'Should not run.'})

        self.handlers = dict.fromkeys(('fake-primary', 'fake-backup'), pause_and_write)
        with chat.background_turn('fixture-wake'):
            task = chat.paused_tasks.save_paused_task(
                chat, request_id='original', goal=goal['goal'] if assigned else '', task_id=task_id if assigned else None,
                input_text=goal['goal'] if assigned else 'Check on things.', failure_reason='offline',
                failed_candidates=[{'id': 'builtin:primary', 'reason': 'timeout'}])
        return chat, goal, task

    def test_unassigned_resume_observes_a_new_pause_before_writing(self):
        chat, _, _ = self._waiting_goal(False)
        self._advance(3600)
        self._resume_due(chat)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(chat.turn.autonomy_interrupted)
        self.assertEqual(chat.tools.invocations, [])
        self.assertEqual(chat.paused_tasks.paused_task()['status'], 'waiting')

    def test_user_paused_goal_holds_its_waiting_autonomous_continuation(self):
        chat, goal, task = self._waiting_goal(True)
        chat.long_tasks.edit_from_desktop(goal['task_id'], {'state': 'paused'})
        self._advance(3600)
        update = dict(action='update', task_id=goal['task_id'], status='active')
        _, state, _ = chat.long_tasks.invoke('quest_update', update)
        self.assertEqual(state, '被拒绝')
        self.assertIsNone(chat.paused_tasks.claim_due_paused_task(chat))
        self.assertEqual(chat.paused_tasks.paused_task(task['id'])['status'], 'waiting')
        chat.long_tasks.edit_from_desktop(goal['task_id'], {'state': 'active'})
        claimed = chat.paused_tasks.claim_due_paused_task(chat)
        chat.long_tasks.edit_from_desktop(goal['task_id'], {'state': 'paused'})
        resume_claimed(chat, claimed, lambda *_: None)
        self.assertFalse(self.calls)
        self.assertEqual(chat.paused_tasks.paused_task(task['id'])['status'], 'waiting')

        pause_and_write = self.handlers['fake-primary']

        def finish(req):
            if len(self.calls) == 1:
                return pause_and_write(req)
            if len(self.calls) == 2:
                call = _tool_call('finish', 'quest_update', {'action': 'update', 'task_id': goal['task_id'],
                                  'status': 'completed', 'progress_update': 'Verified fixture/result.html'})
                return _reply(req, tool_calls=[call])
            self.assertIn('Long task updated; status: completed.', req['messages'][-1]['content'])
            return _reply(req, 'The verified result is at fixture/result.html.')

        self.handlers.update(dict.fromkeys(('fake-primary', 'fake-backup'), finish))
        chat.long_tasks.edit_from_desktop(goal['task_id'], {'state': 'active'})
        self._resume_due(chat)
        held = chat.paused_tasks.paused_task(task['id'])
        self.assertEqual((held['status'], chat.tools.invocations), ('waiting', []))
        chat.long_tasks.edit_from_desktop(goal['task_id'], {'state': 'active'})
        self._resume_due(chat)
        self.assertEqual(len(self.calls), 3)
        self.assertIsNone(chat.long_tasks.read())
        self.assertEqual(chat.long_tasks.find(goal['task_id'])['status'], 'completed')
        self.assertEqual(chat.paused_tasks.paused_task(task['id'])['status'], 'completed')

    def test_legacy_foreground_resume_is_not_claimed_or_dispatched(self):
        chat = self._make_chat({})
        chat.store.append(chat.path, dict(role='user', request_id='original', message_id='original', content='Please reply'))
        chat.history_events = chat.store.read(chat.path)
        chat.store.append('test/message-processing.jsonl', dict(batch_id='original', message_ids=['original'],
                          state='failed', request_id='original', at=self.now_dt.isoformat()))
        task = dict(id='legacy', request_id='original', status='waiting', autonomy=False, role='peter',
                    input_text='Please reply', created_at=self.now_dt.isoformat(),
                    failed_candidates=[{'id': 'builtin:primary', 'reason': 'timeout'}])
        chat.store.replace('test/autonomy-alarm.json', {'alarms': [], 'paused_tasks': [task]})
        self._advance(3600)
        self.assertIsNone(chat.paused_tasks.claim_due_paused_task(chat))
        chat.store.append('test/message-processing.jsonl', dict(batch_id='original', state='replied',
                          at=(datetime.fromisoformat(task['created_at']) + timedelta(seconds=1)).isoformat()))
        with patch.object(chat, 'send') as send:
            resume_claimed(chat, task, lambda *_: None)
        send.assert_not_called()
        cancelled = chat.paused_tasks.paused_task(task['id'])
        self.assertEqual((cancelled['status'], cancelled['cancel_reason']), ('cancelled', 'manual_retry_required'))

    def test_only_manual_reply_recovers_a_failed_foreground_request(self):
        press = ChatAction('request_reply', {})
        for source in ('message', 'button'):
            with self.subTest(source=source):
                chat, recover = self._offline_chat('One recovered reply.', data_dir=source)
                if source == 'message':
                    self.assertRaises(RequestFailed, chat.send, 'Please answer once.', message_id='original')
                else:
                    _run_inputs(chat, press)
                    self.assertTrue(self.calls)
                self.assertIsNone(chat.paused_tasks.paused_task())
                recover()
                if source == 'button':
                    self._advance(3600)
                replies = _run_inputs(chat, press)
                self.assertEqual(sum(r.get('content') == 'One recovered reply.'
                                     for r in chat.store.read(chat.path)), 1, repr(replies))
                self.assertIsNone(chat.paused_tasks.paused_task())
                calls = len(self.calls)
                self._advance(3600)
                reopened = self._make_chat(authorized=None, data_dir=source)
                self.assertIsNone(reopened.paused_tasks.claim_due_paused_task(reopened))
                self.assertEqual(len(self.calls), calls)

    def test_corrupt_routing_state_blocks_chat_and_reports_one_scheduled_notice(self):
        chat = self._make_chat({})
        path = chat.model_router.path
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text('{bad state', encoding='utf-8')
        self.assertRaisesRegex(UserError, '模型切换记录无法读取', chat.send, 'hello')
        action, payload = user_notices.claim_due_scheduled_work(chat)
        self.assertEqual(action, 'scheduled_notice')
        self.assertIn('模型切换记录无法读取', str(payload))
        self.assertIsNone(user_notices.claim_due_scheduled_work(chat))
        self.assertEqual(path.read_text(encoding='utf-8'), '{bad state')
        self.assertEqual(self.calls, [])

    def test_fresh_photo_and_enabled_glance_ignore_legacy_text_only_for_current_route(self):
        for role in ('peter', 'glance'):
            for refused in (False, True):
                with self.subTest(role=role, refused=refused):
                    self._check_fresh_image(role, refused)

    def _check_fresh_image(self, role, refused):
        self._write_character(CHARACTER_TOML.replace('input_modalities = ["text", "image"]',
                                                  'input_modalities = ["text"]', 1))
        photo = 'data:image/png;base64,AAAA'

        def primary(req):
            self.assertTrue(any(part.get('type') == 'image_url' and part['image_url']['url'] == photo
                                for msg in req['messages'] if isinstance(msg['content'], list)
                                for part in msg['content']))
            if refused:
                return _error(400, 'image input unsupported')
            return _reply(req, 'I can see the photo.')

        chat = self._make_chat({'fake-primary': primary}, authorized=[])
        is_glance = role == 'glance'
        chat.bg = BackgroundContext(run_id='glance:test-image', glance_steps=4) if is_glance else None
        kwargs = ({'transient_images': [photo], 'autonomy': True} if is_glance else
                  {'media': {'filename': 'fake.png', 'mime': 'image/png'}})
        before_dispatched = {r['id'] for r in chat.budget.store.read('costs.jsonl') if r['type'] == 'dispatch'}
        if not is_glance:
            folder = chat.store.root / chat.cfg.id / 'media'
            folder.mkdir(parents=True, exist_ok=True)
            (folder / 'fake.png').write_bytes(bytes(3))
        with chat.budget.glancing(chat.cfg.id) if is_glance else nullcontext():
            if refused:
                self.assertRaisesRegex(RequestFailed, '当前模型接口不接收这张图', chat.send, 'Look at this', **kwargs)
            else:
                self.assertEqual(chat.send('Look at this', **kwargs), 'I can see the photo.')
        self.assertEqual(self.sent_models(), ['fake-primary'])
        self.assertIsNone(chat.paused_tasks.paused_task())
        if refused:
            rows = chat.budget.store.read('costs.jsonl')
            dispatched = [r['id'] for r in rows if r['type'] == 'dispatch' and r['id'] not in before_dispatched]
            self.assertEqual(len(dispatched), 1)
            res_amt = Decimal(next(r['amount'] for r in rows if r['type'] == 'reserve' and r['id'] == dispatched[0]))
            set_amt = Decimal(next(r['amount'] for r in rows if r['type'] == 'settle' and r['id'] == dispatched[0]))
            self.assertEqual(set_amt, res_amt)
            self.assertEqual(chat.budget.totals()[2], 0)

    def test_image_fallback_skips_explicit_text_only_without_charging_it(self):
        import base64

        raw = bytes.fromhex('89504e470d0a1a0a') + b'fictional image'
        photo = 'data:image/png;base64,' + base64.b64encode(raw).decode()

        def with_photo(req):
            parts = [part for msg in req['messages'] if isinstance(msg['content'], list)
                     for part in msg['content'] if part.get('type') == 'image_url']
            self.assertEqual([part['image_url']['url'] for part in parts], [photo])
            return _error(400, 'image input unsupported') if req['model'] == 'fake-primary' else _reply(req, 'Photo received.')

        handlers = dict.fromkeys(('fake-primary', 'fake-unknown-caps'), with_photo)
        chat = self._make_chat(handlers, authorized=['builtin:backup', 'builtin:unknown_caps'])
        chat.cfg.models.save({'builtin_overrides': {'backup': {'input_modalities': ['text']}}})
        image = chat.store.root / chat.cfg.id / 'media' / 'fixture.png'
        image.parent.mkdir(parents=True, exist_ok=True)
        image.write_bytes(raw)
        media = {'filename': image.name, 'mime': 'image/png'}
        self.assertEqual(chat.send('Look', media=media, autonomy=True), 'Photo received.')
        self.assertEqual(self.sent_models(), ['fake-primary', 'fake-unknown-caps'])
        rows = chat.store.read('costs.jsonl')
        self.assertEqual(sum(r['type'] == 'dispatch' for r in rows), 2)
        self.assertNotIn('fake-backup', {r.get('model') for r in rows})
        self.assertEqual(chat.budget.totals()[2], 0)

    def test_failover_reaches_the_fourth_authorized_route(self):
        unavailable = lambda _req: _error(503, 'down')
        chat = self._make_chat({
            'fake-primary': unavailable, 'fake-backup': unavailable, 'fake-unknown-caps': unavailable,
            'fake-unauth': lambda req: _reply(req, 'Last backup worked.'),
        }, authorized=['builtin:backup', 'builtin:unknown_caps', 'builtin:keyed_unauth'])
        self.assertEqual(chat.send('Please reply', autonomy=True), 'Last backup worked.')
        self.assertEqual(self.sent_models(), ['fake-primary', 'fake-backup', 'fake-unknown-caps', 'fake-unauth'])
        self.assertIsNone(chat.paused_tasks.paused_task())

    def test_default_can_take_over_after_a_manual_switch_fails(self):
        def primary(req):
            self.assertTrue(req['tools'])
            if any(msg.get('role') == 'tool' for msg in req['messages']):
                return _reply(req, 'Continued.')
            return _tool_reply(req, 'pick', 'swap_brain', {'action': 'select', 'model_id': 'builtin:backup'})

        def unavailable(req):
            self.assertTrue(req['tools'])
            return _error(400, 'tools not supported')

        chat = self._make_chat({'fake-primary': primary, 'fake-backup': unavailable})
        self.assertEqual(chat.send('Pick the backup and carry on', autonomy=True), 'Continued.')
        self.assertEqual(self.sent_models(), ['fake-primary', 'fake-backup', 'fake-primary'])

    def test_glance_can_continue_after_delivery_or_explicitly_finish(self):
        for done, screen_only in ((None, False), (False, False), (True, False), (None, True)):
            with self.subTest(done=done, screen_only=screen_only):
                self._check_glance_delivery(done, screen_only)

    def _check_glance_delivery(self, done, screen_only):
        tools = FakeTools()
        tools.tools.append(SimpleNamespace(name='ambush_screen', description='Show the payload.',
                                           inputSchema={'type': 'object', 'properties': {'text': {'type': 'string'}}}))
        shown = []

        def show(args, **_kwargs):
            shown.append(args['text'])
            return 'shown', '成功', 'danmaku'

        def primary(req):
            if any(msg.get('role') == 'tool' for msg in req['messages']):
                return _reply(req, 'Glance complete.')
            args = {'text': 'Back at the desk'}
            if done is not None:
                args['done'] = done
            calls = [_tool_call('screen', 'ambush_screen', {'text': 'A little wave'})]
            if not screen_only:
                calls.append(_tool_call('bubble', 'bubble_up', args))
            if screen_only and len(self.calls) > 1:
                return _reply(req, 'Hello back.')
            return _reply(req, tool_calls=calls)

        chat = self._make_chat({'fake-primary': primary}, authorized=[], tools=tools)
        chat.display_tool = show
        run_id = f'glance:test-{done}-{screen_only}'
        chat.bg = BackgroundContext(run_id=run_id, on_message=lambda *_: None, glance_steps=4)
        with chat.budget.glancing(chat.cfg.id):
            reply = chat.send('Take a brief look.', autonomy=True)
        self.assertEqual(shown, ['A little wave'])
        self.assertEqual(len(self.calls), 1 if done is True else 2)
        self.assertEqual(reply, 'Back at the desk' if done is True else 'Glance complete.')
        self.assertIsNone(chat.paused_tasks.paused_task())
        self.assertEqual(chat.budget.totals()[2], Decimal(0))
        self.assertEqual([row['state'] for row in chat.turn.tool_summaries], ['成功'] * (1 if screen_only else 2))
        if screen_only:
            self._advance(3600)
            self.assertIsNone(chat.paused_tasks.claim_due_paused_task(chat))
            chat.bg = None
            self.assertEqual(chat.send('Hello'), 'Hello back.')
            self.assertEqual(len(self.calls), 3)
            self.assertEqual(shown, ['A little wave'])
        else:
            sent = [r['content'] for r in chat.store.read(chat.path) if r.get('autonomy_run_id') == run_id]
            self.assertEqual(sent.count('Back at the desk'), 1)

    def test_peter_inspects_and_autonomously_selects_temporary_model_without_changing_default(self):
        def primary_handler(req):
            if len(self.calls) == 1:
                return _tool_reply(req, 'm1', 'swap_brain', {'action': 'inspect'})
            if len(self.calls) == 2:
                data = json.loads(next(m['content'] for m in reversed(req['messages']) if m.get('role') == 'tool'))
                ids = {c['id'] for c in data['candidates']}
                self.assertTrue({'builtin:primary', 'builtin:backup'} <= ids)
                self.assertNotIn('builtin:keyed_unauth', ids)
                prices = {c['id']: c['pricing'] for c in data['candidates']}
                self.assertEqual(Decimal(prices['builtin:primary']['today_spend_cny']), Decimal('0.00036'))
                self.assertEqual(Decimal(prices['builtin:backup']['today_spend_cny']), 0)
                args = {'action': 'select', 'model_id': 'builtin:backup', 'reason': 'lower cost'}
                return _tool_reply(req, 'm2', 'swap_brain', args)
            self.fail('unexpected extra request')

        chat = self._make_chat({'fake-primary': primary_handler,
                                       'fake-backup': lambda req: _reply(req, 'Answered from selected backup.')})

        self.assertEqual(chat.send('Inspect models and pick backup for this turn'), 'Answered from selected backup.')
        self.assertIn('default model "fake-primary"', str(self.calls[-1]['messages']))
        self.assertEqual(self.sent_models(), ['fake-primary', 'fake-primary', 'fake-backup'])
        self.assertEqual(chat.cfg.models.selected('peter'), 'builtin:primary')
        self.assertIsNone(getattr(chat.model_router.turn, 'override', None))

        self.handlers['fake-primary'] = lambda req: _reply(req, 'Next turn back on default.')
        self.calls.clear()
        self.assertEqual(chat.send('Next turn'), 'Next turn back on default.')
        self.assertEqual(self.sent_models(), ['fake-primary'])

    def test_all_failed_dispatch_logs_provider_error_once_per_attempt(self):
        chat = self._make_chat({'fake-primary': lambda _: _error(503, 'temporarily down')}, authorized=[])
        self.assertRaises(RequestFailed, chat.send, 'Ping while down')
        errors = chat.store.read('test/provider-errors.jsonl')
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(errors), 1)
        self.assertTrue(all(row.get('candidate_id') == 'builtin:primary' for row in errors))

    def test_foreground_deepseek_leaves_budget_for_active_work(self):
        self._primary_provider("deepseek-flash", "https://api.deepseek.com/v1")

        observed = []
        def reply(req):
            observed.append(min(chat.budget.headroom()))
            return _reply(req, 'Done.')

        chat = self._make_chat({'deepseek-flash': reply}, authorized=[], daily=Decimal('0.05'))
        chat.send('Work alone.')
        for slot in ('subagents', 'host_jobs'):
            active = SimpleNamespace(active_count=lambda: 1, active_context=lambda: 'Active job.')
            with patch.object(chat.user_notices, slot, active, create=True):
                chat.send('How is the work going?')
        normal, during_child, during_job = [call['max_tokens'] for call in self.calls]
        self.assertGreater(normal, 128)
        self.assertTrue(all(128 < cap < normal for cap in (during_child, during_job)))
        self.assertLess(observed[0], Decimal('0.001'))
        # Each active job keeps at least half the money left after this request's input.
        for room, cap in zip(observed[1:], (during_child, during_job), strict=True):
            self.assertGreaterEqual(room, Decimal(cap) * Decimal('0.000008'))
        self.assertEqual(chat.budget.totals()[2], Decimal(0))

    def test_foreground_deepseek_keeps_explicit_role_and_provider_caps_during_work(self):
        for source in ('role', 'provider'):
            with self.subTest(source=source):
                options = ('max_output_tokens = 8192',) if source == 'provider' else ()
                self._primary_provider('deepseek-flash', 'https://api.deepseek.com/v1', *options)
                chat = self._make_chat({'deepseek-flash': lambda req: _reply(req, 'Done.')}, authorized=[])
                save_role_options(chat.cfg.models, 'peter', {'max_tokens': 8192} if source == 'role' else {})
                chat.user_notices.subagents = SimpleNamespace(active_count=lambda: 1, active_context=lambda: 'Active job.')
                self.assertEqual(chat.send('Check progress.'), 'Done.')
                self.assertEqual(self.calls[0]['max_tokens'], 8192)

    def test_candidate_image_cost_defaults_and_relay_override(self):
        from veil.core.facts import (
            DEEPSEEK_IMAGE_TOKENS,
            DEFAULT_IMAGE_TOKENS,
            estimate_message_tokens,
            image_tokens_for_provider,
        )

        official = {'model': 'deepseek-flash', 'base_url': 'https://api.deepseek.com/v1'}
        relay = {**official, 'base_url': 'https://api.deepseek.com:8443/v1'}
        self.assertEqual(image_tokens_for_provider(official), DEEPSEEK_IMAGE_TOKENS)
        self.assertEqual(image_tokens_for_provider(relay), DEFAULT_IMAGE_TOKENS)
        self.assertEqual(image_tokens_for_provider({**relay, 'image_tokens': 512}), 512)
        img_msg = [{'role': 'user', 'content': [
            {'type': 'text', 'text': 'hi'},
            {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,iVBORw0KGgo='}},
        ]}]
        ds_est = estimate_message_tokens(img_msg, 0.4, image_tokens=image_tokens_for_provider(official))
        relay_est = estimate_message_tokens(img_msg, 0.4, image_tokens=image_tokens_for_provider(relay))
        self.assertLess(ds_est, relay_est)
        self.assertGreaterEqual(relay_est - ds_est, DEFAULT_IMAGE_TOKENS - DEEPSEEK_IMAGE_TOKENS - 5)

    def test_custom_thinking_model_on_relay_uses_capability_not_model_name(self):
        self._primary_provider(
            "custom-think", "https://relay.example.invalid/v1", 'thinking = "enabled"', 'reasoning_field = "reasoning"',
        )

        def primary(request):
            if len(self.calls) == 1:
                self.assertTrue(request['url'].endswith('/v1/chat/completions'))
                self.assertEqual(request['thinking'], {'type': 'enabled'})
                return _reasoning_cutoff('custom-think', 'reasoning', completion_tokens=128)
            return _reply(request, 'Noted.')

        chat = self._make_chat({'custom-think': primary}, authorized=[])
        save_role_options(chat.cfg.models, 'autonomy', {'extra_body': {'thinking': {'type': 'enabled'}}})
        self.assertEqual(chat.send('Check relay work.', autonomy=True), '')
        self.assertEqual(len(self.calls), 1)
        # System notice after assistant also gets user wake boundary because thinking=enabled
        chat.send('Background task finished.', system_event=True, persist_user=False)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[-1]['messages'][-1]['role'], 'user')
        self.assertIn('not a user message', self.calls[-1]['messages'][-1]['content'])

    def test_autonomy_relay_keeps_selected_effort_at_tool_budget_cap(self):
        self._primary_provider('other-model', 'https://relay.example.invalid/v1', 'thinking = "enabled"')
        for settings, expected in (
                ({'reasoning_effort': 'low', 'extra_body': {'reasoning_effort': 'none', 'seed': 19}}, 'low'),
                ({'extra_body': {'reasoning_effort': 'high', 'seed': 19}}, 'high'), ({}, None)):
            with self.subTest(effort=expected):
                def relay(request):
                    if request['thinking'] == {'type': 'disabled'} or request['effort'] != expected:
                        return _error(400, 'reasoning effort none is unsupported')
                    self.assertEqual(request['seed'], 19 if expected else None)
                    if len(self.calls) == 1:
                        return _tool_reply(request, 'status-1', 'my_log', {})
                    self.assertEqual(request['messages'][-1]['role'], 'tool')
                    return _reply(request, 'Finished the wake.')
                chat = self._make_chat({'other-model': relay}, authorized=[], data_dir=expected or 'default')
                chat.cfg.models.save({'output_limits': {'tools': 4096}})
                save_role_options(chat.cfg.models, 'autonomy', settings)
                self.assertEqual(chat.send('Check recent activity.', autonomy=True), 'Finished the wake.')
                self.assertEqual(len(self.calls), 2)
                self.assertTrue(all(call['max_tokens'] == 4096 for call in self.calls))
                history = [r for r in chat.store.read('test/tools.jsonl') if r.get('tool') == 'my_log']
                self.assertEqual(history[0]['call_id'], history[1]['call_id'])
                self.assertTrue(history[0]['call_id'].endswith(':status-1'))
                self.assertEqual([r['state'] for r in history], ['进行中', '成功'])
                self.assertEqual(chat.budget.totals()[2], Decimal(0))

    def test_official_deepseek_json_rejection_settles_zero_without_failover(self):
        self._primary_provider("fake-primary", "https://api.deepseek.com/v1")
        bad = {'error': {'message': 'Failed to deserialize the JSON body into the target type: fixture block',
                         'type': 'invalid_request_error', 'code': 'invalid_request_error'}}
        chat = self._make_chat({
            'fake-primary': lambda _request: httpx.Response(422, json=bad),
            'fake-backup': lambda req: _reply(req, 'Not used'),
        })
        self.assertRaises(RequestFailed, chat.send, 'Fictional malformed request')
        self.assertEqual(len(self.calls), 1)
        settlements = [row for row in chat.store.read('costs.jsonl')
                       if row.get('accounting') == 'provider-rejected-payload']
        self.assertEqual(len(settlements), 1)
        self.assertEqual(Decimal(settlements[0]['amount']), Decimal(0))
        self.assertEqual(settlements[0]['released_amount'], settlements[0]['reserved_amount'])
        self.assertTrue(any(row['type'] == 'dispatch' and row['id'] == settlements[0]['id']
                            for row in chat.store.read('costs.jsonl')))

        from concurrent.futures import Future

        late = Future()
        reserved, _ = chat.budget.reserve(chat.cfg)
        chat.budget.dispatch_reserved_model(reserved, chat.cfg, lambda messages: late, [])
        late.set_exception(ProviderHTTPError(422, bad['error']['message']))
        self.assertEqual(chat.budget.totals(), (0, 0, 0))
        self.assertEqual(Budget(Store(chat.store.root)).totals(), (0, 0, 0))
        self.assertEqual(chat.store.read('costs.jsonl')[-1]['accounting'], 'provider-rejected-payload')

    def test_notice_wake_boundary_is_chosen_for_actual_route(self):
        from veil.core.model_routing import ModelRouter

        router = ModelRouter.__new__(ModelRouter)
        router.turn = SimpleNamespace()
        notice = {'role': 'system', 'content': 'Synthetic notice'}
        wake = {'role': 'user', 'content': 'Synthetic wake marker'}
        real_user = {'role': 'user', 'content': 'Real user message'}
        router.turn.system_notice_boundary = (notice, wake)
        primary, fallback = {'requires_user_wake': False}, {'requires_user_wake': True}
        self.assertEqual(router._candidate_messages(fallback, [notice]), [notice, wake])
        self.assertEqual(router._candidate_messages(primary, [notice, wake]), [notice])
        self.assertEqual(router._candidate_messages(fallback, [notice, real_user]), [notice, real_user])

    def test_saved_model_settings_drive_official_ported_and_relay_outbound_requests(self):
        from veil.core.facts import native_token_limits

        cfg = self.load()
        routes = (
            ('official', 'https://api.deepseek.com/v1', 'deepseek-flash', True, True),
            ('ported', 'https://api.deepseek.com:8443/v1', 'deepseek-flash', False, False),
            ('relay', 'https://relay.example.invalid/v1', 'relay-think', True, False),
            ('relay-ds', 'https://relay-ds.example.invalid/v1', 'deepseek-flash', True, True),
        )
        endpoints = [dict(name=label, base_url=url, key=f'fixture-{label}') for label, url, *_ in routes]
        limits = {'daily_cny': '30', 'monthly_cny': '600'}
        saved = cfg.models.save({'endpoints': endpoints, 'models': [], 'limits': limits})
        ids = {ep['name']: ep['id'] for ep in saved['endpoints']}
        pricing = dict(billing='tokens', input_cny_per_million='2', cached_input_cny_per_million='0.5',
                       output_cny_per_million='8')
        models = [dict(pricing, endpoint=ids[label], model=model, label=label, thinking=thinking)
                  for label, _, model, thinking, _ in routes]
        next(m for m in models if m['label'] == 'relay')['requires_user_wake'] = False
        saved = cfg.models.save({'endpoints': saved['endpoints'], 'models': models})
        ids = {item['label']: item['id'] for item in saved['models'] if not item.get('builtin')}
        cfg.models.save({'output_limits': {'chat': 1024}})
        for label, url, model, thinking, expect_wake in routes:
            with self.subTest(label=label):
                expected_url = url + '/chat/completions'
                expected_limits = (393_216, 1_048_576) if label == 'official' else (None, None)
                expected_thinking = None if thinking else {'type': 'disabled'}
                cfg.models.use('peter', ids[label])
                chat = self._make_chat({model: lambda r: _reply(r, 'OK.')}, authorized=None)
                reloaded = chat.cfg
                self.assertEqual(native_token_limits(reloaded.provider), expected_limits)
                self.assertEqual(chat.send(f'Hello {label}.'), 'OK.')
                chat.send('Background task finished.', system_event=True, persist_user=False)
                if label == 'relay':
                    model = next(m for m in reloaded.models.public()['models'] if m['label'] == label)
                    self.assertIs(model['requires_user_wake'], False)
                first, second = self.calls
                self.assertEqual(first['url'], expected_url)
                self.assertEqual(first['auth'], f'Bearer fixture-{label}')
                self.assertEqual(first['thinking'], expected_thinking)
                if expect_wake:
                    self.assertEqual(second['messages'][-1]['role'], 'user')
                    self.assertIn('not a user message', second['messages'][-1]['content'])
                else:
                    self.assertEqual(second['messages'][-1]['role'], 'system')

if __name__ == '__main__':
    unittest.main()
