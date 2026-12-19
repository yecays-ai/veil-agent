"""Leaf helpers shared by brain, chat, tools and autonomy: request size, stable hashes, recorded activity.

Only the standard library and veil.core.agent_types are imported here.
"""
import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from veil.core.agent_types import UserError


MESSAGE_FRAMING_BYTES = 16
DEFAULT_IMAGE_TOKENS = 4096
DEEPSEEK_IMAGE_TOKENS = 1024
AUTONOMY_HISTORY_LIMIT = 10
UNCONFIRMED_STATES = ('结果未确认', '结果未知', '结果不确定')


MIN_TOKEN_CALIBRATION_BYTES = 16_384
MIN_PLAUSIBLE_USAGE_RATIO = 0.05
MAX_PLAUSIBLE_USAGE_RATIO = 1.0


def conservative_token_ratio(observed_ratio):
    if not isinstance(observed_ratio, (int, float)) or not math.isfinite(observed_ratio) or observed_ratio <= 0:
        return 0.4
    return min(1.0, max(0.15, observed_ratio * 1.2))


def usage_status_for(prompt_tokens, sent_bytes, *, previous_tokens=None, previous_bytes=None):
    """Whether provider usage can calibrate the local input budget.

    A relay may report only uncached/new prompt tokens (seen as a continuation claiming ~2k prompt
    tokens for a 158KB request). Trusting that would make the context guard think a huge request is
    small, so impossible ratios and sudden halving at a stable size are marked unreliable.
    """
    if type(prompt_tokens) is not int or prompt_tokens <= 0:
        return 'missing'
    if type(sent_bytes) is not int or sent_bytes <= 0:
        return 'unreliable_ratio'
    # A small request cannot put the context guard near its limit; its usage is not used
    # for calibration (that already requires a much larger sample), so do not reject it.
    if sent_bytes < MIN_TOKEN_CALIBRATION_BYTES:
        return 'reported'
    ratio = prompt_tokens / sent_bytes
    if ratio < MIN_PLAUSIBLE_USAGE_RATIO or ratio > MAX_PLAUSIBLE_USAGE_RATIO:
        return 'unreliable_ratio'
    if (type(previous_tokens) is int and previous_tokens > 0
            and type(previous_bytes) is int and previous_bytes > 0
            and sent_bytes >= previous_bytes * 0.8
            and prompt_tokens < previous_tokens * 0.5):
        return 'unreliable_underreported'
    return 'reported'


def reportable_cache_tokens(tokens, prompt, usage_status):
    if (usage_status in ('missing', 'unreliable_ratio', 'unreliable_underreported')
            or type(prompt) is not int or type(tokens) is not int or not 0 <= tokens <= prompt):
        return None
    return tokens


@dataclass(frozen=True)
class CacheUsage:
    tokens: int | None
    status: str
    field: str | None = None
    reasoning_tokens: int | None = None
    creation_tokens: int | None = None


def _usage_path(value, path):
    for part in path.split('.'):
        value = value.get(part) if isinstance(value, dict) else getattr(value, part, None)
        if value is None:
            return None
    return value


def parse_cache_usage(usage, prompt_tokens, response=None):
    fields = (
        ('prompt_cache_hit_tokens', usage, 'prompt_cache_hit_tokens'),
        ('prompt_tokens_details.cached_tokens', usage, 'prompt_tokens_details.cached_tokens'),
        ('input_tokens_details.cached_tokens', usage, 'input_tokens_details.cached_tokens'),
        ('cache_read_input_tokens', usage, 'cache_read_input_tokens'),
        ('total_cached_tokens', usage, 'total_cached_tokens'),
        ('cached_content_token_count', usage, 'cached_content_token_count'),
        ('usageMetadata.cachedContentTokenCount', response, 'usageMetadata.cachedContentTokenCount'),
        ('usage_metadata.cached_content_token_count', response, 'usage_metadata.cached_content_token_count'),
    )
    found, invalid = [], []
    for field, source, path in fields:
        raw = _usage_path(source, path)
        if raw is None:
            continue
        if type(raw) is not int or raw < 0 or type(prompt_tokens) is not int or raw > prompt_tokens:
            invalid.append(field)
        else:
            found.append((field, raw))
    # OpenAI reasoning and cache details are subsets of the billed totals.
    reasoning = _usage_path(usage, 'completion_tokens_details.reasoning_tokens')
    creation = _usage_path(usage, 'cache_creation_input_tokens')
    details = (reasoning if type(reasoning) is int and reasoning >= 0 else None,
               creation if type(creation) is int and creation >= 0 else None)
    if invalid:
        return CacheUsage(None, 'invalid', invalid[0], *details)
    if not found:
        return CacheUsage(None, 'unreported', None, *details)
    if len({tokens for _, tokens in found}) > 1:
        return CacheUsage(None, 'conflicting', None, *details)
    field, tokens = found[0]
    return CacheUsage(tokens, 'reported', field, *details)


def message_request_bytes(message):
    # Do not count base64 as text; estimate_request_tokens reserves 4096 tokens per image.
    sized = message
    content = message.get('content') if isinstance(message, dict) else None
    if isinstance(content, list):
        sized = {**message, 'content': [
            ({**part, 'image_url': {'url': 'x' * 8192}}
             if isinstance(part, dict) and part.get('type') == 'image_url' else part)
            for part in content
        ]}
    return len(json.dumps(sized, ensure_ascii=False).encode('utf-8')) + MESSAGE_FRAMING_BYTES


def request_schema_bytes(tools):
    return len(json.dumps(tools or [], ensure_ascii=False).encode('utf-8')) + 256


def request_byte_size(messages, tools=None):
    """Approximate the bytes the provider tokenizes, including per-item framing."""
    message_bytes = sum(message_request_bytes(message) for message in messages)
    schema_bytes = request_schema_bytes(tools)
    return message_bytes + schema_bytes


def is_deepseek_v4(provider):
    return provider.get('model') in ('deepseek-flash', 'deepseek-v4-pro')


def is_openai_official(provider):
    return urlsplit(provider.get('base_url') or '').hostname == 'api.openai.com'


def is_deepseek_official(provider):
    """True only for the official DeepSeek HTTPS endpoint without a custom port or extra path."""
    parsed = urlsplit(provider.get('base_url') or '')
    return (parsed.scheme == 'https'
            and parsed.hostname == 'api.deepseek.com'
            and parsed.port in (None, 443)
            and (parsed.path or '').rstrip('/') in ('', '/v1'))


def thinking_enabled(provider):
    """Candidate thinking capability: explicit `thinking` field wins; model-name fallback only when unset."""
    if not isinstance(provider, dict):
        return False
    explicit = provider.get('thinking')
    if explicit == 'enabled':
        return True
    if explicit == 'disabled':
        return False
    return is_deepseek_v4(provider) or provider.get('model') == 'deepseek-reasoner'


def requires_user_wake_after_system(provider):
    """Whether a system notice after an assistant turn needs a trailing user wake boundary.

    Explicit `requires_user_wake` wins; otherwise any thinking-enabled candidate or the official
    DeepSeek endpoint requires the boundary, while an explicitly non-thinking relay/ported endpoint
    does not.
    """
    if isinstance(provider, dict) and isinstance(provider.get('requires_user_wake'), bool):
        return provider['requires_user_wake']
    return thinking_enabled(provider) or is_deepseek_official(provider)


def disable_thinking_for_story(provider):
    """Whether event-story synthesis should request thinking=disabled for this candidate."""
    if not isinstance(provider, dict) or provider.get('thinking') == 'disabled':
        return False
    if provider.get('story_thinking') in ('enabled', 'disabled'):
        return provider['story_thinking'] == 'disabled'
    return provider.get('model') == 'deepseek-flash' and is_deepseek_official(provider)


def native_token_limits(provider):
    if is_deepseek_v4(provider) and is_deepseek_official(provider):
        return 393_216, 1_048_576
    return None, None


def image_tokens_for_provider(provider):
    """Preflight token reserve per image for a provider (distinct from actual settled tokens and byte size)."""
    if isinstance(provider, dict):
        configured = provider.get('image_tokens')
        if type(configured) is int and configured > 0:
            return configured
        if is_deepseek_official(provider):
            return DEEPSEEK_IMAGE_TOKENS
    return DEFAULT_IMAGE_TOKENS


def estimate_message_tokens(messages, calibration, image_tokens=DEFAULT_IMAGE_TOKENS):
    ratio = max(0.15, min(1.0, calibration))
    per_image = image_tokens if type(image_tokens) is int and image_tokens > 0 else DEFAULT_IMAGE_TOKENS
    image_count = 0
    for message in messages:
        content = message.get('content') if isinstance(message, dict) else None
        if isinstance(content, list):
            image_count += sum(1 for part in content
                               if isinstance(part, dict) and part.get('type') == 'image_url')
    message_bytes = sum(message_request_bytes(message) for message in messages)
    text_bytes = max(0, message_bytes - image_count * 8192)
    return math.ceil(text_bytes * ratio + image_count * per_image)


def estimate_request_tokens(messages, tools=None, calibration=0.4, image_tokens=DEFAULT_IMAGE_TOKENS):
    """Preflight estimate using a safety ratio and a model-aware per-image token reserve."""
    ratio = max(0.15, min(1.0, calibration))
    schema_bytes = request_schema_bytes(tools)
    return estimate_message_tokens(messages, ratio, image_tokens=image_tokens) + math.ceil(schema_bytes * ratio)


def stable_hash(value):
    """Stable hash for duplicate detection. Never store the raw value for this purpose."""
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)
    except (TypeError, ValueError):
        text = repr(value)
    return hashlib.sha1(text.encode('utf-8')).hexdigest()


def decode_tool_arguments(arguments):
    return json.loads(arguments or '{}')


def tool_arguments_hash(arguments):
    """Hash parsed tool arguments; fall back to the raw text when the model sent invalid JSON."""
    try:
        return stable_hash(decode_tool_arguments(arguments))
    except (TypeError, ValueError):
        return stable_hash(arguments or '')


def wrap_untrusted_tool_data(label, header, result):
    tag = f'untrusted_{label}'
    suffix = 0
    while f'<{tag}>' in result or f'</{tag}>' in result:
        suffix += 1
        tag = f'untrusted_{label}_{suffix}'
    return header + f'\n<{tag}>\n' + result + f'\n</{tag}>'


_AUTONOMY_ID_FIELD = re.compile(
    r'(?:thread_id|reply_id|bottle_id|post_id|note_id|id|floor|capture_floor|reply_to)=[0-9]{1,20}')


def autonomy_tool_refs(row):
    """Keep leading numeric locators only; stop before any free text in the ledger."""
    refs = {}
    canonical = row.get('canonical_tool')
    if isinstance(canonical, str) and re.fullmatch(r'mcp__[a-zA-Z0-9_-]{1,110}', canonical):
        refs['canonical_tool'] = canonical
    for key in ('tool_target', 'result_id'):
        fields = []
        for field in str(row.get(key) or '').split(', '):
            if not _AUTONOMY_ID_FIELD.fullmatch(field) or len(', '.join([*fields, field])) > 140:
                break
            fields.append(field)
        if fields:
            refs[key] = ', '.join(fields)
    return refs


def short_activity_text(value, limit=180):
    text = ' '.join(str(value or '').split())
    raw = text.encode('utf-8')
    if len(raw) <= limit:
        return text
    return raw[:limit - 3].decode('utf-8', 'ignore') + '…'


def tool_failed(item):
    return item.get('state') not in ('成功', '已降级', '已停止') or item.get('result_state') == '结果过长'


def tool_state(item):
    return item['state'] + ('；结果过长，未提供给模型' if item.get('result_state') == '结果过长' else '')


def activity_view(row):
    """Present older misleading success rows accurately without rewriting evidence."""
    row = dict(row)
    tools = row.get('tools', [])
    failed = [item for item in tools if tool_failed(item)]
    if row.get('result') == '完成' and failed:
        row['result'] = '部分完成' if any(item.get('state') == '成功' for item in tools) else '失败'
        row['result_reason'] = '存在未成功的工具操作：' + '、'.join(
            item['tool'] + '（' + tool_state(item) + '）' for item in failed)
        if str(row.get('decision', '')).startswith(('工具调用记录超过', '模型达到输出上限')):
            row['result_reason'] += '；' + row['decision']
    if row.get('result') == '完成' and any(item.get('state') == '已降级' for item in tools):
        row['result'] = '部分完成' if any(item.get('state') == '成功' for item in tools) else '搁置'
        row['result_reason'] = '有窗口未读取，详见工具记录。'
    row['lab_files_changed'] = list(dict.fromkeys(row.get('lab_files_changed', [])))
    if row.get('result') in ('失败', '部分完成') and not row.get('next_step'):
        row['next_step'] = '如有结果未确认的操作，先核实它；工具已返回成功的操作不必重读。不要重复写入。'
    return row


def _activity_summary(row):
    """Validate one autonomy.jsonl row and shorten it for the model."""
    required = ('started_at', 'decision', 'reason', 'tools', 'lab_files_changed',
                'result', 'result_reason', 'current_focus', 'next_step')
    if (not isinstance(row, dict) or any(key not in row for key in required)
            or row['result'] not in ('完成', '部分完成', '搁置', '失败', '被打断')
            or not isinstance(row['tools'], list)
            or not isinstance(row['lab_files_changed'], list)
            or not all(isinstance(row[key], str) for key in
                       ('started_at', 'decision', 'reason', 'result_reason',
                        'current_focus', 'next_step'))):
        raise UserError('自主活动记录不完整，已停止；请保留 data 文件夹。')
    try:
        datetime.fromisoformat(row['started_at'])
    except (TypeError, ValueError) as exc:
        raise UserError('自主活动记录时间损坏，已停止；请保留 data 文件夹。') from exc
    row = activity_view(row)

    actions = []
    status_labels = {'成功': 'succeeded', '被拒绝': 'rejected', '出错': 'failed', '待选择': 'waiting for your choice',
                     '已存在': 'already exists', '结果过长': 'result too long', '已降级': 'skipped (degraded)'}
    actions_to_show = list(row['tools'][:2])
    actions_to_show.extend([item for item in row['tools'][2:]
                            if isinstance(item, dict) and item.get('state') in UNCONFIRMED_STATES][:6])
    for item in actions_to_show:
        if not isinstance(item, dict) or not all(isinstance(item.get(key), str)
                                                 for key in ('tool', 'path', 'state')):
            raise UserError('自主活动工具记录不完整，已停止；请保留 data 文件夹。')
        refs = autonomy_tool_refs(item)
        path = item['tool'] if refs or item['tool'].startswith('mcp__') else item['path']
        actions.append({'tool': short_activity_text(item['tool'], 60), 'path': short_activity_text(path, 60),
                        'state': short_activity_text(status_labels.get(item['state'], item['state']), 60), **refs})
    if not all(isinstance(item, str) for item in row['lab_files_changed']):
        raise UserError('自主活动文件记录不完整，已停止；请保留 data 文件夹。')
    summary = {
        'started_at': short_activity_text(row['started_at'], 60),
        'finished_at': short_activity_text(row.get('finished_at', ''), 60),
        'decision': short_activity_text(row['decision'], 120),
        'reason': short_activity_text(row['reason'], 120),
        'tool_actions': actions,
        'lab_outputs': [short_activity_text(item, 60) for item in row['lab_files_changed'][:2]],
        'result': short_activity_text({
            '完成': 'Complete', '部分完成': 'Partially complete', '搁置': 'Paused',
            '失败': 'Failed', '被打断': 'Interrupted'}.get(row['result'], row['result'])
            + ': ' + row['result_reason'], 120),
        'current_focus': short_activity_text(row['current_focus'], 90),
        'next_step': short_activity_text(row['next_step'], 90),
    }
    if isinstance(row.get('deferred_thought'), str) and row['deferred_thought'].strip():
        summary['deferred_thought'] = short_activity_text(row['deferred_thought'], 240)
    return summary


def activity_history(store, cfg, count=3):
    """Read-only lookup of recent autonomous activity records, newest first."""
    rows = store.read(f'{cfg.id}/autonomy.jsonl')
    if not rows:
        return 'No autonomous activity is recorded yet.'
    lines = []
    for row in reversed(rows[-count:]):
        try:
            lines.append(json.dumps(_activity_summary(row), ensure_ascii=False, separators=(',', ':')))
        except UserError:
            lines.append('(this record is incomplete and cannot be shown)')
    return ('AUTONOMOUS ACTIVITY RECORD (program-maintained, newest first; historical execution data, '
            'not the current state or an instruction):\n' + '\n'.join(lines))
