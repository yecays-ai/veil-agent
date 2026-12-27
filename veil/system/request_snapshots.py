"""Ticket 403: one file per model call with the exact blocks that went to the model.

A turn with tools makes several model requests. Every one is stored as <request_id>.<step>.json, so a
reply can be traced to the request that produced it and the earlier request plus tool results can be
inspected too. Snapshots are written before dispatch and never feed back into a request; a failure
here must not stop Peter from answering.

Text is capped per block, tool definitions are stored with the request, obvious secrets are replaced
before writing, and each record says whether anything was cut. The page shows that range instead of
claiming a byte-for-byte copy.
"""
import hashlib
import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path

from veil.chat.request_context import estimate_message_tokens, estimate_request_tokens, is_private_heart
from veil.core.agent_types import identity_text, UserError, now
from veil.system.diagnostics import redact_text
from veil.tools.tool_activity import PRIVATE_BROWSER_RESULT, private_browser_tool

KEEP_REQUESTS = 40
TOTAL_CHARS = 300000
BLOCK_CHARS = TOTAL_CHARS
TOOLS_CHARS = 120000
DIR = 'request-snapshots'

TITLES = {
    'identity.persona': '{character_name} 的人设',
    'identity.user': '你（{user_name}）的设定',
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
    try:
        from veil import prompts
        return prompts.entry(label).title
    except Exception:
        return label or '未标注'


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
    """The tool definitions as sent, with a size ceiling. Returns (tools, complete, bytes)."""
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
    size = len(json.dumps(tools, ensure_ascii=False))
    if size <= TOOLS_CHARS:
        return tools, True, size
    for item in tools:
        item['parameters'] = {'note': '参数结构过大，已省略'}
    size = len(json.dumps(tools, ensure_ascii=False))
    if size <= TOOLS_CHARS:
        return tools, False, size
    return tools[:40], False, len(json.dumps(tools[:40], ensure_ascii=False))


def _source(label):
    from veil import prompts
    data_sources = {
        'memory.learned': 'Brain 习得认知 · learned-context',
        'memory.experience': '近期经历 · experience-memory.jsonl + 当前记忆正文',
        'relationship_base': 'Brain 关系底座 · learned-context',
        'background': '本轮匹配的背景资料',
        'assistant': '本轮 assistant 消息与工具调用',
        'tool_result': '本轮实际工具返回',
        'tool_facts': 'tools.jsonl · 最近程序确认的工具执行事实',
        'recent_experiences': '近期经历投影 · 瞄一眼/弹幕/自主活动/花园/未送出念头',
    }
    if label in data_sources:
        return {'source': data_sources[label], 'instruction_id': None}
    entry = next((item for item in prompts.entries()
                  if item.id == label or (item.kind == 'marker' and item.marker == label)), None)
    if entry and entry.kind == 'text':
        overridden = prompts.store().overridden(entry.id)
        return {'source': ('persona/instructions/' if overridden else 'veil/prompts/defaults/') + entry.id + '.md',
                'overridden': overridden, 'instruction_id': entry.id if entry.editable else None}
    return {'source': ('程序生成 · ' + entry.site) if entry else '请求组装 · ' + (label or '未标注'),
            'instruction_id': None}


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
            elif name in ('footprints', 'check_phone'):
                private_results[call.get('id')] = '[手机活动已隐藏]'
            elif private_browser and private_browser(name):
                private_results[call.get('id')] = PRIVATE_BROWSER_RESULT
    for index, message in enumerate(messages):
        text = _text(message.get('content'))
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
        fingerprint = hashlib.sha256(json.dumps(message, ensure_ascii=False, sort_keys=True,
                                               default=str).encode('utf-8')).hexdigest()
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
                       'sha256': fingerprint, 'sent': bool(sent),
                       **_source(label), **((sources or {}).get(label) or {}),
                       'truncated': was_cut})
    tool_list, tools_complete, _ = _tools(tools)
    prefix_count = max(0, min(len(messages), int(cache_prefix or 0)))
    prefix_data = json.dumps(messages[:prefix_count], ensure_ascii=False, separators=(',', ':'), default=str)
    message_data = json.dumps(messages, ensure_ascii=False, separators=(',', ':'), default=str)
    tool_data = json.dumps(tools or [], ensure_ascii=False, separators=(',', ':'), default=str)
    record = {
        'version': 5,
        'sent': bool(sent),
        'request_id': str(request_id),
        'step': int(step),
        'kind': _safe(kind),
        'model': _safe(model),
        'created_at': created_at or datetime.now().astimezone().isoformat(timespec='seconds'),
        'message_ids': [str(item) for item in message_ids if item],
        'autonomy_run_id': _safe(autonomy_run_id),
        'estimated_tokens': int(estimated_tokens or 0),
        'cache_prefix': int(cache_prefix or 0),
        'cache_prefix_chars': sum(len(_text(item.get('content'))) for item in messages[:prefix_count]),
        'cache_prefix_bytes': len(prefix_data.encode('utf-8')),
        'cache_prefix_sha256': hashlib.sha256(prefix_data.encode('utf-8')).hexdigest(),
        'message_bytes': len(message_data.encode('utf-8')),
        'request_structure_bytes': len(message_data.encode('utf-8')) + len(tool_data.encode('utf-8')),
        'tool_schema_sha256': hashlib.sha256(tool_data.encode('utf-8')).hexdigest(),
        'module_chars': module_chars,
        'trim_note': _safe(trim_note or ''),
        'memory_ids': [str(item) for item in memory_ids if item],
        'tools': tool_list,
        'tools_complete': bool(tools_complete),
        'tools_bytes': len(tool_data.encode('utf-8')),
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
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / _name(record['request_id'], record['step'])
        temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
        data = json.dumps(record, ensure_ascii=False, separators=(',', ':'))
        with temporary.open('w', encoding='utf-8', newline='\n') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _prune(directory)
        return str(path)
    except Exception:
        return ''


def record_turn_step(chat, messages, tools, *, labels_for, request_id, step, kind, message_ids,
                     calibration, image_tokens, cache_prefix, sent, cfg=None):
    """Save diagnostics for this request without changing its outcome."""
    try:
        attempt = getattr(getattr(chat, 'memory', None), 'recall_attempt', None)
        refs = attempt(request_id) if callable(attempt) else None
        sources = turn_sources(
            chat.cfg.id, chat.cfg.persona_path, getattr(chat, 'user_persona', None),
            getattr(chat.cfg, 'voice_style', None))

        def private_browser(name):
            return isinstance(name, str) and private_browser_tool(getattr(chat, 'mcp_services', None), name)

        save(chat.store.root, chat.cfg.id, build(
            messages, labels_for(messages), request_id=request_id, step=step,
            kind=kind, model=(cfg or chat.cfg).provider.get('model'), message_ids=message_ids, sent=sent,
            autonomy_run_id=chat.bg.run_id if getattr(chat, 'bg', None) else None,
            estimated_tokens=estimate_request_tokens(messages, tools, calibration,
                                                     image_tokens=image_tokens),
            cache_prefix=cache_prefix, trim_note=chat.trim_note or '',
            memory_ids=refs if isinstance(refs, list) else (chat.turn.memory_refs if hasattr(chat, 'turn') else []), tools=tools,
            created_at=now(), sources=sources, cfg=chat.cfg,
            private_browser=private_browser))
    except Exception:
        pass


def record_relationship_selection(chat, request_id, sent_messages, labels, relationship,
                                  relationship_preselected_ids, memory_space, calibration, skip_recall):
    selected = relationship.get('items', [])
    actual_message = next((msg for msg, label in zip(sent_messages, labels)
                           if label == 'relationship_base'), None)
    injected = selected if actual_message is not None else []
    injected_ids = [item['id'] for item in injected]
    debug = (getattr(chat.memory, 'last_recall_debug', None)
             if not skip_recall else None)
    base_debug = {
        'chars': relationship.get('chars', 0) if injected else 0,
        'tokens': estimate_message_tokens([actual_message], calibration) if injected else 0,
        'stored_count': relationship.get('stored_count', 0),
        'active_count': relationship.get('active_count', 0),
        'active_items': list(relationship.get('active_items') or []),
        'preselected_items': relationship_preselected_ids,
        'selected_items': [item['id'] for item in selected],
        'injected_items': injected_ids,
        'items': injected_ids,
        'statuses': {item['id']: item['status'] for item in injected},
        'locked_items': [item['id'] for item in injected if item.get('locked')],
        'cross_section_conflicts': list(relationship.get('cross_section_conflicts') or []),
        'dropped': list(relationship.get('dropped') or []),
        'dropped_total': relationship.get('dropped_total', 0),
        'dropped_more': relationship.get('dropped_more', 0),
        'degraded': bool(relationship.get('degraded')),
        'reason': relationship.get('reason') or '',
        'space_tokens': memory_space,
    }
    try:
        if isinstance(debug, dict):
            debug['relationship_base'] = base_debug
        elif relationship:
            chat.store.append(f'{chat.cfg.id}/recall-diagnostics.jsonl', {
                'time': now(), 'request_id': request_id, 'relationship_base': base_debug})
    except (OSError, UserError):
        pass

def _request_of(path):
    return path.name.rsplit('.', 2)[0]


def _prune(directory):
    try:
        files = sorted(directory.glob('*.json'), key=lambda item: item.stat().st_mtime, reverse=True)
    except OSError:
        return
    keep = set()
    order = []
    for path in files:
        request_id = _request_of(path)
        if request_id not in order:
            order.append(request_id)
        if len(order) <= KEEP_REQUESTS:
            keep.add(path.name)
    for path in files:
        if path.name not in keep:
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
    filename = re.compile(re.escape(safe) + r'(?:\.[0-9]+)?\.json')
    rows = []
    # Match the complete ID: foo.1 must not be read as a step of foo if its record says otherwise.
    for path in directory.iterdir():
        if not filename.fullmatch(path.name):
            continue
        record = _read(path)
        if isinstance(record, dict) and record and str(record.get('request_id') or safe) == safe:
            rows.append({**record, 'request_id': safe})
    rows.sort(key=lambda item: item.get('step') or 0)
    return rows


def _sent(record):
    # Old records predate the flag and were real requests.
    return record.get('sent', True) is not False


def for_request(root, role, request_id, *, include_unsent=False):
    steps = [row for row in _steps(root, role, request_id) if include_unsent or _sent(row)]
    return {'request_id': str(request_id), 'steps': steps} if steps else None


def recent(root, role, limit=12, *, include_unsent=False, raw=False):
    files = sorted(((mtime, path) for path in folder(root, role).glob('*.json')
                    if (mtime := _mtime_ns(path)) is not None), key=lambda row: row[0], reverse=True)
    grouped = {}
    for _, path in (files[:limit] if raw else files):
        request_id = _request_of(path)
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
                     'steps': len(sent), 'unsent': len(records) - len(sent),
                     'blocks': len(latest.get('blocks') or []),
                     'truncated_blocks': sum(int(item.get('truncated_blocks') or 0) for item in sent),
                     'redacted': sum(int(item.get('redacted') or 0) for item in sent),
                     'complete': all(item.get('complete') for item in (sent or records))})
    return rows


def _mtime_ns(path):
    # Review P2-2: save() prunes old snapshots while a page may be listing them, so a file
    # seen by glob() can already be gone by the time we ask for its mtime. Skip it instead
    # of failing the whole snapshot request.
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def previous_request(root, role, record):
    """Find the preceding request once, including requests created within the same second."""
    directory = folder(root, role)
    current_paths = list(directory.glob(str(record['request_id']) + '.*.json'))
    stamps = {}
    for path in directory.glob('*.json'):
        stamp = _mtime_ns(path)
        if stamp is not None:
            stamps[path] = stamp
    cutoff = min((stamps[path] for path in current_paths if path in stamps), default=0)
    for path in sorted(stamps, key=stamps.get, reverse=True):
        if _request_of(path) == record.get('request_id') or stamps[path] >= cutoff:
            continue
        previous = _read(path)
        if previous and _sent(previous) and previous.get('kind') == record.get('kind'):
            return previous
    return None


def comparison(record, previous):
    before = _block_keys(previous.get('blocks', [])) if previous else {}
    changes = []
    for key, block in _block_keys(record.get('blocks', [])).items():
        old = before.pop(key, None)
        # Legacy snapshots have no original fingerprint; compare only their recorded range.
        same = (block['sha256'] == old['sha256'] if old and block.get('sha256') and old.get('sha256')
                else bool(old) and block.get('text') == old.get('text'))
        changes.append('无上一轮' if previous is None else '新增' if old is None else '未变' if same else '变化')
    return {'request_id': previous['request_id'] if previous else None, 'changes': changes,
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

    def __init__(self, context, request_id, kind, *, write_step, write_relationship):
        self.write_step, self.write_relationship = write_step, write_relationship
        self.context = context
        self.request_id = request_id
        self.kind = kind
        self.saved_relationship = False
        self.system_labels = [context.labels[id(message)] for message in context.messages
                              if message.get('role') == 'system' and context.labels.get(id(message))]

    def labels_for(self, messages):
        return turn_labels(messages, self.context.labels, self.system_labels)

    def step(self, step, messages, tools, sent=True, cfg=None, message_ids=None):
        context = self.context
        self.write_step(
            messages, tools, labels_for=self.labels_for, request_id=self.request_id,
            step=step, kind=self.kind, message_ids=context.mids if message_ids is None else message_ids, calibration=context.calibration,
            image_tokens=context.image_tokens, cache_prefix=len(context.head), sent=sent, cfg=cfg or context.cfg)

    def save_relationship(self, messages=()):
        if self.saved_relationship:
            return
        self.saved_relationship = True
        context = self.context
        self.write_relationship(
            self.request_id, messages, self.labels_for(messages), context.relationship,
            context.relationship_preselected_ids, context.memory_space, context.calibration, context.skip_recall)

    def tool_step(self, step, messages, tools, cfg, *, message_ids=None):
        self.step(step, messages, tools, cfg=cfg, message_ids=message_ids)
        self.save_relationship(messages)
