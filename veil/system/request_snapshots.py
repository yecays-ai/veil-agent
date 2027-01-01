"""Save the actual request blocks for each model step, including tool continuations."""
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

from veil.brain.content_safety import redact_text
from veil.chat.request_context import is_private_heart
from veil.core.agent_types import UserError, identity_text, now
from veil.paths import atomic_write_bytes
from veil.tools.tool_activity import PRIVATE_BROWSER_RESULT, private_browser_tool

KEEP_REQUESTS = 40
TOTAL_CHARS = 300000
BLOCK_CHARS = TOTAL_CHARS
TOOLS_CHARS = 120000
DIR = 'request-snapshots'

TITLES = {
    'identity.persona': '{character_name} 的人设',
    'identity.user': '你（{user_name}）的设定',
    'identity.response_directive': 'Response Directive',
    'identity.user_frame': '「关于你」的开头',
    'voice.frame': '说话样例的说明',
    'voice.samples': '说话样例',
    'memory.learned': '他记的你',
    'system.facts': '系统事实',
    'memory.experience': '最近几天的经历笔记',
    'history': '聊天历史',
    'private_phone': '{user_name}’s Footprints',
    'user': '你这条消息',
    'memory.recalled': '自动想起的记忆',
    'memory.opening': '开场记忆',
    'memory.ongoing': '正在进行的事',
    'relationship_base': '关系底座',
    'work_checkpoint': '工作断点',
    'investigation_checkpoint': '调查断点',
    'background': '背景资料（本轮命中）',
    'recent_experiences': '近期经历',
    'extra': '本轮附加说明',
    'screen_pop': '弹幕与屏幕消息记录',
    'return_activity': '你回来期间他做了什么',
    'tool_facts': '最近工具执行事实',
    'p7.experience_hints': '情境经验提示（P7）',
    'capability_state': '当前可用能力',
    'mcp_problem': 'MCP 故障说明',
    'time_ledger': '时间与花费',
    'recall_candidates': '撤回候选',
    'virtual_cards': '虚拟卡片',
    'assistant': '他的上一步（工具调用）',
    'tool_result': '工具返回',
    'runtime': '运行时追加',
}


def title_of(label, cfg=None):
    if label in TITLES:
        return identity_text(TITLES[label], cfg)
    from veil.prompts.registry import BY_ID
    return BY_ID[label].title if label in BY_ID else label or '未标注'


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get('type') == 'text':
                parts.append(str(part.get('text') or ''))
            elif isinstance(part, dict) and part.get('type') in ('image_url', 'input_image'):
                parts.append('[图片]')
            elif isinstance(part, dict) and (part.get('type') == 'input_audio' or (part.get('type') == 'media_reference' and part.get('mime') == 'audio/wav')):
                parts.append('[录音]')
            elif isinstance(part, dict) and (part.get('type') in ('video', 'video_url') or (part.get('type') == 'media_reference' and str(part.get('mime') or '').startswith('video/'))):
                name = part.get('name') or part.get('file_uri') or 'video'
                parts.append('[视频: ' + ' '.join(str(name).splitlines())[:120] + ']')
            elif isinstance(part, dict) and part.get('type') in ('media_reference', 'file'):
                name = part.get('name') or (part.get('file') or {}).get('filename') or 'document.pdf'
                parts.append('[PDF: ' + ' '.join(str(name).splitlines())[:120] + ']')
        return '\n'.join(parts)
    return str(content or '')


def _safe(value):
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _redact(text):
    return redact_text(text, with_count=True)


def _tools(schemas):
    """The tool definitions as sent, with a size ceiling. Returns (tools, complete)."""
    from veil import prompts
    tools = []
    overrides = prompts.tool_overrides()
    for schema in schemas or []:
        function = schema.get('function') if isinstance(schema, dict) else None
        if not isinstance(function, dict):
            continue
        name = function.get('name')
        entry_id = prompts.registry.TEXT_TOOL_IDS.get(name)
        source = _source(entry_id) if entry_id else {
            'source': 'persona/instructions/tool.' + str(name) + '.md' if name in overrides else '工具定义 · 代码默认',
            'instruction_id': 'tool.' + str(name), 'overridden': name in overrides}
        tools.append({'name': name, 'description': function.get('description'),
                      'parameters': function.get('parameters'), **source})
    if len(json.dumps(tools, ensure_ascii=False)) <= TOOLS_CHARS:
        return tools, True
    for item in tools:
        item['parameters'] = {'note': '参数结构过大，已省略'}
    if len(json.dumps(tools, ensure_ascii=False)) <= TOOLS_CHARS:
        return tools, False
    return tools[:40], False


def _source(label):
    from veil import prompts
    data_sources = {
        'memory.learned': 'Brain 习得认知 · learned-context',
        'memory.experience': '近期经历 · 当前记忆正文与待回顾聊天索引',
        'relationship_base': 'Brain 关系底座 · learned-context',
        'background': '本轮匹配的背景资料',
        'assistant': '本轮 assistant 消息与工具调用',
        'tool_result': '本轮实际工具返回',
        'tool_facts': 'tools.jsonl · 最近程序确认的工具执行事实',
        'recent_experiences': '近期经历投影 · 瞄一眼/弹幕/自主活动/花园/未送出念头',
    }
    if label in data_sources:
        return {'source': data_sources[label], 'instruction_id': None}
    if entry := prompts.registry.BY_ID.get(label):
        overridden = prompts.store().overridden(entry.id)
        return {'source': ('persona/instructions/' if overridden else 'veil/prompts/defaults/') + entry.id + '.md',
                'overridden': overridden, 'instruction_id': entry.id if entry.editable else None}
    return {'source': '程序生成 · ' + title_of(label), 'instruction_id': None}


def turn_labels(messages, labels, system_labels):
    result = []
    seen_systems = 0
    for message in messages:
        role = message.get('role')
        label = labels.get(id(message))
        if role == 'system':
            if not label:
                label = system_labels[seen_systems] if seen_systems < len(system_labels) else 'runtime'
            seen_systems += 1
        result.append(label or {'assistant': 'assistant', 'tool': 'tool_result', 'user': 'user'}.get(role, ''))
    return result


def turn_sources(character, persona_path, user_persona, voice_style):
    sources = {
        'identity.persona': {'source': 'persona/' + Path(persona_path).name
                            if persona_path else '角色配置 · persona'},
        'identity.response_directive': {'source': character + '/response-directive.md'},
        'history': {'source': character + '/chat.jsonl · 当前有效历史'},
        'user': {'source': '本次用户输入'},
        'tool_result': {'source': '本轮实际工具返回'},
    }
    if user_persona:
        frame = _source('identity.user_frame')
        sources['identity.user'] = {**frame, 'source': 'persona/' + user_persona.path.name + '；' + frame['source']}
    if voice_style:
        sources['voice.frame'] = {'source': _source('voice.frame')['source'] + '；persona/' + Path(voice_style).name}
    return sources


def build(messages, labels, *, request_id, step=1, kind, model, message_ids=(), autonomy_run_id=None,
          estimated_tokens=0, cache_prefix=0, trim_note='', memory_ids=(), tools=None,
          created_at=None, sent=True, sources=None, cfg=None, private_browser=None):
    blocks = []
    total = 0
    redacted = 0
    truncated = 0
    module_chars = {}
    private_results = {}
    for message in messages:
        if message.get('role') != 'assistant':
            continue
        for call in message.get('tool_calls', ()):
            name = (call.get('function') or {}).get('name')
            if name == 'thought':
                private_results[call.get('id')] = '[Private thought result omitted]'
            elif name in ('footprints', 'check_phone') or (
                name == 'life_record' and 'care' in str((call.get('function') or {}).get('arguments'))
            ):
                private_results[call.get('id')] = '[手机活动已隐藏]'
            elif private_browser and private_browser(name):
                private_results[call.get('id')] = PRIVATE_BROWSER_RESULT
    for index, message in enumerate(messages):
        text = _text(message.get('content'))
        if message.get('role') == 'user':
            text = re.sub(r'(?m)^(?:Sleep log updated:|Sleep commitment due \().*', '[睡眠信息已隐藏]', text)
        label = labels[index] if index < len(labels) else ''
        private_heart = is_private_heart(message)
        if private_heart:
            label = 'memory.heart'
        if label == 'private_print_history':
            text = '[Private print original omitted]'
        elif label == 'private_phone':
            text = '[手机活动已隐藏]'
        elif message.get('role') == 'tool':
            text = private_results.get(message.get('tool_call_id'), text)
        original_chars, original_bytes = len(text), len(text.encode('utf-8'))
        module_chars[label or 'unlabelled'] = module_chars.get(label or 'unlabelled', 0) + len(text)
        text, hidden = ('[Private feeling omitted]', 0) if private_heart else _redact(text)
        redacted += hidden
        was_cut = False
        if len(text) > BLOCK_CHARS:
            text = text[:BLOCK_CHARS] + '\n…（以下省略）'
            was_cut = True
        total += len(text)
        if total > TOTAL_CHARS:
            text = text[:2000] + '\n…（以下省略）'
            was_cut = True
        if was_cut:
            truncated += 1
        blocks.append({'role': _safe(message.get('role')), 'label': _safe(label),
                       'title': title_of(label, cfg), 'chars': len(text), 'text': text,
                       'original_chars': original_chars, 'bytes': original_bytes,
                       **_source(label), **((sources or {}).get(label) or {}),
                       'truncated': was_cut})
    tool_list, tools_complete = _tools(tools)
    prefix_count = max(0, min(len(messages), int(cache_prefix or 0)))
    def serialized(value):
        return json.dumps(value, ensure_ascii=False, separators=(',', ':'), default=str).encode('utf-8')

    prefix_data = serialized(messages[:prefix_count])
    tool_data = serialized(tools or [])
    record = {
        'version': 5,
        'sent': sent,
        'request_id': str(request_id),
        'step': int(step),
        'kind': _safe(kind),
        'model': _safe(model),
        'created_at': created_at or datetime.now().astimezone().isoformat(timespec='seconds'),
        'message_ids': [str(item) for item in message_ids if item],
        'autonomy_run_id': _safe(autonomy_run_id),
        'estimated_tokens': int(estimated_tokens or 0),
        'cache_prefix': int(cache_prefix or 0),
        'cache_prefix_bytes': len(prefix_data),
        'cache_prefix_sha256': hashlib.sha256(prefix_data).hexdigest(),
        'request_structure_bytes': len(serialized(messages)) + len(tool_data),
        'tool_schema_sha256': hashlib.sha256(tool_data).hexdigest(),
        'module_chars': module_chars,
        'trim_note': _safe(trim_note or ''),
        'memory_ids': [str(item) for item in memory_ids if item],
        'tools': tool_list,
        'tools_complete': bool(tools_complete),
        'tools_bytes': len(tool_data),
        'truncated_blocks': truncated,
        'redacted': redacted,
        'complete': truncated == 0 and tools_complete,
        'blocks': blocks,
    }
    return record


def folder(root, role):
    return Path(root) / str(role) / DIR


def _name(request_id, step):
    return str(request_id) + '.' + ('%02d' % int(step)) + '.json'


def save(root, role, record):
    """Write one step; never raises into the request path."""
    try:
        directory = folder(root, role)
        path = directory / _name(record['request_id'], record['step'])
        data = json.dumps(record, ensure_ascii=False, separators=(',', ':'))
        atomic_write_bytes(path, data.encode('utf-8'), mode=None, sync_parent=False)
        _prune(directory)
        return str(path)
    except Exception:
        return ''


def _files(directory):
    """Current snapshots use <request-id>.<step>.json. Leave other files alone."""
    files = []
    for path in directory.glob('*.*.json'):
        request_id, step = path.stem.rsplit('.', 1)
        if not step.isdecimal():
            continue
        try:
            files.append((path.stat().st_mtime_ns, request_id, path))
        except OSError:
            continue  # A concurrent save can prune a file during the scan.
    return sorted(files, key=lambda row: row[0], reverse=True)


def _prune(directory):
    kept = set()
    for _, request_id, path in _files(directory):
        if request_id in kept:
            continue
        if len(kept) < KEEP_REQUESTS:
            kept.add(request_id)
        else:
            try:
                path.unlink()
            except OSError:
                pass


def _read(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _steps(root, role, request_id):
    directory = folder(root, role)
    if not directory.is_dir() or not request_id:
        return []
    safe = str(request_id)
    if any(char in safe for char in '/\\*?[]'):
        return []
    rows = []
    for path in directory.glob(safe + '.*.json'):
        if path.stem.rpartition('.')[0] != safe or not path.stem.rpartition('.')[2].isdecimal():
            continue
        record = _read(path)
        if isinstance(record, dict) and record and str(record.get('request_id') or safe) == safe:
            rows.append({**record, 'request_id': safe})
    rows.sort(key=lambda item: item.get('step') or 0)
    return rows


def _sent(record):
    # Old records predate the flag and were real requests.
    return record.get('sent', True) is True


def for_request(root, role, request_id, *, include_unsent=False):
    steps = [row for row in _steps(root, role, request_id) if include_unsent or _sent(row)]
    return {'request_id': str(request_id), 'steps': steps} if steps else None


TRACE_SCAN_LIMIT = 400


def trace_steps(root, role, request_ids, *, run_id, limit=8):
    """Discover a run in recent role-local snapshots, including ids missing from other logs."""
    for _, request_id, path in _files(folder(root, role))[:TRACE_SCAN_LIMIT]:
        if limit <= 0:
            break
        record = _read(path)
        if not isinstance(record, dict) or not record or str(record.get('request_id') or request_id) != request_id:
            continue
        saved_run = record.get('autonomy_run_id')
        if saved_run != run_id and (saved_run or request_id not in request_ids):
            continue
        limit -= 1
        yield {**record, 'request_id': request_id}


def recent(root, role, limit=12, *, include_unsent=False, raw=False):
    files = _files(folder(root, role))
    grouped = {}
    for _, request_id, path in (files[:limit] if raw else files):
        if request_id not in grouped:
            if len(grouped) >= max(1, limit):
                continue
            grouped[request_id] = []
        grouped[request_id].append(path)
    rows = []
    for request_id, paths in grouped.items():
        records = [record for path in paths if isinstance(record := _read(path), dict) and record]
        if not records:
            continue
        sent = [item for item in records if _sent(item)]
        if not sent and not include_unsent:
            continue
        if raw:
            latest = (sent or records)[0]  # reports keep the newest persisted attempt
            rows.append({**latest, 'request_id': latest.get('request_id') or request_id})
            continue
        latest = max(sent or records, key=lambda item: item.get('step') or 0)
        rows.append({'request_id': request_id, 'kind': latest.get('kind'),
                     'model': latest.get('model'), 'created_at': latest.get('created_at'),
                     'estimated_tokens': max(int(item.get('estimated_tokens') or 0) for item in (sent or records)),
                     'steps': len(sent),
                     'unsent': sum(item.get('sent') is False for item in records),
                     'unknown': sum('sent' in item and item['sent'] is None for item in records)})
    return rows


def previous_request(root, role, record):
    files = _files(folder(root, role))
    cutoff = min((stamp for stamp, key, _ in files if key == record['request_id']), default=0)
    for stamp, _, path in files:
        if stamp >= cutoff:
            continue
        previous = _read(path)
        if previous and _sent(previous) and previous.get('kind') == record.get('kind'):
            return previous
    return None


def comparison(record, previous):
    before = _block_keys(previous.get('blocks', [])) if previous else {}
    for key in _block_keys(record.get('blocks', [])):
        before.pop(key, None)
    return {'request_id': previous['request_id'] if previous else None,
            'removed': [item.get('title') or item.get('label') for item in before.values()],
            'tools_changed': (record.get('tool_schema_sha256') != previous.get('tool_schema_sha256'))
                             if previous else None}


def _block_keys(blocks):
    counts, result = {}, {}
    for block in blocks:
        pair = (block.get('label'), block.get('role'))
        counts[pair] = counts.get(pair, 0) + 1
        result[(*pair, counts[pair])] = block
    return result


class TurnSnapshots:
    """Write model requests and the relationship decision for one conversation turn."""

    def __init__(self, chat, context, request_id, kind):
        self.chat = chat
        self.context = context
        self.request_id = request_id
        self.kind = kind

    def step(self, step, messages, tools, *, estimated_tokens, sent=True, cfg=None, message_ids=None):
        chat, context = self.chat, self.context
        try:
            systems = [context.labels[id(m)] for m in context.messages
                       if m.get('role') == 'system' and context.labels.get(id(m))]
            labels = turn_labels(messages, context.labels, systems)
            if step == 1 and context.relationship:
                self._relationship(sent and 'relationship_base' in labels)
            attempt = getattr(chat.memory, 'recall_attempt', None)
            refs = attempt(self.request_id) if callable(attempt) else None
            record = build(
                messages, labels, request_id=self.request_id, step=step, kind=self.kind,
                model=(cfg or context.cfg).provider.get('model'), sent=sent,
                message_ids=context.mids if message_ids is None else message_ids,
                autonomy_run_id=chat.bg.run_id if chat.bg else None,
                estimated_tokens=estimated_tokens,
                cache_prefix=len(context.head), trim_note=context.trim_note or '',
                memory_ids=refs if isinstance(refs, list) else chat.turn.memory_refs, tools=tools,
                created_at=now(), cfg=chat.cfg,
                sources=turn_sources(chat.cfg.id, chat.cfg.persona_path, chat.user_persona, getattr(chat.cfg, 'voice_style', None)),
                private_browser=lambda name: isinstance(name, str) and private_browser_tool(chat.mcp_services, name))
            save(chat.store.root, chat.cfg.id, record)
        except Exception:
            pass  # Diagnostics must never stop a request.

    def _relationship(self, sent):
        chat, base = self.chat, self.context.relationship
        shown = base['items'] if sent else []
        evidence = {k: base[k] for k in ('reason', 'dropped', 'cross_section_conflicts') if base.get(k)}
        evidence['injected_items'] = [item['id'] for item in shown]
        evidence['statuses'] = {item['id']: item['status'] for item in shown}
        debug = None if self.context.skip_recall else getattr(chat.memory, 'last_recall_debug', None)
        if isinstance(debug, dict):
            debug['relationship_base'] = evidence
        else:
            try:
                chat.store.append(f'{chat.cfg.id}/recall-diagnostics.jsonl', {
                    'time': now(), 'request_id': self.request_id, 'relationship_base': evidence})
            except (OSError, UserError):
                pass
