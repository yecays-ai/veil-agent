"""Offline chat fixtures. Every character lives under the supplied test root."""
import json
from types import SimpleNamespace

from veil.core.character_config import load_character


def write_character(root, *, role='test', input_tokens=6000, output_tokens=50, character='', config='',
                    persona='Fictional test persona', name=None, model='fake-model'):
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
api_key_env = "FAKE_KEY"
max_input_tokens = {input_tokens}
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
{config}
''', encoding='utf-8')
    return load_character(root, role)


def _tool_msg(calls, content=None):
    payload = {
        'role': 'assistant',
        'content': content,
        'tool_calls': [
            {'id': c.id, 'type': 'function', 'function': {'name': c.function.name, 'arguments': c.function.arguments}}
            for c in calls
        ],
    }
    return SimpleNamespace(
        content=content, tool_calls=list(calls), reasoning_content='',
        model_dump=lambda **kw: payload,
    )


def _text_msg(text):
    return SimpleNamespace(
        content=text, tool_calls=[], reasoning_content='',
        model_dump=lambda **kw: {'role': 'assistant', 'content': text},
    )


def _call(name, args, call_id='c1'):
    return SimpleNamespace(id=call_id, type='function',
                           function=SimpleNamespace(name=name, arguments=json.dumps(args)))
