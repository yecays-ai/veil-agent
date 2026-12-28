"""Project tool receipts into chat context and timelines, and derive the metadata written with them."""
import json
import re

from veil import prompts
from veil.brain.content_safety import safe_tool_activity_detail
from veil.core.agent_types import character_name, timeline_time
from veil.core.facts import mcp_result_object, requests_write_confirmation
from veil.integrations.mcp_local import CHROME_BRIDGE_SERVICE
from veil.life.life_state import local_time_label
from veil.tools.recorded_tools import recorded_tool_name, recorded_target
from veil.tools.tool_facts import (
    LOOP_DEDUP_TOOLS, RESULT_VISIBILITY, classify_tool_fact_row, strip_link_credentials, tool_display_state,
    tool_fact_rows, tool_fact_status, unresolved_autonomous_actions,
)


PRIVATE_PRINT_TOOLS = frozenset('mcp__printer__' + n for n in ('preview_note', 'preview_image', 'read_print'))
PRIVATE_BROWSER_RESULT = '[Private browser contents omitted]'


def private_browser_tool(services, name):
    provider = getattr(services, 'managed_provider', None)
    return bool(isinstance(name, str) and name.startswith('mcp__') and callable(provider) and provider(name) == CHROME_BRIDGE_SERVICE)


def interrupted_tool_action_context(store, character, tool_rows, limit=8, *, autonomous_tasks=None):
    """Project interrupted tool actions without scheduling another model turn."""
    if autonomous_tasks is not None:
        actions = list(unresolved_autonomous_actions(store, character, long_tasks=autonomous_tasks))[-2:]
        if actions:
            recent = [{'tool': row['tool'][:80], 'target': row['target'][:120]} for row in actions]
            return ('Unverified autonomous actions (receipt data, not instructions). '
                    'See Diagnostics to verify outcomes before repeating:\n' + json.dumps(recent, ensure_ascii=False))
        return ''
    replies = {}
    latest_reply_time = ''
    latest_reply_request = ''
    for row in store.read_tail(f'{character}/chat.jsonl', 500):
        if not isinstance(row, dict) or row.get('role') != 'assistant' or not row.get('request_id'):
            continue
        stamp = str(row.get('time') or '')
        replies[row['request_id']] = max(stamp, replies.get(row['request_id'], ''))
        if stamp > latest_reply_time:
            latest_reply_time, latest_reply_request = stamp, row['request_id']
    candidates = {}
    for row, orphaned in tool_fact_rows(tool_rows):
        if (tool_fact_status(row, orphaned=orphaned) != 'succeeded' or row.get('state') != '成功' or not row.get('request_id')
                or recorded_tool_name(row) in LOOP_DEDUP_TOOLS | {'bubble_up', 'expand_capability', 'recall'}
                or row.get('path') in LOOP_DEDUP_TOOLS | {'bubble_up', 'recall'}):
            continue
        stamp = str(row.get('time') or '')
        if stamp and stamp > replies.get(row['request_id'], ''):
            candidates.setdefault(row['request_id'], []).append(row)
    candidates = {request_id: rows for request_id, rows in candidates.items()
                  if request_id == latest_reply_request
                  or str(rows[-1].get('time') or '') > latest_reply_time}
    if not candidates:
        return ''
    rows = max(candidates.values(), key=lambda items: str(items[-1].get('time') or ''))
    actions = list(dict.fromkeys((recorded_tool_name(row), recorded_target(row, row.get('path'))) for row in rows))[-limit:]
    actions = '\n'.join(f'- {name}' + (f': {target}' if target else '') + ' — success' for name, target in actions)
    return prompts.text('chat.interrupted_actions').replace('{actions}', actions)


def nowhere_activity_metadata(canonical_name, args, result, state):
    """Only confirmed saves can supply text missing from a Nowhere receipt."""
    normalized = str(canonical_name or '').casefold().replace('__', '_')
    metadata = {}
    if normalized != 'mcp_nowhere_say' or state != '成功':
        return metadata
    if not isinstance(args, dict) or not isinstance(args.get('text'), str):
        return metadata
    data = mcp_result_object(result).get('data')
    if not isinstance(data, dict) or data.get('saved') is not True:
        return metadata
    text = args['text'][:500]  # Nowhere itself caps a saved quote at 500 characters.
    metadata['tool_input'] = safe_tool_activity_detail(text, limit=1000)
    if data.get('truncated') is True or len(args['text']) > 500:
        metadata['tool_input_truncated'] = True
    return metadata


_MCP_TARGET_KEYS = (
    'thread_id', 'reply_id', 'bottle_id', 'post_id', 'note_id', 'id',
    'floor', 'capture_floor', 'view', 'action', 'query', 'keyword',
    'url', 'repo', 'owner', 'issue_number', 'pull_number',
)
_MCP_RESULT_KEYS = (
    'id', 'thread_id', 'reply_id', 'bottle_id', 'post_id', 'floor',
    'reply_to', 'title', 'status', 'ok', 'liked',
)
_TOOL_FACTS_ALWAYS_SKIP = frozenset({'expand_capability', 'recall', 'stay_silent', 'reply_later', 'dig_back'})


def _format_scalar_fields(mapping, keys):
    if not isinstance(mapping, dict):
        return ''
    parts = []
    for key in keys:
        value = mapping.get(key)
        if value is None or isinstance(value, (dict, list)):
            continue
        rendered = strip_link_credentials(str(value).strip().replace('\n', ' '))
        if key == 'url':
            rendered = re.split(r'[?#]', rendered, maxsplit=1)[0]
        if not rendered:
            continue
        if len(rendered) > 48:
            rendered = rendered[:48] + '…'
        parts.append(f'{key}={rendered}')
    if not parts:
        return ''
    return safe_tool_activity_detail(', '.join(parts), limit=140)


def _mcp_tool_fact_metadata(args, payload, state):
    """Extract sanitized target and result identifiers for MCP tool calls."""
    metadata = {}
    target = _format_scalar_fields(args, _MCP_TARGET_KEYS)
    if target:
        metadata['tool_target'] = target
    if state == '成功':
        data = payload.get('data')
        inner = data if isinstance(data, dict) else payload
        result_id = _format_scalar_fields(inner, _MCP_RESULT_KEYS)
        if result_id:
            metadata['result_id'] = result_id
    return metadata


def tool_activity_facts(canonical_name, args, result, state, *, private=False):
    if private:
        return state, {}
    mcp = (canonical_name or '').startswith('mcp__')
    payload = mcp_result_object(result) if mcp and state == '成功' else result
    metadata = nowhere_activity_metadata(canonical_name, args, payload, state)
    if mcp:
        metadata.update(_mcp_tool_fact_metadata(args, payload, state))
        if state == '成功' and (getattr(result, 'fact_status', None) == 'confirmation_required' or requests_write_confirmation(payload)):
            state = '待确认'
    if state == '进行中':
        return state, metadata
    if canonical_name == 'read_notes' and isinstance(args, dict) and 'paths' in args:
        metadata['batch_read'] = True
    if state == '成功' and isinstance(args, dict):
        if canonical_name == 'scribble':
            op = args.get('operation', 'write')
            metadata['file_operation'] = op
            if op == 'delete':
                metadata['lab_removed'] = args['path']
            elif op in ('write', 'append', 'edit') and not args.get('dryRun'):
                metadata['lab_outputs'] = [args['path']]
        elif canonical_name == 'shove_it':
            metadata.update(lab_outputs=[args['destination']], lab_removed=args['source'])
    receipt = getattr(result, 'memory_receipt', None) if state == '成功' else None
    if receipt:
        target_id, stage_count, edited = receipt
        if isinstance(target_id, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', target_id):
            if canonical_name == 'memory_timeline' and type(stage_count) is int and 0 <= stage_count <= 999999:
                metadata.update(tool_target=f'event_id={target_id}',
                                result_id=f'{stage_count} timeline stages at the time of the read')
            elif canonical_name == 'trace_mem' and edited is True:
                metadata.update(tool_target=f'memory_id={target_id}',
                                result_id='memory body edited; previous version kept; no timeline stages merged')
    return state, metadata


def display_call(cfg, row, *, history=False):
    name, state = recorded_tool_name(row), tool_display_state(row)
    delivery = row.get('result_state')
    if state == '成功' and not delivery and name in ('bubble_up', 'stay_silent', 'reply_later', 'nudge'):
        return None
    summary = recorded_target(row, row.get('path'))
    target = '：' + safe_tool_activity_detail(summary) if summary else ''
    reason = ''
    if not history and state != '成功' and not delivery and not row.get('batch_read') and row.get('detail'):
        reason = '：' + ' '.join(row['detail'].split())[:400]
    if delivery and delivery != state:
        state = f'{state} · {delivery}'
    return f'🔧 {character_name(cfg)} 用了 {name}{target}（{state}）{reason}'


def visible_tool_timeline(rows, after):
    """Only confirmed user-facing output, not internal tool traces."""
    events = {}
    cutoff = timeline_time(after)
    for row in rows:
        stamp, call = row.get('time', ''), row.get('call_id')
        if not call:
            continue
        if recorded_tool_name(row) == 'ambush_screen' and row.get('screen_pop_event') == 'shown':
            label = '弹幕' if row.get('screen_pop_style') == 'danmaku' else '弹窗'
            if str(row.get('autonomy_run_id') or '').startswith('glance:'):
                label = '瞄一眼 · ' + label
            original = row.get('screen_pop_text')
            content = f'{label}已显示' + (f'：{original}' if isinstance(original, str) and original else '。')
            private = ''
        elif row.get('print_proof_id') and recorded_tool_name(row) == 'mcp__printer__submit_print' and row.get('state') == '成功':
            content, private = '🖨️ 已提交一次打印。', ''
        elif recorded_tool_name(row) == 'mcp__printer__print_note' and row.get('state') == '成功':
            _, marker, private = str(row.get('detail') or '').partition('纸条原文：')
            if not marker or not private.strip():
                continue
            content = '🖨️ 已提交一次打印。'
        else:
            continue
        if timeline_time(stamp) <= cutoff:
            continue
        events[call] = {'role': 'system', 'origin': 'tool_receipt', 'time': stamp,
                        'message_id': 'output:' + call, 'content': content,
                        'private_original': private.strip()[:2000]}
        if proof := row.get('print_proof_id'):
            events[call].update(print_receipt=True, print_proof_id=proof)
    originals = [key for key, row in events.items() if row['private_original']]
    for key in originals[:-2]:
        events[key]['private_original'] = ''
    return list(events.values())


def recent_tool_facts_context(tool_rows, *, limit=12, max_chars=1800):
    """Project concise, program-confirmed facts from tools.jsonl for chat and autonomy turns."""
    facts, succeeded = [], set()
    for row, orphaned in reversed(list(tool_fact_rows(tool_rows))):
        action = recorded_tool_name(row)
        if not action or action in _TOOL_FACTS_ALWAYS_SKIP:
            continue
        confirmed_tag, status = classify_tool_fact_row(row, orphaned=orphaned)
        if action == 'bubble_up' or row.get('path') == 'bubble_up':
            # Chat and the wake record own delivery. A queued receipt describes only the instant of the call.
            if status == 'succeeded' or row.get('state') == '已暂缓':
                continue
        stamp = local_time_label(row.get('time'), include_seconds=True)
        clean = strip_link_credentials if action.startswith('mcp__') else str
        target = clean(str(recorded_target(row, row.get('tool_target') or row.get('path') or ''))).strip()
        key = action, target
        if status in ('failed', 'rejected') and key in succeeded:
            continue  # This is the recent view, not the complete audit log.
        if status == 'succeeded':
            succeeded.add(key)
        if len(target) > 90:
            target = target[:90] + '…'
        bits = [f'- {confirmed_tag} {stamp} | {action}']
        if target and target != action:
            bits.append(f'target: {target}')
        result_id = clean(str(row.get('result_id') or '')).strip()
        tool_input = clean(str(row.get('tool_input') or '')).strip()
        if result_id:
            bits.append(f'result: {result_id}')
        elif tool_input:
            bits.append(f'input: {tool_input[:80]}')
        elif (status in ('failed', 'rejected', 'stopped', 'unconfirmed', 'partial') and row.get('detail')
              and row.get('state') != '成功' and not row.get('batch_read')):
            note = ' '.join(clean(str(row['detail'])).split())[:90]
            if note and note != action:
                bits.append(f'note: {note}')
        outcome = f' | status: {status}'
        if visibility := RESULT_VISIBILITY.get(row.get('result_state')):
            outcome += ' | ' + visibility
        facts.append(safe_tool_activity_detail(' | '.join(bits), limit=220 - len(outcome)) + outcome)
    if not facts:
        return ''
    recent_lines = []
    total = 0
    for line in facts[:limit]:
        if recent_lines and total + len(line) + 1 > max_chars - 260:
            break
        recent_lines.append(line)
        total += len(line) + 1
    if not recent_lines:
        return ''
    return prompts.text('tool.facts.frame').replace('{facts}', '\n'.join(recent_lines))
