"""Optional display-only translation, outside chat history and model context."""
from concurrent.futures import Future, TimeoutError
from functools import lru_cache
import http.client
import json
import re
from threading import BoundedSemaphore, Lock
from unicodedata import normalize

from dotenv import dotenv_values

from veil import prompts
from veil.core.runtime_env import env_file
from veil.system.ledger_recovery import is_unverified

_SLOT, _LOCK, _ACTIVE = BoundedSemaphore(3), Lock(), {}
MAX_BUBBLE_CHARS = 3000
_MODEL = 'tencent/Hunyuan-MT-7B'
_LITERAL = re.compile(
    r'\x60{3}[\s\S]*?(?:\x60{3}|$)|\x60[^\x60\n]+\x60|'
    r'https?://[^\s<>\x60\u3000-\u303f\uff00-\uffef]*[^\s<>\x60\u3000-\u303f\uff00-\uffef.,!?;:)]')


class _TranslationError(Exception):
    def __init__(self, status, body):
        self.status, self.body = status, body


def eligible(text):
    if not isinstance(text, str):
        return False
    prose = normalize('NFKC', _LITERAL.sub(' ', text))
    return bool(re.search(r'[A-Za-z]{2,}' if re.search(r'[㐀-鿿]', prose) else r'[A-Za-z]', prose))


def _normalized_input(text):
    parts, cursor = [], 0
    for match in _LITERAL.finditer(text):
        parts.extend((normalize('NFKC', text[cursor:match.start()]), match[0]))
        cursor = match.end()
    return ''.join([*parts, normalize('NFKC', text[cursor:])])


@lru_cache(maxsize=256)
def _translate(text, key, data_root):
    if is_unverified(data_root):
        raise _TranslationError(429, {'code': 'translation_budget_blocked', 'error': 'translation budget blocked'})
    body = json.dumps({'model': _MODEL, 'temperature': 0.1, 'max_tokens': 2500, 'messages': [
        {'role': 'user', 'content': prompts.text('chat.bubble_translation') + '\n\n' + _normalized_input(text)}]})
    conn = http.client.HTTPSConnection('api.siliconflow.cn', timeout=7)
    try:
        conn.request('POST', '/v1/chat/completions', body, {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
        resp = conn.getresponse()
        if resp.status == 429:
            raise _TranslationError(429, {'code': 'translation_busy'})
        if resp.status in (401, 402, 403):
            raise _TranslationError(resp.status, {'code': 'translation_provider_refused', 'status': resp.status})
        if resp.status != 200:
            raise OSError('Translation provider unavailable')
        choice = json.loads(resp.read(160_000))['choices'][0]
        output = choice['message']['content']
        if (choice.get('finish_reason') == 'length' or not isinstance(output, str)
                or not re.search(r'[\u3400-\u9fff]', output) or any(lit not in output for lit in _LITERAL.findall(text))):
            raise ValueError('Invalid translation')
        return output.strip()
    finally:
        conn.close()


def translate_bubble(text, config_root, data_root):
    if not eligible(text):
        return 200, {'translation': ''}
    if len(text) > MAX_BUBBLE_CHARS:
        return 413, {'code': 'translation_too_long'}
    key = (dotenv_values(env_file(config_root), interpolate=False, encoding='utf-8-sig').get('VEIL_TRANSLATION_SILICONFLOW_KEY') or '').strip()
    if not key:
        return 503, {'code': 'translation_not_configured', 'error': 'translation not configured'}
    args = (text, key, data_root)
    with _LOCK:
        if (pending := _ACTIVE.get(args)) is None:
            _ACTIVE[args] = Future()
    if pending is not None:
        try:
            return pending.result(timeout=11)
        except TimeoutError:
            return 429, {'code': 'translation_busy'}
    try:
        result = _translate_response(args)
        _ACTIVE[args].set_result(result)
        return result
    finally:
        with _LOCK:
            unfinished = _ACTIVE.pop(args)
        if not unfinished.done():
            unfinished.set_result((502, {'code': 'translation_unavailable'}))


def _translate_response(args):
    if not _SLOT.acquire(timeout=2):
        return 429, {'code': 'translation_busy'}
    try:
        return 200, {'translation': _translate(*args)}
    except _TranslationError as exc:
        return exc.status, exc.body
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, IndexError):
        return 502, {'code': 'translation_unavailable'}
    finally:
        _SLOT.release()
