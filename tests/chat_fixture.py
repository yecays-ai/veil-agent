"""Offline chat fixtures. Every character lives under the supplied test root."""
import base64
import copy
import json
import tempfile
import unittest
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from veil.core.character_config import load_character
from veil.core.model_client import _ModelMessage
from veil.system.ledger_recovery import Store

TINY_PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC')
TINY_GIF = base64.b64decode('R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7')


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
