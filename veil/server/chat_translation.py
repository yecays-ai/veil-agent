"""Optional display-only translation, outside chat history and model context."""

import http.client
import json
import re
from collections import deque
from functools import lru_cache
from pathlib import Path
from threading import BoundedSemaphore
from time import monotonic

from dotenv import dotenv_values

from veil import prompts

_SLOT = BoundedSemaphore(1)
_CALLS = deque()
_HOURLY_LIMIT = 120


class TranslationLimit(Exception):
    """Stop automatic requests when the process-wide hourly limit is used."""


def eligible(text):
    return (isinstance(text, str) and len(text) <= 3000
            and bool(re.search(r"[a-zA-Z]", text))
            and not re.search(r"[\u3400-\u9fff]|https?://|\x60", text))


@lru_cache(maxsize=256)
def _translate(text, key):
    now = monotonic()
    while _CALLS and now - _CALLS[0] >= 3600:
        _CALLS.popleft()
    if len(_CALLS) >= _HOURLY_LIMIT:
        raise TranslationLimit
    _CALLS.append(now)
    body = json.dumps({
        "model": "tencent/Hunyuan-MT-7B",
        "messages": [{"role": "user", "content":
                      prompts.text("chat.bubble_translation") + "\n\n" + text}],
        "temperature": 0.1,
        "max_tokens": 2500,
    })
    connection = http.client.HTTPSConnection("api.siliconflow.cn", timeout=7)
    try:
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
        connection.close()


def translate_bubble(text, config_root):
    if not eligible(text):
        return 200, {"translation": ""}
    values = dotenv_values(Path(config_root) / ".env", interpolate=False, encoding="utf-8-sig")
    key = (values.get("VEIL_TRANSLATION_SILICONFLOW_KEY") or "").strip()
    if not key:
        return 503, {"code": "translation_not_configured", "error": "translation not configured"}
    if not _SLOT.acquire(timeout=2):
        return 429, {"error": "translation busy"}
    try:
        return 200, {"translation": _translate(text, key)}
    except TranslationLimit:
        return 429, {"code": "translation_limit", "error": "hourly translation limit reached"}
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, IndexError):
        return 502, {"error": "translation unavailable"}
    finally:
        _SLOT.release()
