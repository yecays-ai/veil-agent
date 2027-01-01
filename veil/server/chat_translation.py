"""Optional display-only translation, outside chat history and model context."""
import json
import re
from collections import OrderedDict
from concurrent.futures import Future, TimeoutError
from hashlib import sha256
from threading import BoundedSemaphore, Lock
from unicodedata import normalize

from httpx import RequestError, TimeoutException
from openai import APIError, APITimeoutError

from veil import prompts
from veil.core.agent_types import BudgetExceeded, UserError
from veil.core.model_client import ProviderHTTPError
from veil.core.model_settings import (
    PLAN_PROTOCOL,
    SettingsError,
    read_request_key,
    request_config,
)
from veil.system.ledger_recovery import is_unverified

_SLOT, _LOCK, _ACTIVE = BoundedSemaphore(3), Lock(), {}
MAX_BUBBLE_CHARS = 3000
_CACHE = OrderedDict()
_REQUEST_TIMEOUT = 25
_LITERAL = re.compile(
    r'\x60{3}[\s\S]*?(?:\x60{3}|$)|\x60[^\x60\n]+\x60|'
    r'https?://[^\s<>\x60\u3000-\u303f\uff00-\uffef]*[^\s<>\x60\u3000-\u303f\uff00-\uffef.,!?;:)]')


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


def _translate(text, chat, cfg):
    messages = [{'role': 'user', 'content': prompts.text('chat.bubble_translation') + '\n\n' + _normalized_input(text)}]
    output, _, _, _, finish = chat.budget.request_model(
        cfg, chat.model, messages, category='translation', accounting='translation', role='translation',
        detail=True, thinking='prefer_disabled', request_timeout=_REQUEST_TIMEOUT)
    if (finish != 'stop' or not isinstance(output, str)
            or not re.search(r'[\u3400-\u9fff]', output) or any(lit not in output for lit in _LITERAL.findall(text))):
        raise ValueError('Invalid translation')
    return output.strip()


def translate_bubble(text, chat, revision=None):
    if not eligible(text):
        return 200, {'translation': ''}
    if len(text) > MAX_BUBBLE_CHARS:
        return 413, {'code': 'translation_too_long'}
    models = chat.cfg.models if chat else None
    unconfigured = 503, {'code': 'translation_not_configured', 'error': '请先在模型设置 → 场景分配中选择翻译模型。'}
    if models is None:
        return unconfigured
    with models.lock:
        if revision is not None and revision != models.configuration_revision():
            return 409, {'code': 'translation_model_changed', 'error': '模型设置已更新，请稍后重试翻译。'}
        if not models.selected('translation'):
            return unconfigured
        try:
            cfg = request_config(chat.cfg, 'translation', 2500, ceiling=True, chat_limit=False)
            credential = None
            if cfg.provider.get('protocol') != PLAN_PROTOCOL:
                key = read_request_key(models.root, models, cfg.provider)
                if not key:
                    return 503, {'code': 'translation_not_configured', 'error': '翻译模型缺少 API Key。'}
                credential = sha256(key.encode()).digest()
        except (SettingsError, UserError) as exc:
            return 503, {'code': 'translation_not_configured', 'error': str(exc)}
        except OSError:
            return 503, {'code': 'translation_unavailable'}
    # Route and request parameters identify the result, not the chat model or raw API key.
    route = json.dumps({k: v for k, v in cfg.provider.items() if k != '_settings_revision'}, sort_keys=True, default=str)
    key = (chat.budget.store.root, cfg.id, route, credential, cfg.max_output_tokens, text)
    with _LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return 200, {'translation': _CACHE[key]}
        pending = _ACTIVE.get(key)
        if pending is None:
            _ACTIVE[key] = Future()
    if pending is not None:
        try:
            return pending.result(timeout=_REQUEST_TIMEOUT + 5)
        except TimeoutError:
            return 429, {'code': 'translation_busy'}
    result = 502, {'code': 'translation_unavailable', 'error': '翻译暂时不可用，请稍后重试。'}
    try:
        result = _translate_response(text, chat, cfg)
        return result
    finally:
        with _LOCK:
            if result[0] == 200:
                _CACHE[key] = result[1]['translation']
                if len(_CACHE) > 256:
                    _CACHE.popitem(last=False)
            _ACTIVE.pop(key).set_result(result)


def _translate_response(text, chat, cfg):
    if not _SLOT.acquire(timeout=2):
        return 429, {'code': 'translation_busy'}
    try:
        if is_unverified(chat.budget.store.root):
            return 429, {'code': 'translation_budget_blocked', 'error': '费用账本待核实，未发送翻译请求。'}
        return 200, {'translation': _translate(text, chat, cfg)}
    except BudgetExceeded as exc:
        return 429, {'code': 'translation_budget_blocked', 'error': str(exc)}
    except (TimeoutException, APITimeoutError):
        return 504, {'code': 'translation_timeout', 'error': '翻译请求超时，请稍后重试。'}
    except (APIError, ProviderHTTPError) as exc:
        status = getattr(exc, 'status_code', None)
        if status == 429:
            return 429, {'code': 'translation_busy', 'error': '翻译模型当前额度不足或请求过多，请稍后再试。'}
        if status in (401, 402, 403):
            reason = {401: '请检查登录或 API Key', 402: '请检查余额或用量额度', 403: '请检查模型访问权限'}[status]
            return status, {'code': 'translation_provider_refused', 'status': status, 'error': f'翻译服务拒绝请求，{reason}。'}
        return 502, {'code': 'translation_unavailable', 'error': '翻译服务暂时不可用，请稍后重试。'}
    except UserError as exc:
        return 503, {'code': 'translation_unavailable', 'error': str(exc)}
    except (RequestError, OSError, RuntimeError, ValueError, TypeError, KeyError, IndexError):
        return 502, {'code': 'translation_unavailable', 'error': '未能取得有效译文，请稍后重试。'}
    finally:
        _SLOT.release()
