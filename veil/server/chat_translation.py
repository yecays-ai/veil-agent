"""Optional display-only translation, outside chat history and model context."""

import http.client
import json
import re
from concurrent.futures import Future, TimeoutError
from functools import lru_cache
from pathlib import Path
from threading import BoundedSemaphore, Lock
from unicodedata import normalize

from dotenv import dotenv_values

from veil import prompts
from veil.core.agent_types import UserError

_SLOT = BoundedSemaphore(3)
_LOCK = Lock()
_ACTIVE = {}
_MAX_BUBBLE_CHARS = 3000
_LITERAL = re.compile(r"\x60{3}[\s\S]*?(?:\x60{3}|$)|\x60[^\x60\n]+\x60|https?://[^\s<>\x60\u3000-\u303f\uff00-\uffef]*[^\s<>\x60\u3000-\u303f\uff00-\uffef.,!?;:)]")
_MODEL = "tencent/Hunyuan-MT-7B"
class TranslationBusy(Exception):
    """The translation provider cannot take another request right now."""


class TranslationProviderRefused(Exception):
    """The provider rejected this account's request."""


class TranslationBudgetBlocked(Exception):
    """An upstream translation is not currently authorized to spend anything."""


def eligible(text):
    if not isinstance(text, str):
        return False
    prose = normalize("NFKC", _LITERAL.sub(" ", text))
    if re.search(r"[㐀-鿿]", prose):
        return bool(re.search(r"[A-Za-z]{2,}", prose))
    return bool(re.search(r"[A-Za-z]", prose))


def _normalized_input(text):
    # Real words in stylized fonts read like their ordinary Latin letters.
    parts = []
    cursor = 0
    for match in _LITERAL.finditer(text):
        parts.extend((normalize("NFKC", text[cursor:match.start()]), match[0]))
        cursor = match.end()
    parts.append(normalize("NFKC", text[cursor:]))
    return "".join(parts)


@lru_cache(maxsize=256)
def _translate(text, key, budget, character):
    try:
        reservation = budget.reserve_amount(character, _MODEL, 0, "bubble-translation")
    except (UserError, OSError) as exc:
        raise TranslationBudgetBlocked from exc
    source = _normalized_input(text)
    body = json.dumps({
        "model": _MODEL,
        "messages": [{"role": "user", "content":
                      prompts.text("chat.bubble_translation") + "\n\n" + source}],
        "temperature": 0.1,
        "max_tokens": 2500,
    })
    connection = http.client.HTTPSConnection("api.siliconflow.cn", timeout=7)
    try:
        budget.mark_dispatched(reservation[0])
        connection.request("POST", "/v1/chat/completions", body, {
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
        })
        response = connection.getresponse()
        if response.status == 429:
            raise TranslationBusy
        if response.status in (401, 402, 403):
            raise TranslationProviderRefused(response.status)
        if response.status != 200:
            raise OSError("Translation provider unavailable")
        payload = json.loads(response.read(160_000))
        choice = payload["choices"][0]
        output = choice["message"]["content"]
        if (choice.get("finish_reason") == "length" or not isinstance(output, str)
                or not re.search(r"[\u3400-\u9fff]", output)):
            raise ValueError("Invalid translation")
        if any(literal not in output for literal in _LITERAL.findall(text)):
            raise ValueError("Translation changed a protected link or code")
        return output.strip()
    finally:
        try:
            connection.close()
        finally:
            budget.settle_estimate(reservation, accounting="bubble-translation", settled_amount=0)


def translate_bubble(text, config_root, budget, character):
    if not eligible(text):
        return 200, {"translation": ""}
    if len(text) > _MAX_BUBBLE_CHARS:
        return 413, {"code": "translation_too_long"}
    values = dotenv_values(Path(config_root) / ".env", interpolate=False, encoding="utf-8-sig")
    key = (values.get("VEIL_TRANSLATION_SILICONFLOW_KEY") or "").strip()
    if not key:
        return 503, {"code": "translation_not_configured", "error": "translation not configured"}
    args = (text, key, budget, character)
    with _LOCK:
        pending = _ACTIVE.get(args)
        if pending is None:
            _ACTIVE[args] = Future()
    if pending is not None:
        try:
            return pending.result(timeout=11)
        except TimeoutError:
            return 429, {"code": "translation_busy"}
    try:
        result = _translate_response(args)
        _ACTIVE[args].set_result(result)
        return result
    finally:
        with _LOCK:
            unfinished = _ACTIVE.pop(args)
        if not unfinished.done():
            unfinished.set_result((502, {"code": "translation_unavailable"}))


def _translate_response(args):
    if not _SLOT.acquire(timeout=2):
        return 429, {"code": "translation_busy"}
    try:
        return 200, {"translation": _translate(*args)}
    except TranslationBudgetBlocked:
        return 429, {"code": "translation_budget_blocked", "error": "translation budget blocked"}
    except TranslationProviderRefused as exc:
        return exc.args[0], {"code": "translation_provider_refused", "status": exc.args[0]}
    except TranslationBusy:
        return 429, {"code": "translation_busy"}
    except (UserError, OSError, http.client.HTTPException, ValueError, TypeError, KeyError, IndexError):
        return 502, {"code": "translation_unavailable"}
    finally:
        _SLOT.release()
