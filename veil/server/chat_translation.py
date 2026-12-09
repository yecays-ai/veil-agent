"""Optional display-only translation, outside chat history and model context."""

import http.client
import json
import re
from collections import deque
from concurrent.futures import Future, TimeoutError
from functools import lru_cache
from pathlib import Path
from threading import BoundedSemaphore, Lock
from time import monotonic
from urllib.request import Request, urlopen

from dotenv import dotenv_values

from veil import prompts
from veil.core.agent_types import UserError

_SLOT = BoundedSemaphore(3)
_LOCK = Lock()
_ACTIVE = {}
_CALLS = deque()
_HOURLY_LIMIT = 120
_MODEL = "tencent/Hunyuan-MT-7B"
_PRICE_URL = "https://www.siliconflow.cn/pricing"
_PRICE_FRESHNESS = 300
_PRICE_ROW = re.compile(
    r'"pricing":(\[[^\[\]]{1,1024}\]),"subType":"chat",'
    r'[^{}]{0,512},"modelInfo":\[[^\[\]]{0,2048}\],'
    r'"modelName":"' + re.escape(_MODEL) + '"'
)


class TranslationLimit(Exception):
    """Stop automatic requests when the process-wide hourly limit is used."""


class TranslationBudgetBlocked(Exception):
    """An upstream translation is not currently authorized to spend anything."""


def _has_zero_price(page):
    # The official page embeds exact prompt and completion rates; never infer rates from labels.
    rows = _PRICE_ROW.findall(page.replace(r'\"', '"'))
    if len(rows) != 1:
        return False
    rates = json.loads(rows[0])
    return (len(rates) == 2
            and {row["specification"] for row in rates} == {"prompt", "completion"}
            and all(row["unitOfGood"] == "/ M Tokens" and row["price"] == "0" for row in rates))


@lru_cache(maxsize=1)
def _price_allows_translation(_window):
    try:
        request = Request(_PRICE_URL, headers={"Cache-Control": "no-cache"})
        with urlopen(request, timeout=3) as response:
            return _has_zero_price(response.read(1_000_000).decode("utf-8"))
    except (OSError, ValueError, TypeError, KeyError):
        return False


def eligible(text):
    if not isinstance(text, str) or len(text) > 3000 or re.search(r"https?://|\x60{3}", text):
        return False
    prose = re.sub(r"\x60[^\x60\n]+\x60", " ", text)
    if "\x60" in prose:
        return False
    if re.search(r"[\u3400-\u9fff]", prose):
        return bool(re.search(r"[A-Za-z]{2,}", prose))
    return bool(re.search(r"[A-Za-z]", prose))


@lru_cache(maxsize=256)
def _translate(text, key, budget, character):
    with _LOCK:
        now = monotonic()
        while _CALLS and now - _CALLS[0] >= 3600:
            _CALLS.popleft()
        if len(_CALLS) >= _HOURLY_LIMIT:
            raise TranslationLimit
        if not _price_allows_translation(int(now // _PRICE_FRESHNESS)):
            raise TranslationBudgetBlocked
        try:
            reservation = budget.reserve_amount(character, _MODEL, 0, "bubble-translation")
        except (UserError, OSError) as exc:
            raise TranslationBudgetBlocked from exc
        _CALLS.append(now)
    body = json.dumps({
        "model": _MODEL,
        "messages": [{"role": "user", "content":
                      prompts.text("chat.bubble_translation") + "\n\n" + text}],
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
        if response.status != 200:
            raise OSError("Translation provider unavailable")
        payload = json.loads(response.read(160_000))
        choice = payload["choices"][0]
        output = choice["message"]["content"]
        if (choice.get("finish_reason") == "length" or not isinstance(output, str)
                or not re.search(r"[\u3400-\u9fff]", output)):
            raise ValueError("Invalid translation")
        return output.strip()
    finally:
        try:
            connection.close()
        finally:
            budget.settle_estimate(reservation, accounting="bubble-translation", settled_amount=0)


def translate_bubble(text, config_root, budget, character):
    if not eligible(text):
        return 200, {"translation": ""}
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
            return 429, {"error": "translation busy"}
    try:
        result = _translate_response(args)
        _ACTIVE[args].set_result(result)
        return result
    finally:
        with _LOCK:
            unfinished = _ACTIVE.pop(args)
        if not unfinished.done():
            unfinished.set_result((502, {"error": "translation unavailable"}))


def _translate_response(args):
    if not _SLOT.acquire(timeout=2):
        return 429, {"error": "translation busy"}
    try:
        return 200, {"translation": _translate(*args)}
    except TranslationBudgetBlocked:
        return 429, {"code": "translation_budget_blocked", "error": "translation budget blocked"}
    except TranslationLimit:
        return 429, {"code": "translation_limit", "error": "hourly translation limit reached"}
    except (UserError, OSError, http.client.HTTPException, ValueError, TypeError, KeyError, IndexError):
        return 502, {"error": "translation unavailable"}
    finally:
        _SLOT.release()
