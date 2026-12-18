"""G2-02 end-to-end tests: real make_model + OpenAI SDK + isolated fake providers (zero network/paid API)."""
from veil.server.chat_timeline import message_action
from contextlib import nullcontext
from datetime import datetime, timedelta
from decimal import Decimal
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from openai import OpenAI

from veil.core.agent_types import BudgetExceeded, RequestFailed, RequestNotSent, TooLong, UserError
from veil.core.budget import Budget
from veil.core.character_config import load_character
from veil.core.veil_agent import ActivityState, Chat, make_model, run_chat
from veil.chat import delivery
from veil.tools import user_notices
from veil.server.web_agent import ChatAction, Hub
from veil.system import ledger_recovery
from veil.system.ledger_recovery import Store


CHARACTER_TOML = '''name = "Peter"
provider = "primary"
persona = "persona/test.md"
max_output_tokens = 128

[providers.primary]
label = "Primary Model"
model = "fake-primary"
base_url = "https://primary.example.invalid/v1"
api_key_env = "PRIMARY_KEY"
max_input_tokens = 16000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
supports_tools = true
input_modalities = ["text", "image"]

[providers.backup]
label = "Backup Model"
model = "fake-backup"
base_url = "https://backup.example.invalid/v1"
api_key_env = "BACKUP_KEY"
max_input_tokens = 16000
input_cny_per_million = "1"
cached_input_cny_per_million = "0.5"
output_cny_per_million = "4"
supports_tools = true
input_modalities = ["text", "image"]

[providers.keyed_unauth]
label = "Keyed Unauthorized"
model = "fake-unauth"
base_url = "https://unauth.example.invalid/v1"
api_key_env = "UNAUTH_KEY"
max_input_tokens = 16000
input_cny_per_million = "1"
cached_input_cny_per_million = "0.5"
output_cny_per_million = "4"
supports_tools = true
input_modalities = ["text", "image"]

[providers.unknown_caps]
label = "Unknown Caps"
model = "fake-unknown-caps"
base_url = "https://unknown.example.invalid/v1"
api_key_env = "UNKNOWN_KEY"
max_input_tokens = 16000
input_cny_per_million = "1"
cached_input_cny_per_million = "0.5"
output_cny_per_million = "4"

[providers.expensive]
label = "Expensive Model"
model = "fake-expensive"
base_url = "https://expensive.example.invalid/v1"
api_key_env = "EXPENSIVE_KEY"
max_input_tokens = 16000
input_cny_per_million = "9000"
cached_input_cny_per_million = "4500"
output_cny_per_million = "9000"
supports_tools = true
input_modalities = ["text", "image"]

[tools]
enabled = true
max_steps = 6
max_output_tokens = 128
'''


def _completion_json(model, content='', tool_calls=None, prompt_tokens=100, completion_tokens=20):
    msg = {'role': 'assistant', 'content': content}
    if tool_calls:
        msg['tool_calls'] = tool_calls
    return {
        'id': 'cmpl-fake',
        'object': 'chat.completion',
        'created': 0,
        'model': model,
        'choices': [{'index': 0, 'finish_reason': 'tool_calls' if tool_calls else 'stop', 'message': msg}],
        'usage': {'prompt_tokens': prompt_tokens, 'completion_tokens': completion_tokens,
                  'total_tokens': prompt_tokens + completion_tokens},
    }


def _tool_call(call_id, name, arguments):
    return {
        'id': call_id,
        'type': 'function',
        'function': {'name': name, 'arguments': json.dumps(arguments, ensure_ascii=False)},
    }


def resume_claimed(chat, task, output, *, runner=None):
    chat.paused_tasks.resume(chat, task, output, runner, delivery.resume_problem, delivery.resume_receipt)


class FakeProviderHarness:
    """Isolated per-model OpenAI HTTP transport; zero network calls."""

    def __init__(self, handlers):
        self.handlers = handlers
        self.calls = []

    def transport(self, request):
        body = json.loads(request.content.decode('utf-8'))
        model = body['model']
        entry = {'url': str(request.url), 'model': model, 'messages': body['messages'],
                 'tools': body.get('tools'), 'max_tokens': body['max_tokens'], 'thinking': body.get('thinking'),
                 'auth': request.headers.get('authorization', '')}
        self.calls.append(entry)
        handler = self.handlers[model]
        return handler(entry)

    def openai_factory(self, **kwargs):
        kwargs.pop('http_client', None)
        return OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(self.transport)))


class FakeTools:
    """Minimal workspace tool stub recording side-effect invocations."""

    def __init__(self):
        self.tools = [
            SimpleNamespace(name='write_file', description='Write a workspace file.',
                            inputSchema={'type': 'object', 'properties': {
                                'path': {'type': 'string'}, 'content': {'type': 'string'}},
                                'required': ['path', 'content']}),
        ]
        self.capability_event = None
        self.capability_event_model = None
        self.description = 'Tools available.'
        self.invocations = []
        self.next_state = '成功'

    def preview_summary(self, name, args):
        return str(args.get('path') or name)

    def invoke(self, name, args, approval=None, **_kwargs):
        self.invocations.append((name, dict(args)))
        if self.next_state == '结果未知':
            return 'Write timed out after dispatch; outcome unknown.', '结果未知', str(args.get('path') or name)
        return f"Wrote {args.get('path')}", '成功', str(args.get('path') or name)


class G202ModelRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('Test persona: concise companion.', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text(CHARACTER_TOML, encoding='utf-8')
        (self.root / '.env').write_text(
            'PRIMARY_KEY=sk-primary-test\n'
            'BACKUP_KEY=sk-backup-test\n'
            'UNAUTH_KEY=sk-unauth-test\n'
            'UNKNOWN_KEY=sk-unknown-test\n'
            'EXPENSIVE_KEY=sk-expensive-test\n',
            encoding='utf-8',
        )
        self.now_dt = datetime.fromisoformat('2026-12-07T15:00:00+08:00')

    def _clock(self):
        return self.now_dt

    def _advance(self, seconds):
        self.now_dt += timedelta(seconds=seconds)

    def _make_chat(self, harness, *, authorized=('builtin:backup',), daily=Decimal('10'), tools=None, plain=False):
        cfg = load_character(self.root, 'test')
        if authorized is not None:
            cfg.models.save({'authorized_models': list(authorized)})
        store = Store(self.root / 'data')
        budget = Budget(store, daily=daily, monthly=Decimal('300'), clock=lambda: self.now_dt.isoformat())
        budget.bind_model_settings(cfg.models)
        if daily != Decimal('10'):
            cfg.models.save({'limits': {'daily_cny': str(daily), 'monthly_cny': '300'}})
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            clients, model = make_model(self.root, cfg)
            self.addCleanup(clients.close)
            chat = Chat(cfg, store, budget, model, tools=None if plain else tools or FakeTools(), output=lambda *_: None)
            chat.model_router.clock = self._clock
        return cfg, store, budget, chat, clients

    def test_automatic_steps_deliver_after_forty_real_tool_calls(self):
        import tomllib
        from veil.tools.tools_agent import FilesystemTools

        role_path = Path(__file__).resolve().parents[1] / 'characters' / 'peter' / 'character.toml'
        with role_path.open('rb') as f:
            defaults = tomllib.load(f)['tools']
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.replace('max_steps = 6', f"max_steps = {defaults['max_steps']}"),
                          encoding='utf-8')

        def reply(request):
            current = len(harness.calls)
            if current <= 42 and any(t['function']['name'] == 'write_file' for t in request['tools'] or []):
                return httpx.Response(200, json=_completion_json('fake-primary', tool_calls=[
                    _tool_call(f'write-{current}', 'write_file', {'path': f'part-{current}.txt', 'content': 'done'}),
                ]))
            return httpx.Response(200, json=_completion_json('fake-primary', 'Finished.'))

        harness = FakeProviderHarness({'fake-primary': reply})
        cfg, store, _, chat, _ = self._make_chat(harness, authorized=[])
        files = FilesystemTools(self.root, cfg, store)
        chat.tools = files
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Prepare all 42 parts.'), 'Finished.')
        self.assertEqual(len(harness.calls), 43)
        self.assertEqual((files.workspace / 'part-42.txt').read_text(encoding='utf-8'), 'done')

    def test_automatic_steps_pause_a_repeated_read_without_another_request(self):
        from veil.tools.tools_agent import FilesystemTools

        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.replace('max_steps = 6', 'max_steps = 0'), encoding='utf-8')

        def reply(_request):
            current = len(harness.calls)
            if current == 10:
                return httpx.Response(200, json=_completion_json('fake-primary', 'Gave up.'))
            return httpx.Response(200, json=_completion_json('fake-primary', tool_calls=[
                _tool_call(f'read-{current}', 'read_text_file', {'path': 'unchanged.txt'}),
            ]))

        harness = FakeProviderHarness({'fake-primary': reply})
        cfg, store, budget, chat, _ = self._make_chat(harness, authorized=[])
        files = FilesystemTools(self.root, cfg, store)
        chat.tools = files
        files.workspace.mkdir(parents=True, exist_ok=True)
        (files.workspace / 'unchanged.txt').write_text('No changes.', encoding='utf-8')
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertIn('已暂停', chat.send('Find out what changed.'))
        self.assertEqual(len(harness.calls), 7)
        self.assertEqual(budget.totals()[2], Decimal(0))

    def test_failed_command_loop_pauses_without_publishing_the_existing_bubble_twice(self):
        from veil.tools.tools_agent import FilesystemTools

        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.replace('max_steps = 6', 'max_steps = 0\nhost_execution = true'),
                          encoding='utf-8')
        bubble = 'I started checking the files.'

        def reply(request):
            current = len(harness.calls)
            if current == 1:
                calls = [_tool_call('bubble', 'send_message', {'text': bubble, 'done': False})]
            else:
                self.assertTrue(any(t['function']['name'] == 'run_command' for t in request['tools']))
                if current >= 3:
                    self.assertTrue(any('positive seconds' in str(m.get('content')) for m in request['messages']))
                if current >= 10:
                    return httpx.Response(200, json=_completion_json('fake-primary', 'Gave up.'))
                calls = [_tool_call(f'command-{current}', 'run_command', {'command': 'unused', 'timeout': 0})]
            return httpx.Response(200, json=_completion_json('fake-primary', tool_calls=calls))

        harness = FakeProviderHarness({'fake-primary': reply})
        cfg, store, budget, chat, _ = self._make_chat(harness, authorized=[])
        chat.tools = FilesystemTools(self.root, cfg, store)
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Check my files.'), bubble)
        self.assertTrue(chat.tool_stop_reason)
        self.assertEqual(len(harness.calls), 8)
        self.assertEqual(sum(row.get('role') == 'assistant' and row.get('content') == bubble
                             for row in store.read('test/chat.jsonl')), 1)
        self.assertEqual(budget.totals()[2], Decimal(0))

    def test_reasoning_only_autonomy_cutoff_recovers_with_one_tool_free_receipt(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.replace('fake-primary', 'deepseek-flash')
                          .replace('https://primary.example.invalid/v1', 'https://api.deepseek.com'),
                          encoding='utf-8')

        def primary(request):
            if len(harness.calls) == 1:
                cut = _completion_json('deepseek-flash', completion_tokens=128)
                cut['choices'][0]['finish_reason'] = 'length'
                cut['choices'][0]['message']['reasoning_content'] = 'fixture reasoning, no visible reply'
                return httpx.Response(200, json=cut)
            self.assertIsNone(request['tools'])
            self.assertEqual(request['thinking'], {'type': 'disabled'})
            self.assertLessEqual(request['max_tokens'], 512)
            return httpx.Response(200, json=_completion_json('deepseek-flash', 'No files changed.'))

        harness = FakeProviderHarness({'deepseek-flash': primary})
        _, _, budget, chat, _ = self._make_chat(harness, authorized=[])
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Check what can be done.', autonomy=True), 'No files changed.')
        self.assertEqual(len(harness.calls), 2)
        self.assertTrue(harness.calls[0]['tools'])
        self.assertFalse(chat.tool_stop_reason)
        self.assertEqual(budget.totals()[2], Decimal(0))

    def test_tight_deepseek_wake_can_run_a_tool_before_closing(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.replace('fake-primary', 'deepseek-flash')
                          .replace('https://primary.example.invalid/v1', 'https://api.deepseek.com'),
                          encoding='utf-8')
        tools = FakeTools()

        def primary(request):
            self.assertEqual(request['thinking'], {'type': 'disabled'})
            if request['tools']:
                step = len(harness.calls)
                self.assertEqual(request['max_tokens'], 4096 if step == 1 else 8192)
                cfg.models.data['output_limits']['tools'] = 8192
                return httpx.Response(200, json=_completion_json('deepseek-flash', tool_calls=[
                    _tool_call(f'save-{step}', 'write_file', {'path': f'note-{step}.txt', 'content': 'done'}),
                ]))
            self.assertLessEqual(request['max_tokens'], 512)
            return httpx.Response(200, json=_completion_json('deepseek-flash', 'Saved the notes.'))

        harness = FakeProviderHarness({'deepseek-flash': primary})
        cfg, _, _, chat, _ = self._make_chat(harness, authorized=[], tools=tools)
        cfg.models.data['output_limits']['tools'] = 4096
        cfg.autonomy['max_tool_steps'] = 2
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Write the note.', autonomy=True), 'Saved the notes.')
        self.assertEqual(tools.invocations, [
            ('write_file', {'path': f'note-{step}.txt', 'content': 'done'}) for step in (1, 2)])
        self.assertEqual(len(harness.calls), 3)

    def test_truncated_autonomy_receipt_does_not_pay_for_provider_failover(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.replace('fake-primary', 'deepseek-flash'), encoding='utf-8')

        def primary(request):
            if len(harness.calls) == 1:
                cut = _completion_json('deepseek-flash')
                cut['choices'][0]['message']['reasoning_content'] = 'Internal work cut off.'
                cut['choices'][0]['finish_reason'] = 'length'
                return httpx.Response(200, json=cut)
            self.assertIsNone(request['tools'])
            self.assertLessEqual(request['max_tokens'], 512)
            return httpx.Response(429, json={'error': {'message': 'rate limited'}})

        harness = FakeProviderHarness({
            'deepseek-flash': primary,
            'fake-backup': lambda _: self.fail('A short receipt must not try the backup provider.'),
        })
        _, store, _, chat, _ = self._make_chat(harness, authorized=['builtin:backup'])
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            with self.assertRaises(RequestFailed):
                chat.send('Check what can be done.', autonomy=True)
        self.assertEqual([call['model'] for call in harness.calls], ['deepseek-flash', 'deepseek-flash'])
        self.assertEqual(len([row for row in store.read('costs.jsonl') if row['type'] == 'dispatch']), 2)

    def test_glance_truncation_does_not_send_a_second_request(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.replace('fake-primary', 'deepseek-flash'), encoding='utf-8')

        def primary(_):
            if harness.calls and len(harness.calls) > 1:
                self.fail('A glance must not send an additional request to recover an empty reply.')
            cut = _completion_json('deepseek-flash')
            cut['choices'][0]['message']['reasoning_content'] = 'No visible reply.'
            cut['choices'][0]['finish_reason'] = 'length'
            return httpx.Response(200, json=cut)

        harness = FakeProviderHarness({'deepseek-flash': primary})
        _, _, _, chat, _ = self._make_chat(harness, authorized=[])
        chat.glance_mode = True
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            chat.send('Take a look.', autonomy=True)
        self.assertEqual(len(harness.calls), 1)

    def test_automatic_output_uses_selected_model_on_failover_and_tool_closing_step(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.replace('max_steps = 6', 'max_steps = 2')
                          .replace('[providers.primary]\n', '[providers.primary]\nmax_output_tokens = 9000\n')
                          .replace('[providers.backup]\n', '[providers.backup]\nmax_output_tokens = 120000\n'), encoding='utf-8')

        def backup(request):
            if request['tools']:
                return httpx.Response(200, json=_completion_json('fake-backup', tool_calls=[
                    _tool_call('write', 'write_file', {'path': 'note.txt', 'content': 'result'}),
                ]))
            self.assertTrue(any(row['role'] == 'system' and 'Tool steps are finished' in row['content']
                                for row in request['messages']))
            return httpx.Response(200, json=_completion_json('fake-backup', 'Saved after switching.'))

        harness = FakeProviderHarness({
            'fake-primary': lambda _: httpx.Response(429, json={'error': {'message': 'rate limited'}}),
            'fake-backup': backup,
        })
        tools = FakeTools()
        _, store, budget, chat, _ = self._make_chat(harness, tools=tools)
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Write the note.'), 'Saved after switching.')
        self.assertEqual([(c['model'], c['max_tokens'], bool(c['tools'])) for c in harness.calls], [
            ('fake-primary', 9000, True), ('fake-backup', 120000, True), ('fake-backup', 120000, False),
        ])
        self.assertEqual(len(tools.invocations), 1)
        costs = store.read('costs.jsonl')
        reserves = {r['id']: Decimal(r['amount']) for r in costs if r['type'] == 'reserve'}
        for request, dispatch in zip(harness.calls, (r for r in costs if r['type'] == 'dispatch'), strict=True):
            rate = Decimal(8 if request['model'] == 'fake-primary' else 4)
            self.assertGreater(reserves[dispatch['id']], rate * request['max_tokens'] / Decimal(1_000_000))
        self.assertEqual(budget.totals()[2], Decimal(0))

    def test_automatic_output_shrinks_to_amount_left_before_dispatch(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.replace('[providers.primary]\n',
                                                 '[providers.primary]\nmax_output_tokens = 9000\n'), encoding='utf-8')
        harness = FakeProviderHarness({
            'fake-primary': lambda _: httpx.Response(200, json=_completion_json('fake-primary', 'Done.')),
        })
        _, store, budget, chat, _ = self._make_chat(harness, daily=Decimal('0.03'), authorized=[])
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Hello.'), 'Done.')
        self.assertGreater(harness.calls[0]['max_tokens'], 128)
        self.assertLess(harness.calls[0]['max_tokens'], 9000)
        costs = store.read('costs.jsonl')
        request_id = next(r['id'] for r in costs if r['type'] == 'dispatch')
        reserve = next(Decimal(r['amount']) for r in costs if r['id'] == request_id and r['type'] == 'reserve')
        self.assertLessEqual(reserve, Decimal('0.03'))
        self.assertEqual(budget.totals()[2], Decimal(0))

    def test_plain_chat_supplement_refits_output_after_first_attempt_settles(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.replace('[providers.primary]\n',
                                                 '[providers.primary]\nmax_output_tokens = 9000\n').split('[tools]')[0],
                          encoding='utf-8')

        def primary(request):
            if len(harness.calls) == 1:
                hub.submit('One more detail.', 'supplement')
                return httpx.Response(200, json=_completion_json('fake-primary', 'Old draft.', completion_tokens=250))
            self.assertIn('One more detail.', str(request['messages'][-1]['content']))
            return httpx.Response(200, json=_completion_json('fake-primary', 'Updated reply.'))

        harness = FakeProviderHarness({'fake-primary': primary})
        _, store, budget, chat, _ = self._make_chat(harness, daily=Decimal('0.03'), authorized=[], plain=True)
        self.assertFalse(chat.tool_mode)
        hub = Hub('Test', ActivityState(store.root / 'test/state.json'), media_root=store.root / 'test/media')
        hub.chat = chat
        chat.claim_steer = hub.claim_steer
        with patch.object(hub, '_wait_for_complete_expression'), patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Hello.', message_id='first'), 'Updated reply.')
        first, second = harness.calls
        self.assertFalse(first['tools'] or second['tools'])
        self.assertGreater(first['max_tokens'], second['max_tokens'])
        self.assertGreater(second['max_tokens'], 128)
        self.assertEqual([row['content'] for row in store.read(chat.path) if row['role'] == 'assistant'],
                         ['Updated reply.'])
        self.assertLessEqual(budget.totals()[0], Decimal('0.03'))
        self.assertEqual(budget.totals()[2], Decimal(0))

    def test_autonomous_output_honors_wake_amount_without_using_the_old_tool_ceiling(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.replace('[providers.primary]\n',
                                                 '[providers.primary]\nmax_output_tokens = 16000\n'), encoding='utf-8')
        harness = FakeProviderHarness({
            'fake-primary': lambda _: httpx.Response(200, json=_completion_json('fake-primary', 'No new work.')),
        })
        cfg, store, budget, chat, _ = self._make_chat(harness, authorized=[])
        chat.autonomy_run_id = 'fixture-wake'
        chat.autonomy_run_budget = Decimal('0.04')
        with budget.autonomous(cfg.id, daily=Decimal('0.10')), patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Continue the wake.', autonomy=True), 'No new work.')
        self.assertGreater(harness.calls[0]['max_tokens'], 128)
        self.assertLess(harness.calls[0]['max_tokens'], 16000)
        costs = store.read('costs.jsonl')
        request_id = next(r['id'] for r in costs if r['type'] == 'dispatch')
        reserve = next(r for r in costs if r['id'] == request_id and r['type'] == 'reserve')
        self.assertEqual(reserve['category'], 'autonomy')
        self.assertLessEqual(Decimal(reserve['amount']), Decimal('0.04'))

    def test_schema_rejection_wrapped_as_429_does_not_retry_same_route(self):
        def rejected(_req):
            return httpx.Response(429, json={'error': {'message': (
                "functionDeclaration mcp__nowhere__open_door intent schema didn't specify the schema type field")}})
        harness = FakeProviderHarness({'fake-primary': rejected})
        _, store, _, chat, _ = self._make_chat(harness, authorized=[])
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            with self.assertRaisesRegex(RequestFailed, '工具的参数定义'):
                chat.send('Use a tool')
        self.assertEqual([c['model'] for c in harness.calls], ['fake-primary'])
        self.assertEqual(len(store.read('test/provider-errors.jsonl')), 1)

    def test_switched_route_keeps_tool_receipts_but_not_other_routes_reasoning(self):
        def tool_reply(model, call_id, field):
            result = _completion_json(model, tool_calls=[
                _tool_call(call_id, 'write_file', {'path': call_id + '.txt', 'content': 'ok'})])
            result['choices'][0]['message'][field] = call_id + '-fixture'
            return httpx.Response(200, json=result)

        replies = iter([
            tool_reply('fake-primary', 'first', 'reasoning_content'),
            httpx.Response(503, json={'error': {'message': 'offline'}}),
            tool_reply('fake-backup', 'second', 'reasoning'),
            httpx.Response(200, json=_completion_json('fake-backup', 'Done.')),
        ])
        harness = FakeProviderHarness({name: lambda _: next(replies) for name in ('fake-primary', 'fake-backup')})
        cfg, _, _, chat, _ = self._make_chat(harness)
        cfg.models.save({'builtin_overrides': {'backup': {'reasoning_field': 'reasoning'}}})
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Write both notes.'), 'Done.')
        self.assertEqual([m['model'] for m in harness.calls],
                         ['fake-primary', 'fake-primary', 'fake-backup', 'fake-backup'])
        self.assertIn('first-fixture', json.dumps(harness.calls[1]['messages']))
        for request in harness.calls[2:]:
            self.assertNotIn('first-fixture', json.dumps(request['messages']))
            self.assertTrue(any(m.get('tool_call_id') == 'first' for m in request['messages']))
        self.assertTrue(any(m.get('reasoning') == 'second-fixture' for m in harness.calls[3]['messages']))

    def test_plain_reply_settles_before_route_health_write(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.split('[tools]')[0], encoding='utf-8')
        harness = FakeProviderHarness({
            'fake-primary': lambda _: httpx.Response(200, json=_completion_json('fake-primary', 'Done.')),
        })
        _, store, budget, chat, _ = self._make_chat(harness, authorized=[], plain=True)
        self.assertFalse(chat.tool_mode)
        with (patch('openai.OpenAI', side_effect=harness.openai_factory),
              patch.object(chat.model_router, 'record_success', side_effect=OSError('route state unavailable')),
              self.assertRaisesRegex(OSError, 'route state unavailable')):
            chat.send('Plain reply')
        rows = store.read('costs.jsonl')
        request_id = next(row['id'] for row in rows if row['type'] == 'dispatch')
        settles = [row for row in rows if row['type'] == 'settle' and row['id'] == request_id]
        self.assertEqual(len(settles), 1)
        self.assertEqual(settles[0]['prompt_tokens'], 100)
        self.assertGreater(Decimal(settles[0]['amount']), 0)
        self.assertEqual(budget.totals()[2], 0)

    def test_plain_reply_with_unknown_usage_is_delivered_after_estimated_settlement(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.split('[tools]')[0], encoding='utf-8')
        response = _completion_json('fake-primary', 'Done.')
        response.pop('usage')
        harness = FakeProviderHarness({'fake-primary': lambda _: httpx.Response(200, json=response)})
        _, store, budget, chat, _ = self._make_chat(harness, authorized=[], plain=True)
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Plain reply'), 'Done.')
        self.assertEqual([row['content'] for row in store.read(chat.path) if row['role'] == 'assistant'],
                         ['Done.'])
        settles = [row for row in store.read('costs.jsonl') if row['type'] == 'settle']
        self.assertEqual([row['accounting'] for row in settles], ['request-usage-unknown'])
        self.assertGreater(budget.totals()[0], 0)
        self.assertEqual(budget.totals()[2], 0)

    def test_cancel_between_response_and_settlement_is_not_released_at_zero(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.split('[tools]')[0], encoding='utf-8')
        harness = FakeProviderHarness({'fake-primary': lambda _: httpx.Response(
            200, json=_completion_json('fake-primary', 'Done.'))})
        _, store, budget, chat, _ = self._make_chat(harness, authorized=[], plain=True)
        with (patch('openai.OpenAI', side_effect=harness.openai_factory),
              patch.object(budget, 'settle_response', side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            chat.send('Interrupt me.')
        rows = store.read('costs.jsonl')
        dispatched, = [row['id'] for row in rows if row['type'] == 'dispatch']
        settled, = [row for row in rows if row['type'] == 'settle' and row['id'] == dispatched]
        self.assertEqual(settled['accounting'], 'request-usage-unknown')
        self.assertGreater(budget.totals()[0], 0)
        self.assertEqual(budget.totals()[2], 0)

    def test_connection_refusal_releases_reserve_before_failover(self):
        def refuse(_):
            raise httpx.ConnectError('fixture refused before connection')
        harness = FakeProviderHarness({
            'fake-primary': refuse,
            'fake-backup': lambda _: httpx.Response(200, json=_completion_json('fake-backup', 'Done.')),
        })
        _, store, budget, chat, _ = self._make_chat(harness)
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Use an available route.'), 'Done.')
        settles = [row for row in store.read('costs.jsonl') if row['type'] == 'settle']
        self.assertEqual(len(settles), 2)
        self.assertEqual(Decimal(settles[0]['amount']), 0)
        self.assertEqual(settles[1]['prompt_tokens'], 100)
        self.assertEqual(budget.totals()[2], 0)

    def test_resetting_to_current_route_preserves_its_continuation_field(self):
        def first(_):
            response = _completion_json('fake-primary', tool_calls=[
                _tool_call('reset', 'model_routing', {'action': 'reset'}),
            ])
            response['choices'][0]['message']['reasoning_content'] = 'continuation-fixture'
            return httpx.Response(200, json=response)

        def next_reply(req):
            self.assertTrue(any(m.get('reasoning_content') == 'continuation-fixture'
                                for m in req['messages']))
            return httpx.Response(200, json=_completion_json('fake-primary', 'Done.'))

        replies = iter([first, next_reply])
        harness = FakeProviderHarness({'fake-primary': lambda req: next(replies)(req)})
        _, _, _, chat, _ = self._make_chat(harness)
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Reset to your current route.'), 'Done.')
        self.assertEqual([req['model'] for req in harness.calls], ['fake-primary', 'fake-primary'])

    def test_background_dispatch_rejects_a_stale_settings_snapshot(self):
        from veil.core.model_settings import request_config
        harness = FakeProviderHarness({})
        cfg, store, budget, chat, _ = self._make_chat(harness)
        snapshot = request_config(cfg, 'background', 512)
        cfg.models.save({'limits': {'daily_cny': '9', 'monthly_cny': '300'}})
        with (patch('openai.OpenAI', side_effect=harness.openai_factory),
              self.assertRaises(RequestNotSent)):
            budget.request_model(snapshot, chat.model, [{'role': 'user', 'content': 'Synthetic background task'}],
                                 category='fixture', accounting='fixture', role='background')
        self.assertEqual(harness.calls, [])
        self.assertEqual(budget.totals(), (Decimal(0), Decimal(0), Decimal(0)))
        self.assertEqual(store.read('costs.jsonl')[-1]['accounting'], 'request-not-sent')

    def test_same_route_underreported_input_is_not_calibration_evidence(self):
        replies = iter([
            _completion_json('fake-primary', tool_calls=[
                _tool_call('write', 'write_file', {'path': 'order.txt', 'content': 'done'}),
            ], prompt_tokens=7500),
            _completion_json('fake-primary', 'Done.', prompt_tokens=3000),
        ])
        harness = FakeProviderHarness({'fake-primary': lambda _: httpx.Response(200, json=next(replies))})
        _, store, _, chat, _ = self._make_chat(harness, authorized=[])
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Check this order: ' + 'synthetic packing list. ' * 800), 'Done.')
        settled = [row for row in store.read('costs.jsonl') if row['type'] == 'settle']
        observed = [(row['prompt_tokens'], row['usage_status']) for row in settled if 'prompt_tokens' in row]
        self.assertEqual(observed, [(7500, 'reported'), (3000, 'unreliable_underreported')])

    def test_two_timeouts_settle_the_actual_attempt_ids(self):
        def timeout(_):
            raise httpx.ReadTimeout('test timeout')
        harness = FakeProviderHarness({'fake-primary': timeout, 'fake-backup': timeout})
        _, store, budget, chat, _ = self._make_chat(harness, authorized=['builtin:backup'])
        with patch('openai.OpenAI', side_effect=harness.openai_factory), self.assertRaises(RequestFailed):
            chat.send('Try both')
        costs = store.read('costs.jsonl')
        sent = [r['id'] for r in costs if r['type'] == 'dispatch']
        self.assertEqual(len(set(sent)), 2)
        for kind in ('reserve', 'settle'):
            self.assertCountEqual([r['id'] for r in costs if r['type'] == kind], sent)
        self.assertEqual(budget.totals()[2], 0)

    def test_1_transient_rate_limit_switches_once_with_independent_ledger_entries(self):
        harness = FakeProviderHarness({
            'fake-primary': lambda _: httpx.Response(429, json={'error': {'message': 'rate limited'}}),
            'fake-backup': lambda _: httpx.Response(200, json=_completion_json('fake-backup', 'Recovered after 429.')),
        })
        _, store, budget, chat, _ = self._make_chat(harness, authorized=['builtin:backup'])

        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            reply = chat.send('Hi after rate limit')

        self.assertEqual(reply, 'Recovered after 429.')
        self.assertEqual([c['model'] for c in harness.calls], ['fake-primary', 'fake-backup'])
        costs = store.read('costs.jsonl')
        dispatches = [r['id'] for r in costs if r.get('type') == 'dispatch']
        self.assertEqual(len(dispatches), 2)
        self.assertEqual(len(set(dispatches)), 2)
        settles = {r['id']: r for r in costs if r.get('type') == 'settle'}
        self.assertEqual(settles[dispatches[0]]['accounting'], 'failover-rate_limit')
        self.assertGreater(Decimal(settles[dispatches[0]]['amount']), Decimal(0))
        self.assertEqual(settles[dispatches[1]]['prompt_tokens'], 100)
        self.assertEqual(budget.totals()[2], Decimal(0))

    def test_2_failover_to_backup_persists_cooldown_across_restart_without_probing(self):
        def primary_handler(_req):
            return httpx.Response(503, json={'error': {'message': 'temporarily unavailable'}})

        def backup_handler(req):
            # Persona and user input must survive failover intact.
            text = json.dumps(req['messages'], ensure_ascii=False)
            assert 'Test persona: concise companion.' in text
            assert 'Need continuity' in text
            return httpx.Response(200, json=_completion_json('fake-backup', 'Served by backup.'))

        harness = FakeProviderHarness({'fake-primary': primary_handler, 'fake-backup': backup_handler})
        _, store, _, chat, _ = self._make_chat(harness, authorized=['builtin:backup'])

        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            reply = chat.send('Need continuity')

        self.assertEqual(reply, 'Served by backup.')
        self.assertEqual([c['model'] for c in harness.calls], ['fake-primary', 'fake-backup'])
        self.assertEqual(chat.last_actual_model['model'], 'fake-backup')

        # Simulate restart: cooldown persists on disk, no paid probe sent to primary.
        harness.calls.clear()
        _, _, _, restarted_chat, _ = self._make_chat(harness, authorized=None)
        self.assertTrue(restarted_chat.model_router.candidate_health('builtin:primary')['in_cooldown'])
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            reply2 = restarted_chat.send('Need continuity again')
        self.assertEqual(reply2, 'Served by backup.')
        self.assertEqual([c['model'] for c in harness.calls], ['fake-backup'])

    def test_3_auth_error_never_blind_retried_and_local_unverified_ledger_stops_dispatch(self):
        def primary(req):
            if any(msg['role'] == 'tool' for msg in req['messages']):
                return httpx.Response(401, json={'error': {'message': 'bad key sk-secret123'}})
            return httpx.Response(200, json=_completion_json(
                'fake-primary', tool_calls=[_tool_call('write', 'write_file', {'path': 'safe.txt', 'content': 'hello'})]))

        def backup(req):
            self.assertTrue(req['tools'])
            self.assertEqual([(msg['tool_call_id'], msg['content']) for msg in req['messages'] if msg['role'] == 'tool'],
                             [('write', 'Wrote safe.txt')])
            return httpx.Response(200, json=_completion_json('fake-unknown-caps', 'Backup ok.'))

        harness = FakeProviderHarness({'fake-primary': primary, 'fake-unknown-caps': backup})
        tools = FakeTools()
        cfg, store, _, chat, _ = self._make_chat(harness, authorized=[], tools=tools)
        from veil.server.web_agent import Hub
        hub = Hub(self.root, 'test')
        hub.chat = chat
        original_role = cfg.models.primary_id('autonomy')
        hub.save_models({'fallback': {'id': 'builtin:unknown_caps', 'enabled': True}})
        view = hub.save_models({'fallback': {'id': 'builtin:backup', 'enabled': True}})
        self.assertEqual(view['authorized_models'], ['builtin:unknown_caps', 'builtin:backup'])
        view = hub.save_models({'fallback': {'id': 'builtin:backup', 'enabled': False}})
        self.assertEqual(view['authorized_models'], ['builtin:unknown_caps'])
        persisted = load_character(self.root, 'test').models
        self.assertEqual(persisted.primary_id('autonomy'), original_role)
        self.assertEqual(persisted.public()['authorized_models'], ['builtin:unknown_caps'])

        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            reply = chat.send('Auth failover', autonomy=True)
        self.assertEqual(reply, 'Backup ok.')
        # The authorized backup takes the step with tools even without a capability flag.
        self.assertEqual([c['model'] for c in harness.calls], ['fake-primary', 'fake-primary', 'fake-unknown-caps'])
        self.assertEqual(tools.invocations, [('write_file', {'path': 'safe.txt', 'content': 'hello'})])

        # Now mark ledger unverified: must stop before ANY dispatch or failover.
        ledger_recovery.mark_unverified(store.root, 'test_corrupt_ledger', 'test', 'costs.jsonl')
        harness.calls.clear()
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            with self.assertRaises(BudgetExceeded):
                chat.send('Should not dispatch')
        self.assertEqual(harness.calls, [])

    def test_4_unauthorized_and_revoked_keys_are_rejected(self):
        harness = FakeProviderHarness({
            'fake-primary': lambda _r: httpx.Response(503, json={'error': {'message': 'down'}}),
            'fake-unauth': lambda _r: httpx.Response(200, json=_completion_json('fake-unauth', 'SHOULD NOT RUN')),
            'fake-unknown-caps': lambda _r: httpx.Response(401, json={'error': {'message': 'invalid key'}}),
            'fake-backup': lambda _r: httpx.Response(200, json=_completion_json('fake-backup', 'Authorized backup ok.')),
        })
        # Authorize unknown_caps (tools capability unknown!) and backup; leave keyed_unauth unauthorized!
        cfg, _, _, chat, _ = self._make_chat(harness, authorized=['builtin:unknown_caps', 'builtin:backup'])

        # Peter tries to select keyed_unauth -> rejected (key != authorized).
        res_unauth, state_unauth, _ = chat.model_router.invoke_tool(
            chat, {'action': 'select', 'model_id': 'builtin:keyed_unauth'})
        self.assertEqual(state_unauth, '被拒绝')
        self.assertIn('not an authorized candidate', res_unauth)

        # An authorized model need not be manually labelled to receive tools.
        _, state_unk, _ = chat.model_router.invoke_tool(
            chat, {'action': 'select', 'model_id': 'builtin:unknown_caps'},
            tools=chat.tool_schemas())
        self.assertEqual(state_unk, '成功')
        chat.model_router.invoke_tool(chat, {'action': 'reset'})

        # Failover tries the authorized backups in order, never the unselected keyed route.
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            reply = chat.send('Run with tools')
        self.assertEqual(reply, 'Authorized backup ok.')
        self.assertEqual([c['model'] for c in harness.calls],
                         ['fake-primary', 'fake-unknown-caps', 'fake-backup'])

        # Revoke backup after selecting it -> pre-dispatch catches revocation immediately.
        _, state_sel, _ = chat.model_router.invoke_tool(
            chat, {'action': 'select', 'model_id': 'builtin:backup'}, tools=chat.tool_schemas())
        self.assertEqual(state_sel, '成功')
        cfg.models.save({'authorized_models': []})  # revoked!
        harness.calls.clear()
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            with self.assertRaises(RequestFailed):
                chat.send('After revocation')
        # Backup was NOT called because authorization was revoked before dispatch; primary still in cooldown.
        self.assertEqual(harness.calls, [])

    def test_5_budget_insufficient_skips_expensive_or_blocks_all(self):
        harness = FakeProviderHarness({
            'fake-expensive': lambda _r: httpx.Response(200, json=_completion_json('fake-expensive', 'Too pricey')),
            'fake-backup': lambda _r: httpx.Response(200, json=_completion_json('fake-backup', 'Cheap backup ok.')),
        })
        cfg, _, _, chat, _ = self._make_chat(harness, authorized=['builtin:backup'], daily=Decimal('1'))
        cfg.models.use('peter', 'builtin:expensive')
        chat._apply_pending_model(('expensive', cfg.models.chosen('peter')[2]))

        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            reply = chat.send('Stay under 1 CNY')
        self.assertEqual(reply, 'Cheap backup ok.')
        self.assertEqual([c['model'] for c in harness.calls], ['fake-backup'])

        # With tiny budget where even backup cannot fit -> BudgetExceeded, zero calls.
        harness.calls.clear()
        cfg.models.save({'limits': {'daily_cny': '0.0001', 'monthly_cny': '300'}})
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            with self.assertRaises(BudgetExceeded):
                chat.send('No budget left')
        self.assertEqual(harness.calls, [])

    def test_6_mid_turn_switch_preserves_receipts_and_blocks_replay_of_succeeded_and_unknown_tools(self):
        tools = FakeTools()
        step_counter = {'primary': 0, 'backup': 0}

        def primary_handler(_req):
            step_counter['primary'] += 1
            if step_counter['primary'] == 1:
                return httpx.Response(200, json=_completion_json(
                    'fake-primary', tool_calls=[_tool_call('c1', 'write_file', {'path': 'note.txt', 'content': 'v1'})]))
            return httpx.Response(503, json={'error': {'message': 'primary down mid-turn'}})

        def backup_handler(req):
            step_counter['backup'] += 1
            if step_counter['backup'] == 1:
                # Verify backup sees the step-0 tool receipt in loop_messages!
                tool_msgs = [m for m in req['messages'] if m.get('role') == 'tool']
                assert any('Wrote note.txt' in str(m.get('content', '')) for m in tool_msgs)
                # Backup finishes cleanly from step 1 without re-running write_file.
                return httpx.Response(200, json=_completion_json('fake-backup', 'Finished on backup after note.txt.'))
            return httpx.Response(200, json=_completion_json('fake-backup', 'Done.'))

        harness = FakeProviderHarness({'fake-primary': primary_handler, 'fake-backup': backup_handler})
        _, store, _, chat, _ = self._make_chat(harness, authorized=['builtin:backup'], tools=tools)

        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            reply = chat.send('Write note.txt and report')

        self.assertEqual(reply, 'Finished on backup after note.txt.')
        self.assertEqual(len(tools.invocations), 1)
        tool_rows = store.read('test/tools.jsonl')
        write_rows = [r for r in tool_rows if r.get('tool') == 'write_file' and r.get('state') == '成功']
        self.assertEqual(len(write_rows), 1)
        origin_req = write_rows[0]['request_id']

        # Now verify G2-01 unknown-outcome tool is NOT bypassed when model changes on retry/resume!
        tools2 = FakeTools()
        tools2.next_state = '结果未知'
        calls_unknown = {'primary': 0, 'backup': 0}

        def primary_unknown(_req):
            calls_unknown['primary'] += 1
            if calls_unknown['primary'] == 1:
                return httpx.Response(200, json=_completion_json(
                    'fake-primary', tool_calls=[_tool_call('u1', 'write_file', {'path': 'uncertain.txt', 'content': 'x'})]))
            return httpx.Response(503, json={'error': {'message': 'down'}})

        def backup_tries_replay(req):
            calls_unknown['backup'] += 1
            if calls_unknown['backup'] == 1:
                # Backup attempts to replay the unknown-outcome write_file!
                return httpx.Response(200, json=_completion_json(
                    'fake-backup', tool_calls=[_tool_call('u2', 'write_file', {'path': 'uncertain.txt', 'content': 'x'})]))
            return httpx.Response(200, json=_completion_json('fake-backup', 'Blocked replay as expected.'))

        harness2 = FakeProviderHarness({'fake-primary': primary_unknown, 'fake-backup': backup_tries_replay})
        _, _, _, chat2, _ = self._make_chat(harness2, authorized=['builtin:backup'], tools=tools2)
        # Clear primary cooldown from earlier subtest.
        chat2.model_router.record_success('builtin:primary', 0.1)
        with patch('openai.OpenAI', side_effect=harness2.openai_factory):
            reply_u = chat2.send('Write uncertain.txt', retry_of_request_id=origin_req)
        self.assertEqual(reply_u, 'Blocked replay as expected.')
        # write_file only ran ONCE; backup's replay attempt was blocked by tool_replay_guard!
        self.assertEqual(len(tools2.invocations), 1)

    def test_autonomous_wake_resume_keeps_id_and_delivers_real_bubble(self):
        from veil.autonomy.autonomy import AutonomyController
        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub

        (self.root / 'characters' / 'test' / 'character.toml').write_text(
            CHARACTER_TOML + '\n[tool_aliases]\nsend_message = "bubble_up"\n', encoding='utf-8')

        phase = {'ready': False, 'called': False, 'ordinary': False}

        def endpoint(req):
            if phase['ordinary']:
                return httpx.Response(200, json=_completion_json('fake-primary', 'Back to ordinary chat.'))
            if not phase['ready']:
                return httpx.Response(503, json={'error': {'message': 'offline until after wake'}})
            if not phase['called']:
                phase['called'] = True
                self.assertTrue(reopened_hub.autonomy_busy)
                self.assertFalse(any(m.get('role') == 'tool' for m in req['messages']))
                self.assertTrue(any(t['function']['name'] == 'bubble_up' for t in req['tools']))
                return httpx.Response(200, json=_completion_json(req['model'], tool_calls=[
                    _tool_call('resume-send', 'bubble_up', {'text': 'A real resumed bubble.'})
                ]))
            self.assertTrue(any(m.get('role') == 'tool' and 'queued' in str(m.get('content')) for m in req['messages']))
            return httpx.Response(200, json=_completion_json(req['model'], 'Finished the wake.'))

        def primary(req):
            if not phase['ordinary']:
                return httpx.Response(503, json={'error': {'message': 'primary is offline'}})
            return endpoint(req)

        harness = FakeProviderHarness({'fake-primary': primary, 'fake-backup': endpoint})
        _, store, _, chat, _ = self._make_chat(harness, authorized=['builtin:backup'])
        activity = ActivityState(store.root / 'test' / 'resident-state.json')
        hub = Hub('Test', activity)
        activity.set(True)
        hub.chat = chat
        controller = AutonomyController(chat, hub)
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            controller.run()
        waiting = chat.paused_tasks.paused_task()
        self.assertIsNotNone(waiting, controller.rows[-1].get("result_reason"))
        self.assertEqual(waiting['status'], 'waiting')
        self.assertEqual(waiting['autonomy_run_id'], controller.rows[-1]['started_at'])
        self.assertIsNone(chat.autonomy_run_id)

        phase['ready'] = True
        self._advance(3600)
        _, _, _, restarted, _ = self._make_chat(harness, authorized=None)
        reopened_hub = Hub(restarted.cfg.name, activity)
        reopened_hub.chat = restarted
        reopened = AutonomyController(restarted, reopened_hub)
        restarted.activity_enabled = activity.enabled
        due = restarted.paused_tasks.claim_due_paused_task(restarted)
        self.assertIsNotNone(due)
        normal_output, normal_approval = restarted.output, restarted.approval
        reopened_hub.set_composing(True)
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            resume_claimed(restarted, due, reopened_hub.output, runner=reopened)
        self.assertFalse(reopened_hub.autonomy_busy)
        reopened_hub._flush_autonomy_messages()
        self.assertFalse(any(row.get('content') == 'A real resumed bubble.'
                             for row in store.read('test/chat.jsonl')))
        self.assertFalse(any(event.get('text') == 'A real resumed bubble.' for event in reopened_hub.events))
        reopened_hub.set_composing(False)
        reopened_hub._flush_autonomy_messages()
        reopened_hub._flush_autonomy_messages()
        task = restarted.paused_tasks.paused_task()
        self.assertEqual(task['status'], 'completed', str(restarted.last_tool_summaries) or task.get('failure_reason'))
        found = [row for row in store.read('test/chat.jsonl') if row.get('content') == 'A real resumed bubble.']
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]['autonomy_run_id'], waiting['autonomy_run_id'])
        self.assertTrue(any(event.get('kind') == 'assistant' and event.get('text') == 'A real resumed bubble.' for event in reopened_hub.events))
        self.assertEqual(restarted.last_actual_model['model'], 'fake-backup')
        self.assertIsNone(restarted.autonomy_run_id)
        self.assertIs(restarted.output, normal_output)
        self.assertIs(restarted.approval, normal_approval)
        phase['ordinary'] = True
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            reply = restarted.send('Are you back?')
        self.assertEqual(reply, 'Back to ordinary chat.')
        ordinary = next(row for row in reversed(store.read('test/chat.jsonl')) if row.get('role') == 'assistant')
        self.assertEqual(ordinary['content'], reply)
        self.assertFalse(ordinary.get('autonomy_run_id'))

    def test_7_all_candidates_fail_saves_paused_task_restart_resumes_and_cancel_stops(self):
        tools = FakeTools()
        state = {'phase': 'fail_step1', 'primary_calls': 0, 'backup_calls': 0}

        def primary_handler(_req):
            state['primary_calls'] += 1
            if state['phase'] == 'fail_step1' and state['primary_calls'] == 1:
                return httpx.Response(200, json=_completion_json(
                    'fake-primary', tool_calls=[_tool_call('p1', 'write_file', {'path': 'saved.txt', 'content': 'ok'})]))
            if state['phase'] == 'fail_step1':
                return httpx.Response(503, json={'error': {'message': 'primary down'}})
            # After recovery: try to replay write_file once, then finish!
            if state['primary_calls'] == 4:
                return httpx.Response(200, json=_completion_json(
                    'fake-primary', tool_calls=[_tool_call('p2', 'write_file', {'path': 'saved.txt', 'content': 'ok'})]))
            return httpx.Response(200, json=_completion_json('fake-primary', 'Resumed and completed original task.'))

        def backup_handler(_req):
            state['backup_calls'] += 1
            return httpx.Response(503, json={'error': {'message': 'backup also down'}})

        harness = FakeProviderHarness({'fake-primary': primary_handler, 'fake-backup': backup_handler})
        _, store, _, chat, _ = self._make_chat(harness, authorized=['builtin:backup'], tools=tools)

        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            with self.assertRaises(RequestFailed):
                chat.send('Save saved.txt then summarize')

        paused = chat.paused_tasks.paused_task()
        self.assertIsNotNone(paused)
        self.assertEqual(paused['status'], 'waiting')
        self.assertEqual(len(paused['completed_results']), 1)
        self.assertEqual(paused['completed_results'][0]['tool'], 'write_file')
        self.assertGreater(Decimal(paused['cost_cny']), Decimal(0))
        origin_req = paused['request_id']

        # Before cooldown expires: claim_due_paused_task does NOT spin-loop or probe.
        calls_before = len(harness.calls)
        self.assertIsNone(chat.paused_tasks.claim_due_paused_task(chat))
        self.assertEqual(len(harness.calls), calls_before)

        # Restart after cooldown with no tool capability registrations.
        state['phase'] = 'recovered'
        self._advance(3600)
        (self.root / 'characters' / 'test' / 'character.toml').write_text(
            CHARACTER_TOML.replace('supports_tools = true\n', ''), encoding='utf-8')
        _, _, _, restarted, _ = self._make_chat(harness, authorized=None, tools=tools)
        due = restarted.paused_tasks.claim_due_paused_task(restarted)
        self.assertIsNotNone(due)
        self.assertEqual(due['request_id'], origin_req)

        outputs = []
        scheduled = iter((ChatAction('paused_task_resume', due), '/quit'))
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            run_chat(restarted, input_fn=lambda _: next(scheduled), output=outputs.append,
                     drop=lambda: False, start_notes=False)

        self.assertEqual(restarted.paused_tasks.paused_task()['status'], 'completed')
        # Completed write_file from step 0 was NOT re-executed on resume!
        self.assertEqual(len(tools.invocations), 1)
        self.assertTrue(any('Resumed and completed original task.' in str(o) for o in outputs))
        from veil.core.veil_agent import ActivityState
        from veil.server.chat_timeline import restore_chat_timeline
        from veil.server.web_agent import Hub
        restarted.history, restarted.rounds = restarted.recent()
        hub = Hub('Test', ActivityState(store.root / 'test/runtime-test.json'))
        restore_chat_timeline(hub, restarted)
        self.assertTrue(any(event['text'] == 'Resumed and completed original task.' for event in hub.events))
        self.assertFalse(any(event['kind'] == 'error' for event in hub.events))

        # Verify user cancel stops a waiting paused task permanently.
        restarted.paused_tasks.save_paused_task(
            restarted, role='peter', autonomy=False, request_id='req-cancel',
            goal='test cancel', input_text='test cancel', completed_results=[],
            failure_reason='all down',
        )
        self.assertTrue(restarted.paused_tasks.cancel_paused_task('user_cancelled'))
        self._advance(3600)
        self.assertIsNone(restarted.paused_tasks.claim_due_paused_task(restarted))
        self.assertEqual(restarted.paused_tasks.paused_task()['status'], 'cancelled')

        # Verify cancelling after claim (before paused_task_due calls chat.send) stops execution.
        restarted.paused_tasks.save_paused_task(
            restarted, role='peter', autonomy=False, request_id='req-cancel-race',
            goal='test cancel race', input_text='test cancel race', completed_results=[],
            failure_reason='all down',
        )
        self._advance(3600)
        claimed = restarted.paused_tasks.claim_due_paused_task(restarted)
        self.assertIsNotNone(claimed)
        restarted.paused_tasks.cancel_paused_task('user_stop')
        calls_before_cancel = len(harness.calls)
        resume_claimed(restarted, claimed, lambda *_: None)
        self.assertEqual(len(harness.calls), calls_before_cancel)

    def test_resumed_autonomy_charges_the_same_wake(self):
        harness = FakeProviderHarness({'fake-primary': lambda _: httpx.Response(
            200, json=_completion_json('fake-primary', 'Finished.'))})
        _, store, budget, chat, _ = self._make_chat(harness)
        wake_id = 'wake-original'
        item = chat.pending_approvals.add('Wake grant', kind='budget', amount_cny='1',
                                          target={'activity': 'autonomy'})
        chat.pending_approvals.decide(item['id'], 'approved')
        grant = chat.pending_approvals.take_next_budget_grant(lambda: False, wake_id=wake_id)
        self.assertEqual(grant, 1)
        with chat.background_turn(wake_id), budget.autonomous(chat.cfg.id, daily=Decimal('0.01'), wake_id=wake_id):
            reserve = budget.reserve_amount(chat.cfg.id, 'fake-primary', Decimal('0.01'), 'test')
            budget.settle_estimate(reserve, 'test')
            chat.autonomy_run_budget = Decimal('0.05')
            with budget.granted(grant):
                chat.paused_tasks.save_paused_task(
                    chat, role='autonomy', autonomy=True, request_id='original-request',
                    goal='Finish the note', input_text='Finish the note', completed_results=[],
                    failure_reason='retry after cooldown',
                )
        chat.autonomy_run_budget = None
        task = chat.paused_tasks.paused_task()
        self.assertEqual(Decimal(task['autonomy_base_budget']), 0)
        self.assertEqual(task['autonomy_run_id'], wake_id)
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            resume_claimed(chat, task, lambda *_: None)
        self.assertEqual(len(harness.calls), 1)
        self.assertTrue(any(row.get('wake_id') == wake_id for row in store.read('costs.jsonl')))
        self.assertGreater(budget.wake_cost(chat.cfg.id, wake_id), Decimal('0.01'))
        self.assertEqual(budget.current_grant(), 0)
        self.assertIsNone(chat.autonomy_run_budget)

    def test_recalled_message_is_not_resent_when_model_recovers(self):
        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub
        marker = 'fixture: retract this'
        ready = False

        def provider(req):
            if ready:
                return httpx.Response(200, json=_completion_json(req['model'], 'Recovered.'))
            return httpx.Response(503, json={'error': {'message': 'fixture provider down'}})

        harness = FakeProviderHarness({'fake-primary': provider, 'fake-backup': provider})
        _, store, _, chat, _ = self._make_chat(harness)
        # The recall window in production uses real time; the fake clock must be near it so the
        # stored row time (ticket 597 writes the request clock) is inside the two-minute window.
        self.now_dt = datetime.now().astimezone()
        with patch('openai.OpenAI', side_effect=harness.openai_factory), self.assertRaises(RequestFailed):
            chat.send(marker, message_id='recall-test')
        hub = Hub('Test', ActivityState(store.root / 'test/runtime-test.json'))
        hub.chat, hub.busy = chat, False
        self.assertEqual(message_action(hub, 'recall', message_id='recall-test'), '消息已撤回。')
        ready = True
        self._advance(3600)
        _, _, _, restarted, _ = self._make_chat(harness, authorized=None)
        action, due = user_notices.claim_due_scheduled_work(restarted)
        self.assertEqual(action, 'paused_task_resume')
        attempts = len(harness.calls)
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            resume_claimed(restarted, due, hub.output)
        self.assertEqual(len(harness.calls), attempts)
        self.assertEqual(restarted.paused_tasks.paused_task()['status'], 'cancelled')

    def test_manual_reply_ends_old_automatic_resume(self):
        from veil.chat import delivery

        harness = FakeProviderHarness({})
        _, store, _, chat, _ = self._make_chat(harness)
        store.append(chat.path, {'role': 'user', 'request_id': 'original',
                                 'message_id': 'original', 'content': 'Please reply'})
        store.append('test/message-processing.jsonl', {
            'batch_id': 'original', 'message_ids': ['original'], 'state': 'failed',
            'request_id': 'original', 'at': self.now_dt.isoformat()})
        chat.history_events = store.read(chat.path)
        chat.paused_tasks.save_paused_task(
            chat, role='peter', autonomy=False, request_id='original',
            goal='Please reply', input_text='Please reply', completed_results=[],
            failure_reason='provider unavailable',
            failed_candidates=[{'id': 'builtin:primary', 'reason': 'timeout'}])
        batch = delivery.failed_chat_batch(chat, 'original')
        self.assertIsNotNone(batch)
        delivery.settle_chat_reply(chat, batch)
        self.assertEqual(chat.paused_tasks.paused_task()['status'], 'cancelled')
        self._advance(3600)
        self.assertIsNone(chat.paused_tasks.claim_due_paused_task(chat))
        self.assertEqual(harness.calls, [])

        # A task already claimed before the delivery must also stop before dispatch.
        task = chat.paused_tasks.save_paused_task(
            chat, role='peter', autonomy=False, request_id='original',
            goal='Please reply', input_text='Please reply', completed_results=[],
            failure_reason='provider unavailable',
            failed_candidates=[{'id': 'builtin:primary', 'reason': 'timeout'}])
        self._advance(3600)
        claimed = chat.paused_tasks.claim_due_paused_task(chat)
        self.assertIsNotNone(claimed)
        store.append('test/message-processing.jsonl', {
            'batch_id': 'original', 'state': 'replied',
            'at': (datetime.fromisoformat(task['created_at']) + timedelta(seconds=1)).isoformat()})
        with patch.object(chat, 'send') as send:
            resume_claimed(chat, claimed, lambda *_: None)
        send.assert_not_called()
        self.assertEqual(chat.paused_tasks.paused_task(task['id'])['status'], 'cancelled')

    def test_failed_message_manual_reply_does_not_auto_reply_again(self):
        ready = {'value': False}

        def provider(req):
            if not ready['value']:
                return httpx.Response(503, json={'error': {'message': 'fictional outage'}})
            return httpx.Response(200, json=_completion_json(req['model'], 'One recovered reply.'))

        harness = FakeProviderHarness({'fake-primary': provider, 'fake-backup': provider})
        _, store, _, chat, _ = self._make_chat(harness)
        with patch('openai.OpenAI', side_effect=harness.openai_factory), self.assertRaises(RequestFailed):
            chat.send('Please answer once.', message_id='original')
        self.assertEqual(chat.paused_tasks.paused_task()['status'], 'waiting')
        ready['value'] = True
        self._advance(3600)
        replies = []
        inputs = iter([ChatAction('request_reply', {}), '/quit'])
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            run_chat(chat, input_fn=lambda _: next(inputs), output=replies.append,
                     drop=lambda: False, start_notes=False)
        self.assertEqual(sum(row.get('content') == 'One recovered reply.'
                             for row in store.read(chat.path)), 1, repr(replies))
        self.assertEqual(chat.paused_tasks.paused_task()['status'], 'cancelled')
        calls = len(harness.calls)
        self._advance(3600)
        _, _, _, reopened, _ = self._make_chat(harness, authorized=None)
        self.assertIsNone(reopened.paused_tasks.claim_due_paused_task(reopened))
        self.assertEqual(len(harness.calls), calls)

    def test_failed_request_reply_does_not_turn_button_press_into_auto_resume(self):
        ready = False

        def provider(req):
            if not ready:
                return httpx.Response(503, json={'error': {'message': 'fictional outage'}})
            return httpx.Response(200, json=_completion_json(req['model'], 'One manual reply.'))

        harness = FakeProviderHarness({'fake-primary': provider, 'fake-backup': provider})
        _, store, _, chat, _ = self._make_chat(harness)

        def press():
            inputs = iter([ChatAction('request_reply', {}), '/quit'])
            with patch('openai.OpenAI', side_effect=harness.openai_factory):
                run_chat(chat, input_fn=lambda _: next(inputs), output=lambda _: None,
                         drop=lambda: False, start_notes=False)

        press()
        self.assertTrue(harness.calls)
        self.assertIsNone(chat.paused_tasks.paused_task())
        ready = True
        self._advance(3600)
        press()
        _, _, _, reopened, _ = self._make_chat(harness, authorized=None)
        self.assertIsNone(reopened.paused_tasks.claim_due_paused_task(reopened))
        self.assertEqual(sum(row.get('content') == 'One manual reply.'
                             for row in store.read(chat.path)), 1)

    def test_resume_rejects_previous_session_input_even_if_task_was_already_claimed(self):
        from veil.chat.delivery import resume_input_is_current

        harness = FakeProviderHarness({
            'fake-primary': lambda _: httpx.Response(503, json={'error': {'message': 'fixture down'}}),
            'fake-backup': lambda _: httpx.Response(503, json={'error': {'message': 'fixture down'}}),
        })
        _, _, _, chat, _ = self._make_chat(harness)
        with patch('openai.OpenAI', side_effect=harness.openai_factory), self.assertRaises(RequestFailed):
            chat.send('old conversation text', message_id='old-text')
        self._advance(3600)
        claimed = chat.paused_tasks.claim_due_paused_task(chat)
        self.assertTrue(resume_input_is_current(chat, claimed))
        chat.start_new_conversation()
        _, _, _, reopened, _ = self._make_chat(harness, authorized=None)
        self.assertFalse(resume_input_is_current(reopened, claimed))
        self.assertTrue(any(row['content'] == 'old conversation text' for row in reopened._chat_rows()))

    def test_two_paused_tasks_survive_restart_and_stop_during_send(self):
        harness = FakeProviderHarness({})
        _, _, _, chat, _ = self._make_chat(harness)
        for request in ('first', 'second'):
            chat.paused_tasks.save_paused_task(
                chat, role='peter', autonomy=False, request_id=request, goal=request,
                input_text=request, completed_results=[], failure_reason='relay offline')
        self._advance(3600)
        first = chat.paused_tasks.claim_due_paused_task(chat)
        self.assertEqual(first['request_id'], 'first')
        # Disappear after claiming but before sending; restart must not strand the claim.
        _, _, _, restarted, _ = self._make_chat(harness, authorized=None)
        claimed = restarted.paused_tasks.claim_due_paused_task(restarted)
        self.assertEqual(claimed['id'], first['id'])
        send = restarted.send

        def stop_after_selecting_resume(*args, **kwargs):
            restarted.paused_tasks.cancel_paused_task('user_stop', task_id=claimed['id'])
            restarted.user_stop.set()
            return send(*args, **kwargs)

        with patch.object(restarted, 'send', side_effect=stop_after_selecting_resume):
            resume_claimed(restarted, claimed, lambda *_: None)
        self.assertEqual(harness.calls, [])
        second = restarted.paused_tasks.claim_due_paused_task(restarted)
        self.assertEqual(second['request_id'], 'second')

    def test_corrupt_routing_state_is_not_overwritten_or_dispatched(self):
        harness = FakeProviderHarness({})
        _, _, _, chat, _ = self._make_chat(harness)
        router = chat.model_router
        router.path.parent.mkdir(exist_ok=True, parents=True)
        router.path.write_text('{bad state', encoding='utf-8')
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            with self.assertRaisesRegex(UserError, '模型切换记录无法读取'):
                chat.send('hello')
        self.assertEqual(router.path.read_text(encoding='utf-8'), '{bad state')
        self.assertEqual(harness.calls, [])

    def test_fresh_photo_and_enabled_glance_ignore_legacy_text_only_for_current_route(self):
        for role in ('peter', 'glance'):
            for refused in (False, True):
                with self.subTest(role=role, refused=refused):
                    self._check_fresh_image(role, refused)

    def _check_fresh_image(self, role, refused):
        character = self.root / 'characters' / 'test' / 'character.toml'
        character.write_text(CHARACTER_TOML.replace('input_modalities = ["text", "image"]',
                                                  'input_modalities = ["text"]', 1), encoding='utf-8')
        photo = 'data:image/png;base64,AAAA'

        def primary(req):
            self.assertTrue(any(part.get('type') == 'image_url' and part['image_url']['url'] == photo
                                for msg in req['messages'] if isinstance(msg['content'], list)
                                for part in msg['content']))
            if refused:
                return httpx.Response(400, json={'error': {'message': 'image input unsupported'}})
            return httpx.Response(200, json=_completion_json('fake-primary', 'I can see the photo.'))

        harness = FakeProviderHarness({'fake-primary': primary})
        _, _, budget, chat, _ = self._make_chat(harness, authorized=[])
        chat.glance_mode = role == 'glance'
        if chat.glance_mode:
            chat.autonomy_run_id = 'glance:test-image'
        kwargs = ({'transient_images': [photo], 'autonomy': True} if chat.glance_mode else
                  {'media': {'filename': 'fake.png', 'mime': 'image/png'}})
        with (patch.object(chat, '_photo_content', return_value=[
                    {'type': 'text', 'text': 'photo'},
                    {'type': 'image_url', 'image_url': {'url': photo}}]),
              patch('openai.OpenAI', side_effect=harness.openai_factory),
              budget.glancing(chat.cfg.id) if chat.glance_mode else nullcontext()):
            if refused:
                with self.assertRaisesRegex(RequestFailed, '当前模型接口不接收这张图'):
                    chat.send('Look at this', **kwargs)
            else:
                self.assertEqual(chat.send('Look at this', **kwargs), 'I can see the photo.')
        self.assertEqual([call['model'] for call in harness.calls], ['fake-primary'])
        self.assertIsNone(chat.paused_tasks.paused_task())

    def test_image_fallback_skips_explicit_text_only_without_charging_it(self):
        harness = FakeProviderHarness({
            'fake-primary': lambda _: httpx.Response(503, json={'error': {'message': 'offline'}}),
            'fake-unknown-caps': lambda _: httpx.Response(200, json=_completion_json('fake-unknown-caps', 'OK')),
        })
        cfg, store, budget, chat, _ = self._make_chat(harness, authorized=['builtin:backup', 'builtin:unknown_caps'])
        cfg.models.save({'builtin_overrides': {'backup': {'input_modalities': ['text']}}})
        content = [{'type': 'text', 'text': 'photo'},
                   {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAAA'}}]
        with (patch.object(chat, '_photo_content', return_value=content),
              patch('openai.OpenAI', side_effect=harness.openai_factory)):
            self.assertEqual(chat.send('Look', media={'filename': 'fake.png', 'mime': 'image/png'}), 'OK')
        self.assertEqual([c['model'] for c in harness.calls], ['fake-primary', 'fake-unknown-caps'])
        self.assertEqual(sum(r['type'] == 'dispatch' for r in store.read('costs.jsonl')), 2)
        self.assertEqual(budget.totals()[2], 0)

    def test_fallback_tries_the_same_photo_without_image_capability_metadata(self):
        photo = 'data:image/png;base64,AAAA'

        def with_photo(response):
            def handler(req):
                self.assertTrue(any(part.get('type') == 'image_url' and part['image_url']['url'] == photo
                                    for msg in req['messages'] if isinstance(msg['content'], list)
                                    for part in msg['content']))
                return response
            return handler

        harness = FakeProviderHarness({
            'fake-primary': with_photo(httpx.Response(400, json={'error': {'message': 'image input unsupported'}})),
            'fake-unknown-caps': with_photo(httpx.Response(200, json=_completion_json('fake-unknown-caps', 'Photo received.'))),
        })
        _, _, _, chat, _ = self._make_chat(harness, authorized=['builtin:unknown_caps'])
        content = [{'type': 'text', 'text': 'photo'}, {'type': 'image_url', 'image_url': {'url': photo}}]
        with (patch.object(chat, '_photo_content', return_value=content),
              patch('openai.OpenAI', side_effect=harness.openai_factory)):
            self.assertEqual(chat.send('Look', media={'filename': 'fake.png', 'mime': 'image/png'}), 'Photo received.')
        self.assertEqual([item['model'] for item in harness.calls], ['fake-primary', 'fake-unknown-caps'])

    def test_failover_stops_after_three_distinct_routes_without_background_retry(self):
        unavailable = lambda _req: httpx.Response(503, json={'error': {'message': 'down'}})
        harness = FakeProviderHarness({
            'fake-primary': unavailable, 'fake-backup': unavailable, 'fake-unknown-caps': unavailable,
            'fake-unauth': lambda _req: httpx.Response(200, json=_completion_json('fake-unauth', 'Last backup worked.')),
        })
        _, _, _, chat, _ = self._make_chat(
            harness, authorized=['builtin:backup', 'builtin:unknown_caps', 'builtin:keyed_unauth'])
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            with self.assertRaises(RequestFailed) as failed:
                chat.send('Please reply')
        self.assertEqual([item['model'] for item in harness.calls],
                         ['fake-primary', 'fake-backup', 'fake-unknown-caps'])
        self.assertIn('\u5df2\u8bd5\u8fc7\u4e09\u6761', failed.exception.chat_message)
        self.assertIsNone(chat.paused_tasks.paused_task())

    def test_chosen_route_not_blocked_by_stale_tool_metadata(self):
        character = self.root / 'characters' / 'test' / 'character.toml'
        character.write_text(CHARACTER_TOML.replace('supports_tools = true', 'supports_tools = false', 1),
                             encoding='utf-8')
        def primary(req):
            self.assertTrue(any(tool['function']['name'] == 'write_file' for tool in req['tools']))
            if any(msg['role'] == 'tool' for msg in req['messages']):
                return httpx.Response(200, json=_completion_json('fake-primary', 'Done.'))
            return httpx.Response(200, json=_completion_json('fake-primary', tool_calls=[
                _tool_call('write', 'write_file', {'path': 'safe.txt', 'content': 'hello'}),
            ]))
        harness = FakeProviderHarness({'fake-primary': primary})
        tools = FakeTools()
        _, _, _, chat, _ = self._make_chat(harness, tools=tools)
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Write a fixture.'), 'Done.')
        self.assertEqual(tools.invocations, [('write_file', {'path': 'safe.txt', 'content': 'hello'})])

    def test_unlabelled_default_can_take_over_after_a_manual_switch_fails(self):
        def primary(req):
            self.assertTrue(req['tools'])
            if any(msg.get('role') == 'tool' for msg in req['messages']):
                return httpx.Response(200, json=_completion_json('fake-primary', 'Continued.'))
            return httpx.Response(200, json=_completion_json('fake-primary', tool_calls=[
                _tool_call('pick', 'model_routing', {'action': 'select', 'model_id': 'builtin:backup'})]))

        def unavailable(req):
            self.assertTrue(req['tools'])
            return httpx.Response(400, json={'error': {'message': 'tools not supported'}})

        harness = FakeProviderHarness({'fake-primary': primary, 'fake-backup': unavailable})
        (self.root / 'characters' / 'test' / 'character.toml').write_text(
            CHARACTER_TOML.replace('supports_tools = true\n', ''), encoding='utf-8')
        _, _, _, chat, _ = self._make_chat(harness)
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Pick the backup and carry on'), 'Continued.')
        self.assertEqual([x['model'] for x in harness.calls], ['fake-primary', 'fake-backup', 'fake-primary'])

    def test_glance_can_continue_after_delivery_or_explicitly_finish(self):
        for done, screen_only in ((None, False), (False, False), (True, False), (None, True)):
            with self.subTest(done=done, screen_only=screen_only):
                self._check_glance_delivery(done, screen_only)

    def _check_glance_delivery(self, done, screen_only):
        character = self.root / 'characters' / 'test' / 'character.toml'
        character.write_text(CHARACTER_TOML.replace('supports_tools = true\n', '', 1)
                             + '\n[tool_aliases]\nsend_message = "bubble_up"\nscreen_pop = "ambush_your_screen"\n',
                             encoding='utf-8')
        tools = FakeTools()
        tools.tools.append(SimpleNamespace(name='screen_pop', description='Show the payload.',
                                           inputSchema={'type': 'object', 'properties': {'text': {'type': 'string'}}}))
        shown = []

        def show(args, **_kwargs):
            shown.append(args['text'])
            return 'shown', '成功', 'danmaku'

        tools.invoke_screen_pop = show

        def primary(req):
            if any(msg.get('role') == 'tool' for msg in req['messages']):
                return httpx.Response(200, json=_completion_json('fake-primary', 'Glance complete.'))
            args = {'text': 'Back at the desk'}
            if done is not None:
                args['done'] = done
            calls = [_tool_call('screen', 'ambush_your_screen', {'text': 'A little wave'})]
            if not screen_only:
                calls.append(_tool_call('bubble', 'bubble_up', args))
            if screen_only and len(harness.calls) > 1:
                return httpx.Response(200, json=_completion_json('fake-primary', 'Hello back.'))
            return httpx.Response(200, json=_completion_json('fake-primary', tool_calls=calls))

        harness = FakeProviderHarness({'fake-primary': primary})
        _, store, budget, chat, _ = self._make_chat(harness, authorized=[], tools=tools)
        chat.glance_mode = True
        chat.autonomy_run_id = f'glance:test-{done}-{screen_only}'
        chat.autonomy_message_output = lambda *_: None
        with patch('openai.OpenAI', side_effect=harness.openai_factory), budget.glancing(chat.cfg.id):
            reply = chat.send('Take a brief look.', autonomy=True)
        self.assertEqual(shown, ['A little wave'])
        self.assertEqual(len(harness.calls), 1 if done is True else 2)
        self.assertEqual(reply, 'Back at the desk' if done is True else 'Glance complete.')
        self.assertIsNone(chat.paused_tasks.paused_task())
        self.assertEqual(budget.totals()[2], Decimal(0))
        self.assertEqual([row['state'] for row in chat.last_tool_summaries], ['成功'] * (1 if screen_only else 2))
        if screen_only:
            self._advance(3600)
            self.assertIsNone(chat.paused_tasks.claim_due_paused_task(chat))
            chat.glance_mode = False
            with patch('openai.OpenAI', side_effect=harness.openai_factory):
                self.assertEqual(chat.send('Hello'), 'Hello back.')
            self.assertEqual(len(harness.calls), 3)
            self.assertEqual(shown, ['A little wave'])
        else:
            self.assertEqual(sum(row.get('content') == 'Back at the desk' and row.get('autonomy_run_id') == chat.autonomy_run_id for row in store.read(chat.path)),
                             1)

    def test_new_local_stop_ends_previous_transient_retry(self):
        _, _, _, chat, _ = self._make_chat(FakeProviderHarness({}))
        router = chat.paused_tasks
        chat.store.append(chat.path, {'role': 'user', 'request_id': 'temporarily-down', 'content': 'test'})
        router.save_paused_task(chat, role='peter', autonomy=False, request_id='temporarily-down',
                                goal='test', input_text='test', completed_results=[],
                                failure_reason='timeout',
                                failed_candidates=[{'id': 'builtin:primary', 'reason': 'timeout'}])
        self._advance(3600)
        due = router.claim_due_paused_task(chat)
        out = []
        with patch.object(chat, 'send', side_effect=TooLong('本轮已无法继续容纳所需上下文。')):
            resume_claimed(chat, due, out.append)
        task = router.paused_task()
        self.assertEqual(task['status'], 'exhausted')
        self.assertEqual(task['failed_candidates'], [])
        self.assertIn('上下文', task['failure_reason'])
        self.assertEqual(len(out), 1)
        self.assertIn('自动续跑', str(out[0]))
        self.assertIn('没有完成', str(out[0]))
        self.assertIn('上下文', str(out[0]))
        self.assertTrue(out[0].is_error)
        self.assertEqual(out[0].request_id, 'temporarily-down')
        self._advance(3600)
        self.assertIsNone(router.claim_due_paused_task(chat))

    def test_8_peter_inspects_and_autonomously_selects_temporary_model_without_changing_default(self):
        step = {'primary': 0, 'backup': 0}

        def primary_handler(req):
            step['primary'] += 1
            if step['primary'] == 1:
                return httpx.Response(200, json=_completion_json(
                    'fake-primary', tool_calls=[_tool_call('m1', 'model_routing', {'action': 'inspect'})]))
            if step['primary'] == 2:
                # Inspect result must include configured, active, authorized candidates, capabilities, health, pricing.
                tool_text = next(m['content'] for m in reversed(req['messages']) if m.get('role') == 'tool')
                data = json.loads(tool_text)
                ids = [c['id'] for c in data['candidates']]
                assert 'builtin:primary' in ids and 'builtin:backup' in ids
                assert 'builtin:keyed_unauth' not in ids
                return httpx.Response(200, json=_completion_json(
                    'fake-primary', tool_calls=[_tool_call(
                        'm2', 'model_routing', {'action': 'select', 'model_id': 'builtin:backup', 'reason': 'lower cost'})]))
            return httpx.Response(200, json=_completion_json('fake-primary', 'Next turn back on default.'))

        def backup_handler(_req):
            step['backup'] += 1
            return httpx.Response(200, json=_completion_json('fake-backup', 'Answered from selected backup.'))

        harness = FakeProviderHarness({'fake-primary': primary_handler, 'fake-backup': backup_handler})
        cfg, _, _, chat, _ = self._make_chat(harness, authorized=['builtin:backup'])

        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            reply1 = chat.send('Inspect models and pick backup for this turn')
        self.assertEqual(reply1, 'Answered from selected backup.')
        self.assertEqual([c['model'] for c in harness.calls], ['fake-primary', 'fake-primary', 'fake-backup'])
        # Long-term default in models.json is UNCHANGED!
        self.assertEqual(cfg.models.selected('peter'), 'builtin:primary')
        self.assertIsNone(getattr(chat.model_router.turn, 'override', None))

        # Next turn automatically uses the long-term default again.
        harness.calls.clear()
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            reply2 = chat.send('Next turn')
        self.assertEqual(reply2, 'Next turn back on default.')
        self.assertEqual([c['model'] for c in harness.calls], ['fake-primary'])

    def test_exhausted_paused_task_leaves_one_visible_failure_result(self):
        harness = FakeProviderHarness({})
        _, _, _, chat, _ = self._make_chat(harness, authorized=[])
        router = chat.paused_tasks
        router.save_paused_task(chat, role='peter', autonomy=False, request_id='exhausted-1',
                                goal='test', input_text='test', completed_results=[],
                                failure_reason='连续失败', failed_candidates=[{'id': 'builtin:primary', 'reason': 'timeout'}])
        self._advance(3600)
        with patch('veil.autonomy.long_tasks._can_auto_resume', return_value=False):
            self.assertIsNone(router.claim_due_paused_task(chat))
        action, payload = user_notices.claim_due_scheduled_work(chat)
        self.assertEqual(action, 'scheduled_notice')
        self.assertIn('自动续跑失败', str(payload))
        self.assertIn('没有完成', str(payload))
        self.assertEqual(payload.request_id, 'exhausted-1')
        self.assertIsNone(user_notices.claim_due_scheduled_work(chat))

    def test_lost_authorization_paused_task_leaves_one_visible_result(self):
        harness = FakeProviderHarness({})
        _, _, _, chat, _ = self._make_chat(harness, authorized=[])
        router = chat.paused_tasks
        router.save_paused_task(chat, role='peter', autonomy=False, request_id='revoked-1',
                                goal='test', input_text='test', completed_results=[],
                                failure_reason='暂时不可用', failed_candidates=[{'id': 'builtin:primary', 'reason': 'timeout'}])
        self._advance(3600)
        with patch.object(chat.model_router, '_candidates_for_role', return_value=[]):
            self.assertIsNone(router.claim_due_paused_task(chat))
        action, payload = user_notices.claim_due_scheduled_work(chat)
        self.assertEqual(action, 'scheduled_notice')
        self.assertIn('没有完成', str(payload))
        self.assertIn('授权', str(payload))
        self.assertEqual(payload.request_id, 'revoked-1')

    def test_user_stopped_paused_task_does_not_add_a_terminal_notice(self):
        harness = FakeProviderHarness({})
        _, _, _, chat, _ = self._make_chat(harness, authorized=[])
        router = chat.paused_tasks
        router.save_paused_task(chat, role='peter', autonomy=False, request_id='stopped-1',
                                goal='test', input_text='test', completed_results=[],
                                failure_reason='暂时不可用', failed_candidates=[{'id': 'builtin:primary', 'reason': 'timeout'}])
        self._advance(3600)
        chat.user_stop.set()
        self.assertIsNone(router.claim_due_paused_task(chat))
        self.assertIsNone(router.last_terminal_notice)
        self.assertIsNone(user_notices.claim_due_scheduled_work(chat))

    def test_corrupt_paused_task_state_is_reported_once(self):
        harness = FakeProviderHarness({})
        _, _, _, chat, _ = self._make_chat(harness, authorized=[])
        router = chat.model_router
        router.path.parent.mkdir(parents=True, exist_ok=True)
        router.path.write_text('{bad state', encoding='utf-8')
        action, payload = user_notices.claim_due_scheduled_work(chat)
        self.assertEqual(action, 'scheduled_notice')
        self.assertIn('模型切换记录无法读取', str(payload))
        self.assertIsNone(user_notices.claim_due_scheduled_work(chat))

    def test_all_failed_dispatch_logs_provider_error_once_per_attempt(self):
        harness = FakeProviderHarness({
            'fake-primary': lambda _r: httpx.Response(503, json={'error': {'message': 'temporarily down'}}),
        })
        _, store, _, chat, _ = self._make_chat(harness, authorized=[])
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            with self.assertRaises(RequestFailed):
                chat.send('Ping while down')
        errors = store.read('test/provider-errors.jsonl')
        self.assertEqual(len(harness.calls), 1)
        self.assertEqual(len(errors), 1)
        self.assertTrue(all(row.get('candidate_id') == 'builtin:primary' for row in errors))


    def test_deepseek_relay_system_notice_begins_a_new_protocol_turn(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        for model_id, expects_boundary in (('deepseek-flash', True), ('fake-primary', False)):
            with self.subTest(model_id=model_id):
                config.write_text(CHARACTER_TOML.replace('model = "fake-primary"',
                                                       f'model = "{model_id}"'), encoding='utf-8')
                harness = FakeProviderHarness({
                    model_id: lambda _: httpx.Response(200, json=_completion_json(model_id, 'Done.')),
                })
                _, _, _, chat, _ = self._make_chat(harness, authorized=[])
                marker = 'Background execution has completed.'
                with patch('openai.OpenAI', side_effect=harness.openai_factory):
                    chat.send('Start the job.')
                    chat.send(marker, system_event=True, persist_user=False)
                messages = harness.calls[-1]['messages']
                self.assertTrue(any(m['role'] == 'system' and marker in m['content'] for m in messages))
                self.assertEqual(messages[-1]['role'], 'user' if expects_boundary else 'system')
                if expects_boundary:
                    self.assertIn('not a user message', messages[-1]['content'])
                self.assertFalse(chat.host_turn.host_access())

    def test_foreground_deepseek_leaves_budget_for_active_work(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.replace('model = "fake-primary"', 'model = "deepseek-flash"')
                          .replace('https://primary.example.invalid/v1', 'https://api.deepseek.com/v1'),
                          encoding='utf-8')

        observed = []
        def reply(_request):
            observed.append(min(budget.headroom()))
            return httpx.Response(200, json=_completion_json('deepseek-flash', 'Done.'))

        harness = FakeProviderHarness({'deepseek-flash': reply})
        _, _, budget, chat, _ = self._make_chat(harness, authorized=[], daily=Decimal('0.05'))
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            chat.send('Work alone.')
            for slot in ('subagents', 'host_jobs'):
                setattr(chat.user_notices, slot, SimpleNamespace(active_context=lambda: 'Active job.'))
                try:
                    chat.send('How is the work going?')
                finally:
                    delattr(chat.user_notices, slot)
        normal, during_child, during_job = [call['max_tokens'] for call in harness.calls]
        self.assertGreater(normal, 128)
        self.assertTrue(all(128 < cap < normal for cap in (during_child, during_job)))
        self.assertLess(observed[0], Decimal('0.001'))
        self.assertGreater(min(observed[1:]), Decimal('0.01'))
        self.assertEqual(budget.totals()[2], Decimal(0))

    def test_foreground_deepseek_keeps_explicit_role_and_provider_caps_during_work(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        official = CHARACTER_TOML.replace('model = "fake-primary"', 'model = "deepseek-flash"').replace(
            'https://primary.example.invalid/v1', 'https://api.deepseek.com/v1')
        for source in ('role', 'provider'):
            with self.subTest(source=source):
                content = official if source == 'role' else official.replace(
                    '[providers.primary]', '[providers.primary]\nmax_output_tokens = 8192')
                config.write_text(content, encoding='utf-8')
                harness = FakeProviderHarness({'deepseek-flash': lambda _: httpx.Response(
                    200, json=_completion_json('deepseek-flash', 'Done.'))})
                cfg, _, _, chat, _ = self._make_chat(harness, authorized=[])
                cfg.models.save({'request_options': {'peter': {'max_tokens': 8192}} if source == 'role' else {}})
                chat.user_notices.subagents = SimpleNamespace(active_context=lambda: 'Active job.')
                with patch('openai.OpenAI', side_effect=harness.openai_factory):
                    self.assertEqual(chat.send('Check progress.'), 'Done.')
                self.assertEqual(harness.calls[0]['max_tokens'], 8192)

    def test_candidate_capabilities_compare_official_ported_and_relay_endpoints(self):
        from veil.core.facts import (
            DEFAULT_IMAGE_TOKENS, DEEPSEEK_IMAGE_TOKENS, disable_thinking_for_story,
            image_tokens_for_provider, is_deepseek_official, native_token_limits,
            requires_user_wake_after_system, thinking_enabled,
        )

        official = {'model': 'deepseek-flash', 'base_url': 'https://api.deepseek.com/v1', 'thinking': 'enabled'}
        ported = {'model': 'deepseek-flash', 'base_url': 'https://api.deepseek.com:8443/v1', 'thinking': 'disabled'}
        local_port = {'model': 'custom-think', 'base_url': 'http://127.0.0.1:8080/v1', 'thinking': 'enabled'}
        relay_thinking = {'model': 'custom-think', 'base_url': 'https://relay.example.invalid/v1', 'thinking': 'enabled'}
        relay_plain = {'model': 'deepseek-flash', 'base_url': 'https://relay.example.invalid/v1', 'thinking': 'disabled'}
        relay_override = {
            'model': 'custom-think',
            'base_url': 'https://relay.example.invalid/v1',
            'thinking': 'enabled',
            'image_tokens': 512,
            'story_thinking': 'disabled',
            'requires_user_wake': False,
        }

        # 1. Only official HTTPS default-port endpoint gets official DeepSeek defaults
        self.assertTrue(is_deepseek_official(official))
        self.assertEqual(native_token_limits(official), (393_216, 1_048_576))
        self.assertEqual(image_tokens_for_provider(official), DEEPSEEK_IMAGE_TOKENS)
        self.assertTrue(disable_thinking_for_story(official))

        for non_official in (ported, local_port, relay_thinking, relay_plain):
            with self.subTest(base_url=non_official['base_url']):
                self.assertFalse(is_deepseek_official(non_official))
                self.assertEqual(native_token_limits(non_official), (None, None))
                self.assertEqual(image_tokens_for_provider(non_official), DEFAULT_IMAGE_TOKENS)
                self.assertFalse(disable_thinking_for_story(non_official))

        # 2. Explicit candidate capability overrides work on relays/ports regardless of model name
        self.assertEqual(image_tokens_for_provider(relay_override), 512)
        self.assertTrue(disable_thinking_for_story(relay_override))
        self.assertFalse(requires_user_wake_after_system(relay_override))

        # 3. Thinking & user-wake follow declared candidate capability, not just model name
        self.assertTrue(thinking_enabled(relay_thinking))
        self.assertTrue(thinking_enabled(local_port))
        self.assertFalse(thinking_enabled(ported))
        self.assertFalse(thinking_enabled(relay_plain))
        self.assertTrue(requires_user_wake_after_system(official))
        self.assertTrue(requires_user_wake_after_system(relay_thinking))
        self.assertTrue(requires_user_wake_after_system(local_port))
        self.assertFalse(requires_user_wake_after_system(ported))
        self.assertFalse(requires_user_wake_after_system(relay_plain))

    def test_custom_thinking_model_on_relay_uses_capability_not_model_name(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(
            CHARACTER_TOML.replace(
                'model = "fake-primary"',
                'model = "custom-think"\nthinking = "enabled"\nreasoning_field = "reasoning"',
            ).replace('https://primary.example.invalid/v1', 'https://relay.example.invalid/v1'),
            encoding='utf-8',
        )

        def primary(request):
            if len(harness.calls) == 1:
                cut = _completion_json('custom-think', completion_tokens=128)
                cut['choices'][0]['finish_reason'] = 'length'
                cut['choices'][0]['message']['reasoning'] = 'internal reasoning on relay'
                return httpx.Response(200, json=cut)
            if len(harness.calls) == 2:
                self.assertIsNone(request['tools'])
                self.assertEqual(request['thinking'], {'type': 'disabled'})
                self.assertLessEqual(request['max_tokens'], 512)
                return httpx.Response(200, json=_completion_json('custom-think', 'Relay done.'))
            return httpx.Response(200, json=_completion_json('custom-think', 'Noted.'))

        harness = FakeProviderHarness({'custom-think': primary})
        _, _, _, chat, _ = self._make_chat(harness, authorized=[])
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Check relay work.', autonomy=True), 'Relay done.')
            # System notice after assistant also gets user wake boundary because thinking=enabled
            chat.send('Background task finished.', system_event=True, persist_user=False)
        self.assertEqual(len(harness.calls), 3)
        self.assertEqual(harness.calls[-1]['messages'][-1]['role'], 'user')
        self.assertIn('not a user message', harness.calls[-1]['messages'][-1]['content'])

    def test_official_openai_request_never_gets_the_relay_thinking_field(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.replace(
            'model = "fake-primary"',
            'model = "fake-primary"\nthinking = "enabled"',
        ).replace('https://primary.example.invalid/v1', 'https://api.openai.com/v1'), encoding='utf-8')
        harness = FakeProviderHarness({
            'fake-primary': lambda _request: httpx.Response(200, json=_completion_json('fake-primary', 'Ack.')),
        })
        cfg, _, _, chat, _ = self._make_chat(harness, authorized=[])
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            self.assertEqual(chat.send('Fictional autonomy request.', autonomy=True), 'Ack.')
            # A caller may also explicitly disable thinking, bypassing the autonomous output fitter.
            _, model = make_model(self.root, cfg)
            model([{'role': 'user', 'content': 'Synthetic fixture.'}], thinking='disabled',
                  _provider={**cfg.provider, '_request_options': {
                      'extra_body': {'thinking': {'type': 'enabled'}, 'seed': 19},
                  }})
        self.assertEqual(len(harness.calls), 2)
        self.assertTrue(all(call['thinking'] is None for call in harness.calls))
        self.assertTrue(all(call['url'].startswith('https://api.openai.com/') for call in harness.calls))

    def test_official_deepseek_json_rejection_settles_zero_without_failover(self):
        config = self.root / 'characters' / 'test' / 'character.toml'
        config.write_text(CHARACTER_TOML.replace('https://primary.example.invalid/v1', 'https://api.deepseek.com/v1'),
                          encoding='utf-8')
        bad = {'error': {'message': 'Failed to deserialize the JSON body into the target type: fixture block',
                         'type': 'invalid_request_error', 'code': 'invalid_request_error'}}
        harness = FakeProviderHarness({
            'fake-primary': lambda _request: httpx.Response(422, json=bad),
            'fake-backup': lambda _request: httpx.Response(200, json=_completion_json('fake-backup', 'Not used')),
        })
        _, store, budget, chat, _ = self._make_chat(harness)
        with patch('openai.OpenAI', side_effect=harness.openai_factory):
            with self.assertRaises(RequestFailed):
                chat.send('Fictional malformed request')
        self.assertEqual(len(harness.calls), 1)
        settlements = [row for row in store.read('costs.jsonl')
                       if row.get('accounting') == 'provider-rejected-payload']
        self.assertEqual(len(settlements), 1)
        self.assertEqual(Decimal(settlements[0]['amount']), Decimal(0))
        self.assertEqual(settlements[0]['released_amount'], settlements[0]['reserved_amount'])
        self.assertTrue(any(row['type'] == 'dispatch' and row['id'] == settlements[0]['id']
                            for row in store.read('costs.jsonl')))

    def test_notice_wake_boundary_is_chosen_for_actual_route(self):
        from veil.core.model_routing import ModelRouter

        router = ModelRouter.__new__(ModelRouter)
        router.turn = SimpleNamespace()
        notice = {'role': 'system', 'content': 'Synthetic notice'}
        wake = {'role': 'user', 'content': 'Synthetic wake marker'}
        real_user = {'role': 'user', 'content': 'Real user message'}
        router.turn.system_notice_boundary = (notice, wake)
        chat = SimpleNamespace(cfg=SimpleNamespace(provider={'requires_user_wake': False}))
        primary = {'is_default': True}
        fallback = {'is_default': False, 'provider': {'requires_user_wake': True}}
        self.assertEqual(router._candidate_messages(chat, fallback, [notice]), [notice, wake])
        self.assertEqual(router._candidate_messages(chat, primary, [notice, wake]), [notice])
        self.assertEqual(router._candidate_messages(chat, fallback, [notice, real_user]), [notice, real_user])

    def test_saved_model_settings_drive_official_ported_and_relay_outbound_requests(self):
        from types import SimpleNamespace

        from veil.brain.event_memory import EventMemory
        from veil.core.facts import native_token_limits

        cfg = load_character(self.root, 'test')
        saved = cfg.models.save({
            'endpoints': [
                {'name': 'DeepSeek Official', 'base_url': 'https://api.deepseek.com/v1', 'key': 'fixture-official'},
                {'name': 'DeepSeek Ported', 'base_url': 'https://api.deepseek.com:8443/v1', 'key': 'fixture-ported'},
                {'name': 'Custom Relay', 'base_url': 'https://relay.example.invalid/v1', 'key': 'fixture-relay'},
            ],
            'models': [],
            'limits': {'daily_cny': '30', 'monthly_cny': '600'},
        })
        ep_by_name = {item['name']: item['id'] for item in saved['endpoints']}
        saved = cfg.models.save({
            'endpoints': [
                {'id': ep_by_name['DeepSeek Official'], 'name': 'DeepSeek Official',
                 'base_url': 'https://api.deepseek.com/v1'},
                {'id': ep_by_name['DeepSeek Ported'], 'name': 'DeepSeek Ported',
                 'base_url': 'https://api.deepseek.com:8443/v1'},
                {'id': ep_by_name['Custom Relay'], 'name': 'Custom Relay',
                 'base_url': 'https://relay.example.invalid/v1'},
            ],
            'models': [
                {'endpoint': ep_by_name['DeepSeek Official'], 'model': 'deepseek-flash', 'label': 'Official DS',
                 'thinking': True, 'billing': 'tokens',
                 'input_cny_per_million': '2', 'cached_input_cny_per_million': '0.5', 'output_cny_per_million': '8'},
                {'endpoint': ep_by_name['DeepSeek Ported'], 'model': 'deepseek-flash', 'label': 'Ported DS',
                 'thinking': False, 'billing': 'tokens',
                 'input_cny_per_million': '2', 'cached_input_cny_per_million': '0.5', 'output_cny_per_million': '8'},
                {'endpoint': ep_by_name['Custom Relay'], 'model': 'relay-think', 'label': 'Relay Think',
                 'thinking': True, 'billing': 'tokens',
                 'requires_user_wake': False, 'story_thinking': 'disabled',
                 'input_cny_per_million': '2', 'cached_input_cny_per_million': '0.5', 'output_cny_per_million': '8'},
            ],
            'limits': {'daily_cny': '30', 'monthly_cny': '600'},
        })
        model_by_label = {item['label']: item['id'] for item in saved['models'] if not item.get('builtin')}

        cases = [
            ('Official DS', 'https://api.deepseek.com/v1/chat/completions', 'Bearer fixture-official',
             None, True, (393_216, 1_048_576)),
            ('Ported DS', 'https://api.deepseek.com:8443/v1/chat/completions', 'Bearer fixture-ported',
             {'type': 'disabled'}, False, (None, None)),
            ('Relay Think', 'https://relay.example.invalid/v1/chat/completions', 'Bearer fixture-relay',
             None, False, (None, None)),
        ]
        for label, expected_url, expected_auth, expected_thinking, expect_wake, expected_limits in cases:
            with self.subTest(label=label):
                cfg.models.use('peter', model_by_label[label])
                reloaded = load_character(self.root, 'test')
                self.assertEqual(native_token_limits(reloaded.provider), expected_limits)
                harness = FakeProviderHarness({
                    'deepseek-flash': lambda _: httpx.Response(200, json=_completion_json('deepseek-flash', 'OK.')),
                    'relay-think': lambda _: httpx.Response(200, json=_completion_json('relay-think', 'OK.')),
                })
                store = Store(self.root / 'data')
                budget = Budget(store, *reloaded.models.limits())
                with patch('openai.OpenAI', side_effect=harness.openai_factory):
                    clients, call = make_model(self.root, reloaded)
                    self.addCleanup(clients.close)
                    chat = Chat(reloaded, store, budget, call)
                    self.assertEqual(chat.send(f'Hello {label}.'), 'OK.')
                    chat.send('Background task finished.', system_event=True, persist_user=False)
                    if label == 'Relay Think':
                        model = next(m for m in reloaded.models.public()['models'] if m['label'] == label)
                        self.assertIs(model['requires_user_wake'], False)
                        self.assertEqual(model['story_thinking'], 'disabled')
                        events = EventMemory(SimpleNamespace(cfg=reloaded, store=store), model=call, budget=budget)
                        events._event_model([{'role': 'user', 'content': 'Synthesize this event.'}],
                                            'event-story', 512)
                first, second, *story = harness.calls
                if label == 'Relay Think':
                    self.assertEqual(len(story), 1)
                    self.assertEqual(story[0]['url'], expected_url)
                    self.assertEqual(story[0]['thinking'], {'type': 'disabled'})
                else:
                    self.assertEqual(story, [])
                self.assertEqual(first['url'], expected_url)
                self.assertEqual(first['auth'], expected_auth)
                self.assertEqual(first['thinking'], expected_thinking)
                if expect_wake:
                    self.assertEqual(second['messages'][-1]['role'], 'user')
                    self.assertIn('not a user message', second['messages'][-1]['content'])
                else:
                    self.assertEqual(second['messages'][-1]['role'], 'system')

if __name__ == '__main__':
    unittest.main()
