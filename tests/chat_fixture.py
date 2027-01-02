"""Offline chat fixtures. Every character lives under the supplied test root."""
import base64
import copy
import json
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.core.character_config import load_character
from veil.core.model_client import _ModelMessage
from veil.core.model_settings import PLAN_PROTOCOL, PLAN_URL
from veil.system.ledger_recovery import Store

TINY_PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC')
TINY_GIF = base64.b64decode('R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7')
RELAY = {'endpoints': [{'name': 'relay', 'base_url': 'https://relay.invalid/v1/', 'key': 'sk-fake-relay-1234'}],
         'models': [], 'limits': {'daily_cny': '30', 'monthly_cny': '600'}}


def completion_json(model, content='', tool_calls=None, prompt_tokens=100, completion_tokens=20):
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


def save_role_options(settings, role, values):
    previous = settings.public()['request_options'].get(role, {})
    return settings.save({'role_options': {'role': role, 'model': settings.primary_id(role),
                                           'previous': previous, 'values': values}})


def save_fallbacks(settings, ids):
    for mid in settings.public()['authorized_models']:
        if mid not in ids:
            settings.save({'fallback': {'id': mid, 'enabled': False}})
    for mid in ids:
        settings.save({'fallback': {'id': mid, 'enabled': True}})


def subscription_routes(settings):
    endpoints = settings.save({'builtin_overrides': {'fake': {'billing': 'subscription'}}, 'endpoints': [
        {'name': 'gift', 'base_url': 'https://api.deepseek.com/v1', 'key': 'fake'},
        {'name': 'plan', 'base_url': PLAN_URL, 'auth': PLAN_PROTOCOL}], 'models': []})['endpoints']
    models = [{'endpoint': ep['id'], 'model': ep['name'], 'billing': 'subscription', 'max_input_tokens': 20000}
              for ep in endpoints]
    view = settings.save({'endpoints': endpoints, 'models': models})
    custom = {m['model']: m['id'] for m in view['models'] if not m['builtin']}
    return {'builtin': 'builtin:fake', 'gift': custom['gift'], 'plan': custom['plan']}


def set_cash_limit(budget, character, exhausted, categories=(None,)):
    if exhausted:
        budget.daily = budget.monthly = budget.autonomy_daily = budget.glance_daily = Decimal(10)
        for category in categories:
            held = budget.reserve_amount(character, 'earlier-paid', Decimal(1), 'fixture', category=category)
            budget.settle_estimate(held)
    cap = Decimal(1 if exhausted else 0)
    budget.daily = budget.monthly = budget.autonomy_daily = budget.glance_daily = cap
    return cap


@contextmanager
def unused_cash_grant(test, budget, role):
    before, released = budget.totals(), Mock()
    with budget.granted(Decimal(1), claim_id='fixture-' + role, release_unused=released):
        yield
    test.assertEqual(budget.totals(), before)
    released.assert_called_once()
    test.assertTrue(all('grant_claim' not in row for row in budget.store.read('costs.jsonl')))


def write_character(root, *, role='test', input_tokens=6000, output_tokens=50, character='', config='',
                    persona='Fictional test persona', name=None, model='fake-model', api_key_env='FAKE_KEY'):
    folder = root / 'characters' / role
    folder.mkdir(parents=True, exist_ok=True)
    (root / 'persona').mkdir(exist_ok=True)
    (root / 'persona' / f'{role}.md').write_text(persona, encoding='utf-8')
    (folder / 'character.toml').write_text(f'''name = "{name or role.title()}"
provider = "fake"
persona = "persona/{role}.md"
max_output_tokens = {output_tokens}
{character}
[providers.fake]
model = "{model}"
base_url = "https://example.invalid/v1"
api_key_env = "{api_key_env}"
max_input_tokens = {input_tokens}
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
{config}
''', encoding='utf-8')
    return load_character(root, role)


write_chat_character = partial(
    write_character, character='user_name = "Lan"\nhistory_rounds = 20', model='fake', api_key_env='FAKE',
)


def provider_toml(name, model, host, key, rates, *, label=None, images=False, tokens=16000):
    prompt, cached, output = rates
    return f'''
[providers.{name}]
model = "{model}"
base_url = "https://{host}/v1"
api_key_env = "{key}"
max_input_tokens = {tokens}
input_cny_per_million = "{prompt}"
cached_input_cny_per_million = "{cached}"
output_cny_per_million = "{output}"
''' + (f'label = "{label}"\n' if label else '') + ('input_modalities = ["text", "image"]\n' if images else '')


class ModelCase(unittest.TestCase):
    persona = 'Fictional test persona'
    toml = '''name = "Test"
provider = "fake"
persona = "persona/test.md"
history_rounds = 20
max_output_tokens = 50
'''
    fake = provider_toml('fake', 'fake-model', 'example.invalid', 'FAKE_KEY', (2, 1, 8), tokens=6000)
    other = provider_toml('other', 'other-model', 'other.invalid', 'OTHER_KEY', (4, 1, 16), tokens=6000)
    character_toml = toml + fake + other
    keys = 'FAKE_KEY=fake\n'

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.character = self.root / 'characters/test/character.toml'
        self.character.parent.mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona/test.md').write_text(self.persona, encoding='utf-8')
        self.character.write_text(self.character_toml, encoding='utf-8')
        self.env = self.root / '.env'
        self.env.write_text(self.keys, encoding='utf-8')
        self.store = Store(self.root / 'data')

    def load(self):
        return load_character(self.root, 'test')

    def capture(self, cfg):
        import httpx

        from veil.core.veil_agent import Budget, Chat, make_model

        requests = []

        def transport(request):
            requests.append(request)
            body = json.loads(request.content)
            reply = '{"action":"none"}' if 'response_format' in body else 'Fixture reply.'
            return httpx.Response(200, json=completion_json(body['model'], reply))

        self.enterContext(patch('veil.core.model_client.connection_pool',
                                return_value=httpx.Client(transport=httpx.MockTransport(transport))))
        clients, model = make_model(self.root, cfg)
        self.enterContext(clients)
        return Chat(cfg, self.store, Budget(self.store), model), requests

    def hub(self, chat=None):
        from veil.core.veil_agent import ActivityState, Budget, Chat
        from veil.server.web_agent import Hub

        chat = chat or Chat(self.load(), self.store, Budget(self.store), Mock())
        folder = chat.store.root / 'test'
        hub = Hub('Test', ActivityState(folder / 'resident-state.json'), media_root=folder / 'media')
        hub.chat = chat
        return hub


class ChatTestCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = write_chat_character(self.root, persona='test persona')
        self.cfg = replace(cfg, tools={'enabled': True, 'max_steps': 20})
        self.store = Store(self.root / 'data')


def _model_script(*replies, usage=(10, 2, 0)):
    sent = []
    remaining = iter(replies)

    def respond(messages, **kwargs):
        # The real tool loop mutates earlier message lists; keep each model request as it was sent.
        sent.append((copy.deepcopy(messages), copy.deepcopy(kwargs.get('tools'))))
        reply = next(remaining)
        if isinstance(reply, Exception):
            raise reply
        return reply, *usage

    return respond, sent


def _call(name, args, call_id='c1'):
    return SimpleNamespace(id=call_id, type='function',
                           function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def tool_response(calls, content=None):
    return _ModelMessage(content=content, tool_calls=list(calls), reasoning_content='')


def _tool_message(*calls):
    return tool_response(_call(name, args, cid) for cid, name, args in calls)


def _text_message(text):
    return _ModelMessage(content=text, tool_calls=None, reasoning_content='')


def record_fixture(memory, fields):
    """Exercise the current event writer, not the retired standalone hold path."""
    from veil.brain.memory_agent import record_memory
    return record_memory(memory, fields, events=memory.event_memory())
