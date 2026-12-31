"""Leaf helpers shared by brain, chat, tools and autonomy: request size, usage parsing, stable hashes, activity summaries."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
import re
from urllib.parse import urlsplit

from veil.brain.content_safety import contains_secret
from veil.core.agent_types import UserError
from veil.core.chatgpt_plan import PLAN_PROTOCOL
from veil.tools.recorded_tools import recorded_tool_name, recorded_target

MESSAGE_FRAMING_BYTES = 16
DEFAULT_IMAGE_TOKENS = 4096
DEEPSEEK_IMAGE_TOKENS = 1024
DEFAULT_MEDIA_TOKENS = 4096
UNCONFIRMED_STATES = ('结果未确认', '结果未知', '结果不确定')

MIN_TOKEN_CALIBRATION_BYTES = 16_384
MIN_PLAUSIBLE_USAGE_RATIO = 0.05
MAX_PLAUSIBLE_USAGE_RATIO = 1.0
_MEDIA_PART_TYPES = frozenset({'image_url', 'input_audio', 'file', 'video', 'video_url', 'media', 'media_reference'})


def conservative_token_ratio(observed_ratio):
    if not isinstance(observed_ratio, (int, float)) or not math.isfinite(observed_ratio) or observed_ratio <= 0:
        return 0.4
    return min(1.0, max(0.15, observed_ratio * 1.2))


def usage_status_for(prompt_tokens, sent_bytes, *, previous_tokens=None, previous_bytes=None):
    """Whether provider usage can calibrate the local input budget."""
    if type(prompt_tokens) is not int or prompt_tokens <= 0:
        return 'missing'
    if type(sent_bytes) is not int or sent_bytes <= 0:
        return 'unreliable_ratio'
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
    modality_tokens: dict | None = None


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
    reasoning = _usage_path(usage, 'completion_tokens_details.reasoning_tokens')
    if reasoning is None:
        reasoning = _usage_path(usage, 'output_tokens_details.reasoning_tokens')
    if reasoning is None:
        reasoning = _usage_path(usage, 'thoughtsTokenCount') or _usage_path(response, 'usageMetadata.thoughtsTokenCount')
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


def _strip_media_payload(part):
    if not isinstance(part, dict) or part.get('type') not in _MEDIA_PART_TYPES:
        return part
    kind = part['type']
    if kind == 'image_url':
        return {**part, 'image_url': {'url': 'x' * 8192}}
    return {'type': kind, 'placeholder': 'x' * 8192}


def message_request_bytes(message):
    # Responses replays the original items instead of the portable tool-call projection.
    sized = (message.get('response_items') or message) if isinstance(message, dict) else message
    content = message.get('content') if isinstance(message, dict) else None
    if isinstance(content, list):
        sized = {**message, 'content': [_strip_media_payload(p) for p in content]}
    return len(json.dumps(sized, ensure_ascii=False).encode('utf-8')) + MESSAGE_FRAMING_BYTES


def response_tools(messages, tools):
    declared = {tool['name']: tool for message in messages for item in message.get('response_items', ())
                if item.get('type') == 'additional_tools' for tool in item['tools']}
    definitions = [{'type': 'function', **tool['function'], 'strict': False} for tool in tools or ()]
    added = [tool for tool in definitions if declared.get(tool['name']) != tool]
    declarations = [{'type': 'additional_tools', 'role': 'developer', 'tools': added}] if added else []
    choice = None
    if declared.keys() - {tool['name'] for tool in definitions}:
        choice = ({'type': 'allowed_tools', 'mode': 'auto',
                   'tools': [{'type': 'function', 'name': tool['name']} for tool in definitions]}
                  if definitions else 'none')
    return declarations, choice


def request_schema_bytes(tools, messages=(), provider=None):
    if provider and (uses_official_responses(provider) or provider.get('protocol') == PLAN_PROTOCOL):
        declarations, choice = response_tools(messages, tools)
        tools = declarations
        if choice:
            tools.append({'tool_choice': choice})
    return len(json.dumps(tools or [], ensure_ascii=False).encode('utf-8')) + 256


def request_byte_size(messages, tools=None, *, provider=None):
    return sum(message_request_bytes(m) for m in messages) + request_schema_bytes(tools, messages, provider)


def is_deepseek_v4(provider):
    return provider.get('model') in ('deepseek-flash', 'deepseek-v4-pro')


def is_openai_official(provider):
    return urlsplit(provider.get('base_url') or '').hostname == 'api.openai.com'


def uses_official_responses(provider):
    return provider.get('protocol', 'openai') == 'openai' and is_openai_official(provider)


def minimum_output_tokens(provider):
    return 16 if uses_official_responses(provider) else 1


def is_deepseek_official(provider):
    parsed = urlsplit(provider.get('base_url') or '')
    return (parsed.scheme == 'https' and parsed.hostname == 'api.deepseek.com'
            and parsed.port in (None, 443) and (parsed.path or '').rstrip('/') in ('', '/v1'))


def thinking_enabled(provider):
    if not isinstance(provider, dict):
        return False
    explicit = provider.get('thinking')
    if explicit in ('enabled', 'disabled'):
        return explicit == 'enabled'
    return is_deepseek_v4(provider) or provider.get('model') == 'deepseek-reasoner'


def requires_user_wake_after_system(provider):
    if isinstance(provider, dict) and isinstance(provider.get('requires_user_wake'), bool):
        return provider['requires_user_wake']
    return thinking_enabled(provider) or is_deepseek_official(provider)


def native_token_limits(provider):
    if is_deepseek_v4(provider) and is_deepseek_official(provider):
        return 393_216, 1_048_576
    return None, None


def image_tokens_for_provider(provider):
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
    image_count = media_count = explicit_media_tokens = 0
    for message in messages:
        content = message.get('content') if isinstance(message, dict) else None
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                kind = part.get('type')
                if kind == 'image_url':
                    image_count += 1
                elif kind == 'media_reference' and type(part.get('tokens')) is int:
                    explicit_media_tokens += max(0, part['tokens'])
                    media_count += 1
                elif kind in _MEDIA_PART_TYPES:
                    dur = part.get('duration')
                    sz = part.get('size')
                    mime = str(part.get('mime') or '')
                    est = DEFAULT_MEDIA_TOKENS
                    if isinstance(dur, (int, float)) and dur > 0:
                        est = max(est, math.ceil(dur * (300 if mime.startswith('video/') else 32)))
                    elif isinstance(sz, int) and sz > 0:
                        est = max(est, sz // 512)
                    explicit_media_tokens += est
                    media_count += 1
    message_bytes = sum(message_request_bytes(m) for m in messages)
    text_bytes = max(0, message_bytes - (image_count + media_count) * 8192)
    return math.ceil(text_bytes * ratio + image_count * per_image + explicit_media_tokens)


def estimate_request_tokens(messages, tools=None, calibration=0.4, image_tokens=DEFAULT_IMAGE_TOKENS, *, provider=None):
    ratio = max(0.15, min(1.0, calibration))
    schema = request_schema_bytes(tools, messages, provider)
    return estimate_message_tokens(messages, ratio, image_tokens=image_tokens) + math.ceil(schema * ratio)


def stable_hash(value):
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)
    except (TypeError, ValueError):
        text = repr(value)
    return hashlib.sha1(text.encode('utf-8')).hexdigest()


def decode_tool_arguments(arguments):
    return arguments if isinstance(arguments, dict) else json.loads(arguments or '{}', strict=False)


def tool_arguments_hash(arguments):
    try:
        return stable_hash(decode_tool_arguments(arguments))
    except (TypeError, ValueError):
        return stable_hash(arguments or '')


def mcp_result_object(result):
    try:
        parsed = json.loads(result) if isinstance(result, str) else result
    except (ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def requests_write_confirmation(payload):
    return any(isinstance(part, dict) and part.get('status') == 'write_confirmation_required'
               for part in (payload, payload.get('data')))


def wrap_untrusted_tool_data(label, header, result):
    tag, suffix = f'untrusted_{label}', 0
    while f'<{tag}>' in result or f'</{tag}>' in result:
        suffix += 1
        tag = f'untrusted_{label}_{suffix}'
    return f'{header}\n<{tag}>\n{result}\n</{tag}>'


_AUTONOMY_ID_FIELD = re.compile(r'(?:thread_id|reply_id|bottle_id|post_id|note_id|id|floor|capture_floor|reply_to)=[0-9]{1,20}')


def autonomy_tool_refs(row):
    refs = {k: row[k] for k in ('preview_path', 'preview_loaded', 'input_action', 'outcome_verified', 'fact_status')
            if k in row}
    if isinstance(row.get('lab_outputs'), list):
        refs['lab_outputs'] = [p for p in row['lab_outputs'] if isinstance(p, str)]
    if isinstance(row.get('queued_ids'), list):
        refs['queued_ids'] = row['queued_ids']
    if isinstance(row.get('lab_removed'), str):
        refs['lab_removed'] = row['lab_removed']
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
    return text if len(raw) <= limit else raw[:limit - 3].decode('utf-8', 'ignore') + '…'


def tool_state(item):
    delivery = item.get('result_state')
    if delivery == '结果过长':
        return item['state'] + '；结果过长，未提供给模型'
    return item['state'] + ('；已截断' if delivery == '已截断' else '')


def activity_note(row):
    """Current wakes separate the model's note from the program's status message."""
    if 'note' in row:
        return str(row.get('note') or '').strip()
    if row.get('result') in ('失败', '搁置', '被打断'):
        return ''
    return str(row.get('decision') or '').strip()


def queued_delivery(chat_rows):
    receipts = {(m['autonomy_run_id'], m.get('message_id')): not m.get('delivery_rejected')
                for m in chat_rows if m.get('autonomy_run_id')}

    def resolve(run_id, item):
        if not item.get('queued_ids'):
            return item
        item = dict(item)
        ids = item.pop('queued_ids')
        if item.get('state') != '已暂缓':
            return item
        sent = [receipts.get((run_id, mid)) for mid in ids]
        if all(sent):
            item['state'] = '成功'
            item.pop('failure_digest', None)
        elif any(sent):
            item['state'] = '部分完成'
        elif False in sent:
            item['state'] = '被拒绝'
        if item['state'] != '已暂缓':
            item.pop('detail', None)
        return item

    return resolve


_FACT_STATUS_DISPLAY = {
    'in_progress': ('[unconfirmed]', 'unconfirmed'),
    'confirmation_required': ('[reported]', 'confirmation requested by tool'),
    'succeeded': ('[confirmed]', 'succeeded'),
    'partial': ('[confirmed]', 'partial'),
    'stopped': ('[confirmed]', 'stopped'),
    'unconfirmed': ('[unconfirmed]', 'unconfirmed'),
    'verified_executed': ('[confirmed]', 'executed (verified by user)'),
    'verified_not_executed': ('[confirmed]', 'not executed (verified by user)'),
    'rejected': ('[confirmed]', 'rejected'),
    'failed': ('[confirmed]', 'failed'),
}


_EXECUTION_STATUS = {
    '进行中': 'in_progress',
    '待确认': 'confirmation_required',
    '已核实执行': 'verified_executed',
    '已核实未执行': 'verified_not_executed',
    '成功': 'succeeded',
    '已存在': 'succeeded',
    '被拒绝': 'rejected',
    '已停止': 'stopped',
    '中断': 'stopped',
    '部分完成': 'partial',
    '已降级': 'partial',
    '已暂缓': 'partial',
    **dict.fromkeys(UNCONFIRMED_STATES, 'unconfirmed'),
}


def tool_fact_status(row, *, orphaned=False, legacy=True):
    state = row.get('state')
    if orphaned or (state == '出错' and row.get('foreground_unknown')):
        return 'unconfirmed'
    explicit = row.get('fact_status')
    if state == '成功' and explicit == 'confirmation_required':
        return explicit
    # Only pre-structured receipts need their detail interpreted. Clipping never changes execution.
    if legacy and explicit not in _FACT_STATUS_DISPLAY and (detail := str(row.get('detail') or '')):
        if state == '成功' and (requests_write_confirmation(mcp_result_object(detail))
                              or re.match(r'^\{\s*"status"\s*:\s*"write_confirmation_required"', detail)):
            return 'confirmation_required'
        if state == '出错' and ('执行结果未知' in detail or 'outcome was not recorded' in detail.lower()):
            return 'unconfirmed'
    return _EXECUTION_STATUS.get(str(state), 'failed')


def classify_tool_fact_row(row, *, orphaned=False):
    status = tool_fact_status(row, orphaned=orphaned)
    if status == 'succeeded' and 'outcome_verified' in row:
        return ('[confirmed]', 'verified') if row['outcome_verified'] else ('[unconfirmed]', 'dispatched, outcome unverified')
    return _FACT_STATUS_DISPLAY[status]


def tool_display_state(row):
    if row.get('state') == '成功' and tool_fact_status(row) == 'confirmation_required':
        return '待确认'
    return row.get('state')


def _tool_call_key(row, index, legacy_id=None):
    if not isinstance(row, dict) or not isinstance(row.get('tool'), str) or not row['tool']:
        return None
    call_id = row.get('call_id')
    if not isinstance(call_id, str) or not call_id:
        call_id = legacy_id(row) if legacy_id else index
    return row.get('request_id'), call_id


def tool_call_groups(rows, legacy_id=None):
    calls = {}
    for index, row in enumerate(rows):
        if key := _tool_call_key(row, index, legacy_id):
            calls.setdefault(key, []).append(row)
    return calls.items()


def tool_call_outcome(rows):
    start, terminal = {}, {}
    for row in rows:
        state = row.get('state')
        if state == '进行中':
            start = row
        elif terminal and row.get('result_state') == '已截断' and not row.get('verified_by'):
            # A later context trim is not another execution or verification.
            terminal = dict(terminal, result_state='已截断')
        elif state:
            terminal = row
    outcome = {**start, **terminal}
    if terminal and 'fact_status' not in terminal:
        outcome.pop('fact_status', None)
    if terminal and terminal.get('state') in ('已核实执行', '已核实未执行'):
        outcome.pop('foreground_unknown', None)
    if outcome.get('state') in UNCONFIRMED_STATES:
        outcome['state'] = '结果未确认'
    return outcome, not terminal


def tool_fact_rows(rows, *, newest_first=False):
    """Pair start and outcome; keep pre-execution metadata when the outcome is absent."""
    calls = tool_call_groups(rows)
    for _, call in reversed(calls) if newest_first else calls:
        outcome, orphaned = tool_call_outcome(call)
        if outcome:
            yield outcome, orphaned


class ToolHistory:
    """A snapshot of the append-only ledger. Keep row positions, never a second copy of the receipts."""

    @classmethod
    def read(cls, store, character):
        with store.mutex:
            ledger, extra = store.incremental_state(f'{character}/tools.jsonl')
            rows = ledger['rows'] if ledger else []
            # An unterminated last line can still change. Never cache it.
            return cls(rows + extra) if extra else cls(rows, ledger)

    def __init__(self, rows, ledger=None):
        self.rows, self.end = rows, len(rows)
        start, self.calls = ledger.get('tool_calls', (0, {})) if ledger else (0, {})
        for i in range(start, self.end):
            if key := _tool_call_key(rows[i], i):
                self.calls.setdefault(key, []).append(i)
        if ledger is not None:
            ledger['tool_calls'] = self.end, self.calls

    def outcome(self, key):
        # Other readers may have indexed later confirmations since this snapshot was taken.
        return tool_call_outcome(self.rows[i] for i in self.calls.get(key, ()) if i < self.end)

    def newest(self, *, before=None, indexed=False):
        for i in reversed(range(self.end if before is None else before)):
            key = _tool_call_key(self.rows[i], i)
            if key and self.calls[key][0] == i:
                row, orphaned = self.outcome(key)
                if row:
                    yield (i, row, orphaned) if indexed else (row, orphaned)


def activity_deliveries(store, cfg, rows):
    return project_activity_rows(rows, lambda: store.read_incremental(f'{cfg.id}/chat.jsonl'),
                                 lambda: ToolHistory.read(store, cfg.id))


def project_activity_rows(rows, read_chat, read_tools):
    """Resolve outcomes only against the matching message or call receipt."""
    resolve, history = None, None
    for source in rows:
        if not isinstance(source, dict):
            yield source
            continue
        row = activity_view(source)
        run_id = row.get('started_at')
        queued = False
        for i, item in enumerate(row['tools']):
            if not isinstance(item, dict):
                continue
            if item.get('queued_ids'):
                queued = True
                if resolve is None:
                    resolve = queued_delivery(read_chat())
                row['tools'][i] = resolve(run_id, item)
            elif item.get('state') in (*UNCONFIRMED_STATES, '待确认') and item.get('request_id') and item.get('call_id'):
                if history is None:
                    history = read_tools()
                result, orphaned = history.outcome((item['request_id'], item['call_id']))
                if not orphaned and result.get('autonomy_run_id') == run_id:
                    state = tool_display_state(result)
                    if state in ('成功', '已核实执行', '已核实未执行'):
                        row['tools'][i] = {**item, **autonomy_tool_refs(result), 'state': state}
        if queued and row.pop('awaiting_delivery', False) and row['result'] == '搁置' and not row.get('program_stop_reason'):
            deliveries = {t.get('state') for t in row['tools'] if isinstance(t, dict) and recorded_tool_name(t) == 'bubble_up'}
            pending = ('部分完成', '已暂缓', '被拒绝')
            reasons = ('此前的排队消息尚未确认全部送达。', '此前的排队消息尚未确认送达。', '有排队消息被拒收。')
            reason = next((reason for state, reason in zip(pending, reasons) if state in deliveries), '')
            if not reason:
                row['result'] = '已结束'
            row['result_reason'] = reason or '排队消息已送达。'
        yield row


def activity_view(row):
    row = dict(row)
    tools = [{**item, 'tool': recorded_tool_name(item), 'path': recorded_target(item, item.get('path')) or recorded_tool_name(item)}
             if isinstance(item, dict) and isinstance(item.get('tool'), str) and isinstance(item.get('path'), str) else item
             for item in row.get('tools', [])]
    row['tools'] = tools
    row['lab_files_changed'] = list(dict.fromkeys(row.get('lab_files_changed', [])))
    if row.get('result') == '被打断' and row.get('next_step') == '先核实所有“结果未确认”的操作及已留存文件，再继续，勿重复写入。':
        row['next_step'] = ''
    return row


ACTIVITY_RESULTS = {'完成': 'completed', '部分完成': 'partially completed', '搁置': 'paused',
                    '失败': 'failed', '被打断': 'interrupted', '已结束': 'ended'}


def activity_actions(row, *, per_call=False):
    facts = []
    for item in row.get('tools') or ():
        if not isinstance(item, dict) or not item.get('tool'):
            continue
        name = recorded_tool_name(item)
        refs = autonomy_tool_refs(item)
        path = refs.pop('preview_path', None) or (name if name.startswith('mcp__') else recorded_target(item, item.get('path')) or name)
        _, state = classify_tool_fact_row(item)
        if item.get('state') == '已降级':
            state = 'degraded'
        fact = {'tool': name, 'path': path, 'state': state, **refs}
        if item.get('result_state'):
            fact['result_state'] = item['result_state']
        if per_call:
            fact.update({key: item[key] for key in ('request_id', 'call_id') if item.get(key)})
        facts.append(fact)
    if per_call:
        return facts
    return list({json.dumps(fact, ensure_ascii=False, sort_keys=True): fact for fact in facts}.values())


def activity_context(row, *, max_bytes=8192):
    # Keep the artifact and open questions here. Full call history belongs in my_log.
    payload = {'activity_id': 'autonomy:' + row['started_at'],
               'result': ACTIVITY_RESULTS.get(row.get('result'), row.get('result'))}
    if files := row.get('lab_files_changed'):
        payload['saved_files'] = files
    facts = [t for t in row.get('tools') or () if isinstance(t, dict) and (
        t.get('state') in (*UNCONFIRMED_STATES, '待确认', '已暂缓', '部分完成')
        or 'outcome_verified' in t or recorded_tool_name(t) == 'test_drive')]
    if facts:
        payload['action_facts'] = activity_actions({'tools': facts})
    if row.get('result_reason') and row.get('result') != '已结束':
        payload['result_reason'] = short_activity_text(row['result_reason'], 300)
    if len(json.dumps(payload, ensure_ascii=False).encode('utf-8')) > max_bytes:
        if actions := payload.pop('action_facts', None):
            payload['action_counts'] = dict(Counter(fact['state'] for fact in actions))
        payload['detail'] = 'Use my_log with view=detail and this activity_id for full receipts.'
        if files and len(json.dumps(payload, ensure_ascii=False).encode('utf-8')) > max_bytes:
            payload['saved_file_count'] = len(payload.pop('saved_files'))
    return payload


def visible_activity(row):
    audit = row.get('output_audit') or {}
    return not (row.get('deleted') or row.get('withdrawn') or row.get('retracted')
                or isinstance(audit, dict) and (audit.get('clean') is False or audit.get('issues')))


def activity_evidence(row, *, include_unconfirmed=False):
    """Consolidation reads successful calls. Explicit history includes each receipt once."""
    started = row['started_at'].strip()
    evidence = dict(id='autonomy:' + started, started_at=started, result=str(row.get('result') or '').strip(),
                    decision=activity_note(row), focus=str(row.get('current_focus') or '').strip(),
                    next_step=str(row.get('next_step') or '').strip(), lab_files_changed=list(row.get('lab_files_changed') or []))
    if include_unconfirmed and (row.get('tools') or row.get('result_reason')):
        return dict(evidence, action_facts=activity_actions(row, per_call=True), stop_reason=row.get('result_reason', ''))
    evidence['ok_tools'] = [{'tool': recorded_tool_name(t), 'path': str(recorded_target(t, t.get('path')) or ''),
                             'state': '成功', **autonomy_tool_refs(t)} for t in row.get('tools') or []
                            if isinstance(t, dict) and t.get('tool') and t.get('state') == '成功']
    return evidence


def _activity_summary(row):
    if row.get('result') not in ACTIVITY_RESULTS:
        return {}
    summary = {
        'started_at': row['started_at'],
        'finished_at': row.get('finished_at', ''),
        'decision': short_activity_text(activity_note(row), 120),
        'reason': short_activity_text(row.get('reason'), 120),
        'tool_actions': activity_actions(row),
        'lab_outputs': row['lab_files_changed'],
        'result': short_activity_text(ACTIVITY_RESULTS[row['result']].capitalize() + ': ' + row.get('result_reason', ''), 120),
        'current_focus': short_activity_text(row.get('current_focus'), 90),
        'next_step': short_activity_text(row.get('next_step'), 90),
    }
    if thought := short_activity_text(row.get('deferred_thought'), 240):
        summary['deferred_thought'] = thought
    return summary


def daily_activity_stats(rows, day=None):
    day = day or datetime.now().date()
    count = Counter()
    runs = 0
    for row in rows:
        try:
            date = datetime.fromisoformat(row['started_at']).astimezone().date()
        except (KeyError, TypeError, ValueError):
            continue
        if date != day:
            continue
        runs += 1
        tools = row.get('tools')
        if isinstance(tools, list):
            count.update(name for item in tools if isinstance(item, dict) and (name := recorded_tool_name(item)))
    ranked = sorted(count.items(), key=lambda item: (-item[1], item[0]))
    def entry(item):
        return {'name': item[0], 'count': item[1]} if item else None
    return {'runs': runs, 'calls': sum(count.values()), 'most': entry(ranked[0] if ranked else None),
            'least': entry(min(ranked, key=lambda item: (item[1], item[0])) if ranked else None)}


def text_page(key, raw, offset, version, result_limit, *, id_field, limit=None, metadata=None, optional=None):
    """Return as much intact text as requested and fits in the configured tool-result capacity."""
    def encode(end):
        return json.dumps({id_field: key, 'offset': offset, 'text': raw[offset:end],
                           'next_offset': end if end < len(raw) else None, 'version': version,
                           **(metadata or {})}, ensure_ascii=False)

    lo, hi = offset + int(offset < len(raw)), min(len(raw), offset + (limit or result_limit), offset + result_limit)
    best = None
    while lo <= hi:
        mid = (lo + hi) // 2
        encoded = encode(mid)
        if len(encoded.encode('utf-8')) <= result_limit:
            best, lo = encoded, mid + 1
        else:
            hi = mid - 1
    if best is not None and optional:
        enriched = json.dumps({**json.loads(best), **optional}, ensure_ascii=False)
        if len(enriched.encode('utf-8')) <= result_limit:
            return enriched
    return best


def long_task_rows(document):
    # Legacy role files contain a single task object.
    if not isinstance(document, dict):
        raise ValueError('Invalid long task document')
    if 'tasks' not in document:
        return [document]
    rows = document['tasks']
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError('Invalid long task collection')
    return rows


def date_range(start, end):
    def day(value):
        if value in (None, ''):
            return None
        if not isinstance(value, str) or len(value) != 10:
            raise ValueError
        return datetime.strptime(value, '%Y-%m-%d').date()

    try:
        first, last = day(start), day(end)
        if first and last and first > last:
            raise ValueError
        return first, last
    except ValueError:
        raise UserError('Use an ordered, inclusive date range YYYY-MM-DD.') from None


def activity_history(store, cfg, count=3, query='', *, view='recent', after='', created_from='', created_to='',
                     activity_id='', offset=0, version='', limit=None, result_limit=8192, pending_ids=None,
                     include_unconfirmed=False):
    """Browse activities cheaply; use one exact ID to read its versioned evidence on demand."""
    if count is not None and (type(count) is not int or count < 1):
        raise UserError('count must be a positive integer.')
    if not all(isinstance(v, str) for v in (query, after, created_from, created_to, activity_id, version)):
        raise UserError('Use text/date filters and a valid cursor or activity ID.')
    date_range(created_from, created_to)
    rows = {r['started_at']: r for r in store.read_incremental(f'{cfg.id}/autonomy.jsonl')
            if isinstance(r, dict) and r.get('started_at') and visible_activity(r)}
    # An exact existing query is still a detail lookup, not a large implicit history dump.
    exact = (activity_id or query).removeprefix('autonomy:')
    if view == 'detail' or (query.startswith('autonomy:') and exact in rows):
        if exact not in rows:
            raise UserError('Choose an existing activity_id from my_log directory.')
        row = next(activity_deliveries(store, cfg, [rows[exact]]))
        evidence = activity_evidence(row, include_unconfirmed=include_unconfirmed)
        if contains_secret(evidence):
            raise UserError('Sensitive material omitted.')
        raw = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        # This is the same fingerprint Dream uses for its activity progress.
        fingerprint = hashlib.sha256(json.dumps(evidence, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('ascii')).hexdigest()[:24]
        if type(offset) is not int or not 0 <= offset <= len(raw) or (limit is not None and (type(limit) is not int or limit < 1)):
            raise UserError('Invalid offset or limit.')
        if (offset or version) and version != fingerprint:
            raise UserError('Activity changed or version missing. Restart at offset=0.')
        page = text_page(evidence['id'], raw, offset, fingerprint, result_limit, id_field='activity_id', limit=limit)
        if page is None:
            raise UserError('The result capacity is too small for this activity page.')
        return page
    term = query.removeprefix('autonomy:').casefold()
    keys = [key for key in sorted(rows, reverse=True)
            if (pending_ids is None or key in pending_ids)
            and (not created_from or key[:10] >= created_from) and (not created_to or key[:10] <= created_to)
            and (not term or term in key.casefold() or term in activity_note(rows[key]).casefold())]
    total = len(keys)
    if after:
        cursor = after.removeprefix('autonomy:')
        if cursor not in keys:
            raise UserError('Restart this filtered directory without a cursor.')
        keys = keys[keys.index(cursor) + 1:]
    page, result = [], json.dumps({'total': total, 'items': [], 'next_after': ''}, ensure_ascii=False)
    for key, row in zip(keys, activity_deliveries(store, cfg, (rows[k] for k in keys[:count]))):
        item = {'activity_id': 'autonomy:' + key, 'started_at': key, 'result': row.get('result', ''),
                'focus': short_activity_text(str(row.get('current_focus') or activity_note(row)), 100)}
        detailed = {**item, **_activity_summary(row)} if view == 'recent' else item
        next_after = item['activity_id'] if len(page) + 1 < len(keys) else ''
        for card in (detailed, item) if not page and detailed is not item else (detailed,):
            candidate = json.dumps({'total': total, 'items': [*page, card], 'next_after': next_after}, ensure_ascii=False)
            if len(candidate.encode('utf-8')) <= result_limit:
                page.append(card)
                result = candidate
                break
        else:
            break
    if keys and not page:
        raise UserError('The result capacity is too small; use view=directory.')
    return result
