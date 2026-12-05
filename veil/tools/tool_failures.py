"""Render a tool’s failure reason, redacted arguments and any known correction."""
import json
import re
import secrets

class ArgumentError(ValueError):
    """The tool arguments could not be parsed at all (a ValueError, as before)."""


class Refusal(str):
    """A refusal that keeps the tool's own reason and, when known, the fix."""

    def __new__(cls, reason, *, fix=None, received=None, detail=None):
        value = super().__new__(cls, reason)
        value.fix = fix
        value.received = received
        value.detail = detail
        return value


def refusal(reason, *, fix=None, received=None, detail=None):
    return Refusal(reason, fix=fix, received=received, detail=detail)


SECRET_KEYS = ('token', 'secret', 'passw', 'api_key', 'apikey', 'access_key',
               'private_key', 'authorization', 'cookie', 'credential', 'session_id',
               'client_secret', 'refresh_token', 'id_token')
# Values after a secret-looking key, quoted or not, including spaces and commas.
QUOTED_SECRET = re.compile(
    r'(?i)("?[a-z0-9_.\-]*(?:token|secret|passw(?:or)?d|api[_-]?key|access[_-]?key|'
    r'private[_-]?key|authorization|cookie|credential|session[_-]?id)[a-z0-9_.\-]*"?\s*[:=]\s*)"[^"]*"')
BARE_SECRET = re.compile(
    r'(?i)("?[a-z0-9_.\-]*(?:token|secret|passw(?:or)?d|api[_-]?key|access[_-]?key|'
    r'private[_-]?key|authorization|cookie|credential|session[_-]?id)[a-z0-9_.\-]*"?\s*[:=]\s*)'
    r'(?!\[已隐藏\])([^\s,}"\]]{4,})')
BEARER = re.compile(r'(?i)(bearer\s+)[^\s,;"\]]{8,}')
LONG_OPAQUE = re.compile(r'\b[A-Za-z0-9_\-+/=]{40,}\b')


def _secret_key(name):
    lowered = str(name).casefold()
    return any(marker in lowered for marker in SECRET_KEYS)


def _redact_value(value):
    """Structural pass: a secret-named key loses its whole value, spaces or not."""
    if isinstance(value, dict):
        return {key: ('[已隐藏]' if _secret_key(key) else _redact_value(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_value(item) for item in value]
    return value


def _redact_text(text):
    """Text pass for raw or malformed payloads the structure cannot parse."""
    text = QUOTED_SECRET.sub(lambda m: m.group(1) + '"[已隐藏]"', text)
    text = BARE_SECRET.sub(lambda m: m.group(1) + '[已隐藏]', text)
    text = BEARER.sub(lambda m: m.group(1) + '[已隐藏]', text)
    text = LONG_OPAQUE.sub('[已隐藏的凭据]', text)
    return text


def redact(value):
    """Strip credentials before arguments leave the program (ticket 415).

    Truncation is not redaction: a token, password or secret in the arguments must
    never reach the model or the activity ledger.  The structured pass runs first,
    so a secret-named key loses its whole value even when that value contains
    spaces, commas or quotes; the text pass covers raw/malformed payloads.
    """
    if value is None:
        return ''
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        parsed = None
    if parsed is not None:
        text = json.dumps(_redact_value(parsed), ensure_ascii=False, default=str)
    else:
        text = value if isinstance(value, str) else str(value)
    text = _redact_text(text)
    try:
        from veil.chat.chat_search import safe_tool_activity_detail
    except Exception:
        safe_tool_activity_detail = None
    if safe_tool_activity_detail is not None:
        try:
            text = safe_tool_activity_detail(text, limit=1000)
        except Exception:
            pass
    return text


def _short(value, limit=160):
    text = ' '.join(redact(value).split())
    return text if len(text) <= limit else text[:limit] + '…'


def finalize(result, state, detail=None):
    """Return ``(model text, ledger detail)`` for one finished tool call.

    A successful result is returned untouched.  For a failure the tool's own
    words always come first; the program only appends facts it has (the
    arguments received, and a correction only when the tool supplied one).
    """
    if state == '成功' or not isinstance(result, str):
        return result, detail
    fix = getattr(result, 'fix', None)
    received = getattr(result, 'received', None)
    text = str(result)
    if received is not None:
        text += '\n[program] arguments received: ' + _short(received)
    if fix:
        text += '\n[program] correction: ' + str(fix)
    ledger = (detail or str(result)).rstrip()
    if received is not None:
        ledger += '；收到参数：' + _short(received)
    if fix:
        ledger += '；怎么改：' + str(fix)
    return text, ledger


def internal_failure(tool, exc):
    """Return ``(model text, ledger detail, error id)`` for a program-internal failure.

    The exception text is deliberately not used: it can hold local paths, file
    contents or credentials.  Only the class name (a Python type name, never
    data) and a random id leave this function; the caller writes the traceback
    to the local-only ``tool-errors.jsonl``.
    """
    error_id = 'err-' + secrets.token_hex(4)
    kind = type(exc).__name__
    text = (f'The tool failed inside the program (error id {error_id}, {kind}). '
            'The outcome is unconfirmed; verify any side effect before retrying.')
    ledger = (f'工具内部故障（{error_id}，{kind}）；程序无法判断是否与参数有关，'
              '原始错误只保存在本机 tool-errors.jsonl')
    return text, ledger, error_id
