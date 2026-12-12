"""Shared credential detection and redaction for logs and memory."""
import json
import re


SENSITIVE_ACTIVITY_VALUE = re.compile(
    r'(?i)(api[_ -]?key|password|passwd|secret|access[_ -]?token|authorization|bearer)'
    r'(\s*[=:]\s*(?:bearer\s+)?|(?<=\bbearer)\s+)'
    r'[^\s,;]{4,}')
NATURAL_API_KEY_VALUE = re.compile(
    r'(?i)(api[_ -]?key)(\s+is\s+)(?:bearer\s+)?[^\s,;]{4,}'
    r'(?:\s+(?!password\b|passwd\b|secret\b|access[_ -]?token\b|authorization\b|'
    r'bearer\b|api[_ -]?key\b)[^\s,;]{4,})*')
OPAQUE_ACTIVITY_TOKEN = re.compile(r'\b(?:sk|ghp|github_pat|xox[baprs])[-_][A-Za-z0-9_-]{12,}\b')


def _sensitive_activity_key(key):
    normalized = re.sub(r'[^a-z0-9]', '', str(key).casefold())
    return (normalized in {'apikey', 'password', 'passwd', 'secret', 'accesstoken',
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


def safe_tool_activity_detail(value, limit=2000):
    """Keep useful local tool results without persisting common credential forms."""
    value = _redact_activity_value(value)
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = NATURAL_API_KEY_VALUE.sub(lambda match: match.group(1) + match.group(2) + '[已隐藏]', text)
    text = SENSITIVE_ACTIVITY_VALUE.sub(lambda match: match.group(1) + match.group(2) + '[已隐藏]', text)
    text = OPAQUE_ACTIVITY_TOKEN.sub('[已隐藏的凭据]', text)
    return text if len(text) <= limit else text[:limit] + '\n…（详情已截断）'


def contains_secret(*values):
    """Use the shared activity matcher without its truncation or redaction."""
    from veil.brain.experience_memory import SECRET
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


_SENSITIVE_KV = re.compile(
    r'(?i)(api[_ -]?key|password|passwd|secret|access[_ -]?token|authorization|bearer|密码|密钥)'
    r'(\s*[:=：]\s*(?:bearer\s+)?|(?<=\bbearer)\s+)'
    r'[^\s,;]{4,}')
_OPAQUE_SECRET = re.compile(
    r'\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,}|xox[baprs]-[A-Za-z0-9_-]{12,})\b')


def redact_event_evidence_text(text):
    """Mask API keys/tokens on model-visible evidence output boundaries without mutating chat logs."""
    if not text:
        return ''
    text = NATURAL_API_KEY_VALUE.sub(lambda m: m.group(1) + m.group(2) + '[已隐藏]', text)
    text = _SENSITIVE_KV.sub(lambda m: m.group(1) + m.group(2) + '[已隐藏]', text)
    return _OPAQUE_SECRET.sub('[已隐藏的凭据]', text)
