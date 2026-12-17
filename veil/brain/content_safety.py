"""Shared credential detection and redaction for logs and memory."""
import json
import re


SECRET = re.compile(r'\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|Bearer\s+\S+|'
                    r'(?:api[_ -]?key|password|access[_ -]?token|密码|密钥)\s*[:=：]\s*\S+)', re.I)

SENSITIVE_ACTIVITY_VALUE = re.compile(
    r'(?i)(api[_ -]?key|password|passwd|secret|access[_ -]?token|authorization|bearer|密码|密钥)'
    r'(\s*[=:：]\s*(?:bearer\s+)?|(?<=\bbearer)\s+)'
    r'[^\s,;]{4,}')
NATURAL_API_KEY_VALUE = re.compile(
    r'(?i)(api[_ -]?key)(\s+is\s+)(?:bearer\s+)?[^\s,;]{4,}'
    r'(?:\s+(?!password\b|passwd\b|secret\b|access[_ -]?token\b|authorization\b|'
    r'bearer\b|api[_ -]?key\b)[^\s,;]{4,})*')
OPAQUE_ACTIVITY_TOKEN = re.compile(r'\b(?:sk|gh[pousr]|github_pat|xox[baprs])[-_][A-Za-z0-9_-]{12,}\b')


def _sensitive_activity_key(key):
    normalized = re.sub(r'[^a-z0-9]', '', str(key).casefold())
    return (key in ('密码', '密钥') or
            normalized in {'apikey', 'password', 'passwd', 'secret', 'accesstoken',
                           'refreshtoken', 'authorization', 'bearer'} or
            normalized.endswith(('secret', 'password', 'passwd', 'token')))


def _redact_activity_value(value):
    if isinstance(value, dict):
        return {key: ('[已隐藏]' if _sensitive_activity_key(key)
                      else _redact_activity_value(item)) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_activity_value(item) for item in value]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return value
        if isinstance(parsed, (dict, list)):
            return json.dumps(_redact_activity_value(parsed), ensure_ascii=False)
    return value


# Evidence may contain prefixed or truncated JSON that json.loads cannot parse.
_JSON_FIELD = re.compile(r'("([^"\\]+)"\s*:\s*)("(?:[^"\\]|\\.)*(?:"|$)|[^",\s{}\[\]]+)')


def _mask_field(match):
    if _sensitive_activity_key(match[2]):
        return match[1] + '"[已隐藏]"'
    return match[0]


def safe_tool_activity_detail(value, limit=2000):
    """Keep useful local tool results without persisting common credential forms."""
    value = _redact_activity_value(value)
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = _JSON_FIELD.sub(_mask_field, text)
    text = NATURAL_API_KEY_VALUE.sub(lambda match: match.group(1) + match.group(2) + '[已隐藏]', text)
    text = SENSITIVE_ACTIVITY_VALUE.sub(lambda match: match.group(1) + match.group(2) + '[已隐藏]', text)
    text = OPAQUE_ACTIVITY_TOKEN.sub('[已隐藏的凭据]', text)
    return text if limit is None or len(text) <= limit else text[:limit] + '\n…（详情已截断）'


def contains_secret(*values):
    """Use the shared activity matcher without its truncation or redaction."""
    def matches(value):
        if isinstance(value, dict):
            return any(_sensitive_activity_key(k) or matches(k) or matches(v)
                       for k, v in value.items())
        if isinstance(value, (list, tuple)):
            return any(matches(v) for v in value)
        if not isinstance(value, str):
            return False
        if any(pattern.search(value) for pattern in (
                SECRET, SENSITIVE_ACTIVITY_VALUE, NATURAL_API_KEY_VALUE, OPAQUE_ACTIVITY_TOKEN)):
            return True
        if value.lstrip().startswith(('{', '[')):
            try:
                return matches(json.loads(value))
            except ValueError:
                pass
        return False

    return any(matches(value) for value in values)


def redact_event_evidence_text(text):
    return safe_tool_activity_detail(text, limit=None) if text else ''
