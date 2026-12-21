"""Read and write role-local tool receipts, including incomplete calls."""
from collections import deque
import json
import re
from urllib.parse import urlsplit, urlunsplit

from veil import prompts
from veil.brain.content_safety import safe_tool_activity_detail
from veil.core.agent_types import UserError, now as clock, timeline_time
from veil.core.facts import UNCONFIRMED_STATES, autonomy_tool_refs, stable_hash, tool_arguments_hash
from veil.life.life_state import local_time_label

DEFAULT_RESULT_BYTES = 8192
_CONFIRMED_EFFECTS = {'成功', '已核实执行'}
_UNCERTAIN_EFFECTS = {'结果未确认', '部分完成'}

# Only deterministic read-only tools are compacted when a repeat returns the exact same result.
# Every call still executes, so a changed file/window/page is never hidden behind a stale cache.
LOOP_DEDUP_TOOLS = frozenset({
    'read_text_file', 'read_multiple_files', 'list_directory', 'list_directory_with_sizes',
    'directory_tree', 'search_files', 'get_file_info', 'lab_file_digest', 'stickers',
    'memory_read', 'memory_catalog', 'memory_history', 'autonomy_history', 'capability_history',
    'long_task_status', 'check_the_quest', 'read_the_notes', 'search_chat_history',
    'github_read',
})


def _clip_result(text, limit):
    raw = text.encode('utf-8')
    if len(raw) <= limit:
        return text
    note = '\n…(cut; narrow the query)'.encode('utf-8')
    return (raw[:max(0, limit - len(note))].decode('utf-8', 'ignore').rstrip()
            + note[:limit].decode('utf-8', 'ignore'))


def _classify_tool_fact_row(row, *, orphaned=False):
    if orphaned:
        return '[unconfirmed]', 'unconfirmed'
    state = str(row.get('state') or '')
    result_state = str(row.get('result_state') or '')
    detail = str(row.get('detail') or '')
    if state == '成功':
        # Long confirmation guidance may have been truncated when written to the audit log.
        if re.match(r'^\{\s*"status"\s*:\s*"write_confirmation_required"', detail):
            return '[confirmed]', 'not executed (confirmation requested)'
        if result_state in ('已截断', '结果过长'):
            return '[confirmed]', 'partial'
        return '[confirmed]', 'succeeded'
    if state == '已存在':
        return '[confirmed]', 'succeeded'
    if state in ('已降级', '已暂缓', '部分完成'):
        return '[confirmed]', 'partial'
    if state == '已停止':
        return '[confirmed]', 'stopped'
    if state in UNCONFIRMED_STATES:
        return '[unconfirmed]', 'unconfirmed'
    if state in ('已核实执行', '已核实未执行'):
        return '[confirmed]', 'executed (verified by user)' if state == '已核实执行' else 'not executed (verified by user)'
    if state == '出错' and ('执行结果未知' in detail or 'outcome was not recorded' in detail.lower()):
        return '[unconfirmed]', 'unconfirmed'
    return '[confirmed]', 'failed'


def lab_files_changed(tools, canonical_name):
    direct = {'write_file', 'append_file', 'create_directory', 'move_lab_file', 'edit_file', 'delete_file'}
    files = []
    for item in tools:
        name = item.get('canonical_name') or canonical_name(item.get('tool'))
        if item.get('state') in ('成功', '部分完成'):
            files.extend(path for path in item.get('lab_outputs', ()) if isinstance(path, str))
        if name in direct and item.get('state') == '成功':
            files.append(item['path'])
    return list(dict.fromkeys(files))


def tool_call_groups(rows, legacy_id=None):
    calls = {}
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get('tool'), str) or not row['tool']:
            continue
        call_id = row.get('call_id')
        if not isinstance(call_id, str) or not call_id:
            call_id = legacy_id(row) if legacy_id else index
        calls.setdefault((row.get('request_id'), call_id), []).append(row)
    return calls.items()


def tool_call_outcome(rows):
    start, terminal = {}, {}
    for row in rows:
        state = row.get('state')
        if state == '进行中':
            start = row
        elif state:
            terminal = row
    outcome = {**start, **terminal}
    if outcome.get('state') in UNCONFIRMED_STATES:
        outcome['state'] = '结果未确认'
    return outcome, not terminal


def tool_fact_rows(rows):
    """Pair start and outcome; keep pre-execution metadata when the outcome is absent."""
    for _, call in tool_call_groups(rows):
        outcome, orphaned = tool_call_outcome(call)
        if outcome:
            yield outcome, orphaned


def interrupted_wake_tools(rows, wake_id):
    evidence = [row for row in rows if row.get('autonomy_run_id') == wake_id]
    required = ('tool', 'path', 'state')
    if any(not all(isinstance(row.get(key), str) for key in required) for row in evidence):
        raise UserError('中断任务的工具记录损坏，请保留 data 文件夹。')
    tools = []
    for row, orphaned in tool_fact_rows(evidence):
        item = {key: row[key] for key in required}
        item.update(autonomy_tool_refs(row))
        if orphaned:
            item['state'] = '结果未确认'
        if row.get('result_state') in ('结果过长', '已截断'):
            item['result_state'] = row['result_state']
        if isinstance(row.get('lab_outputs'), list):
            item.update(lab_outputs=row['lab_outputs'], canonical_name=row.get('canonical_name'))
        tools.append(item)
    return tools


def autonomous_action_receipts(store, character):
    """Read the business tool ledger, including outcomes outside the prompt's recent window."""
    rows = (row for row in store.read_incremental(f'{character}/tools.jsonl')
            if isinstance(row, dict) and row.get('autonomy_run_id'))
    yield from side_effect_receipts(rows)


def side_effect_receipts(rows):
    from veil.tools.tool_access import SIDE_EFFECT_TOOLS, WINDOWS_WRITES

    for row, orphaned in tool_fact_rows(rows):
        name = row.get('canonical_name') or row['tool']
        if name in WINDOWS_WRITES or row.get('side_effect', name in SIDE_EFFECT_TOOLS or name.startswith('mcp__')):
            state = row.get('state')
            if orphaned or state in _CONFIRMED_EFFECTS or state in _UNCERTAIN_EFFECTS:
                yield row, orphaned or state not in _CONFIRMED_EFFECTS


def _target_hash(target):
    from veil.autonomy.long_tasks import LongTaskStore

    return stable_hash(LongTaskStore._normalized_target(target)) if target else None


def autonomous_receipt_metadata(name, target, autonomy):
    return {'target_hash': _target_hash(target)} if autonomy and target != name else {}


def _pending_receipts(store, character, active_run, *, include_foreground=False):
    """Only pending, attributable calls are eligible for user verification."""
    if include_foreground:
        yield from _foreground_receipts(store, character)
    for row, uncertain in autonomous_action_receipts(store, character):
        if (uncertain and row.get('autonomy_run_id') != active_run
                and row.get('request_id') and row.get('call_id')):
            yield row


def _legacy_pending(store, character):
    from veil.autonomy.long_tasks import LongTaskStore

    for row in LongTaskStore(store, character).legacy_unknown_actions():
        yield {'request_id': row['request_id'], 'call_id': row['call_id'],
               'time': row['time'], 'tool': row['tool'], 'path': row['target'], 'side_effect': True}


def _verification_view(row):
    return {'request_id': row['request_id'], 'call_id': row['call_id'], 'time': row.get('time'),
            'tool': row.get('canonical_name') or row['tool'],
            'target': safe_tool_activity_detail(row.get('tool_target') or row.get('path') or '', limit=180)}


def unresolved_autonomous_actions(store, character, active_run=None, *, recent_limit=None):
    yield from map(_verification_view, _legacy_pending(store, character))
    current = map(_verification_view, _pending_receipts(store, character, active_run))
    yield from current if recent_limit is None else deque(current, maxlen=recent_limit)


def _foreground_receipts(store, character):
    rows = (row for row in store.read_incremental(f'{character}/tools.jsonl')
            if isinstance(row, dict) and row.get('foreground_unknown') is True)
    for row, orphaned in tool_fact_rows(rows):
        if (not orphaned and row.get('side_effect') is True and row.get('request_id') and row.get('call_id')
                and row['state'] in ('出错', '结果未确认', '部分完成')):
            yield row


def unresolved_foreground_actions(store, character):
    return map(_verification_view, _foreground_receipts(store, character))


def append_tool_receipt(store, character, row):
    """Save evidence from the execution, verification, or display that produced it."""
    store.append(f'{character}/tools.jsonl', row)
    return row


def verify_autonomous_action(store, character, request_id, call_id, outcome, evidence, *,
                             active_run=None, allow_foreground=False):
    states = {'executed': '已核实执行', 'not_executed': '已核实未执行'}
    evidence = safe_tool_activity_detail(evidence, limit=400).strip() if isinstance(evidence, str) else ''
    if outcome not in states or not evidence:
        raise UserError('请填写目标核实依据，并选择已执行或未执行。')
    with store.mutex:
        pending = (_legacy_pending(store, character) if request_id.startswith('legacy-long-task:') else
                   _pending_receipts(store, character, active_run, include_foreground=allow_foreground))
        for row in pending:
            if (row['request_id'], row['call_id']) == (request_id, call_id):
                append_tool_receipt(store, character, {**row, 'state': states[outcome], 'time': clock(),
                                                       'detail': evidence, 'verified_by': 'user'})
                return True
    return False


def requires_replay_guard(name, arguments, side_effect):
    from veil.chat.stickers import sticker_write_requested
    from veil.tools.tool_access import replay_has_side_effect

    if name == 'stickers':
        return sticker_write_requested(arguments)
    return replay_has_side_effect(name, side_effect)


def replay_receipt(facts, names, arguments_hash, *, recovering=False):
    """Find durable evidence that blocks another dispatch of the same side effect."""
    states = _CONFIRMED_EFFECTS | _UNCERTAIN_EFFECTS | {'进行中', '已停止'}
    if not recovering:
        states -= {'成功', '部分完成', '已停止'}
    return next((row for row, _ in facts
                 if (row.get('canonical_name') or row['tool']) in names
                 and row.get('arguments_hash') == arguments_hash and row['state'] in states), None)


def action_replay_guard(store, character, long_tasks, *, autonomy, task_id, prior_request_id,
                        parent_request_id, parent_message_id, current_rows, model_switched):
    """Use one interpretation of persisted receipts at retries, fallbacks and restarts."""
    ledger = f'{character}/tools.jsonl'
    prior = []
    if not autonomy and (prior_request_id or parent_message_id):
        rows = (row for row in store.read_incremental(ledger) if isinstance(row, dict) and row.get('call_id') and (
            (prior_request_id and prior_request_id in (row.get('request_id'), row.get('retry_of_request_id')))
            or (parent_message_id and (row.get('request_id') == parent_request_id
                                       or row.get('regeneration_parent_message_id') == parent_message_id))))
        prior = list(tool_fact_rows(rows))
    latest = store.read_tail(f'{character}/autonomy.jsonl', 1) if autonomy else []
    recent = latest[0] if latest else {}
    interrupted = recent.get('started_at') if recent.get('result') in ('部分完成', '被打断', '失败') else None
    previous_finished = timeline_time(recent.get('finished_at'))
    autonomous_receipts = None

    def guard(name, arguments, canonical_name, target):
        nonlocal autonomous_receipts
        if long_tasks and target:
            from veil.tools.host_files import host_file_operation

            try:
                legacy_name, _ = host_file_operation(canonical_name, arguments)
            except ValueError:
                legacy_name = canonical_name
            if refusal := long_tasks.legacy_replay_refusal(legacy_name, target):
                return refusal
        arguments_hash = tool_arguments_hash(json.dumps(arguments))
        names = (canonical_name, name)

        def matches(row):
            return (row.get('canonical_name') or row.get('tool')) in names

        if autonomy:
            if autonomous_receipts is None:
                autonomous_receipts = list(autonomous_action_receipts(store, character))
            target_hash = _target_hash(target)
            current = list(side_effect_receipts(current_rows))
            active_requests = {row.get('request_id') for row, _ in current}
            for row, uncertain in reversed(autonomous_receipts + current):
                if not matches(row):
                    continue
                same_args = row.get('arguments_hash') == arguments_hash
                same_target = target_hash and row.get('target_hash') == target_hash
                in_task = task_id and row.get('task_id') == task_id
                in_request = row.get('request_id') in active_requests
                # Confirmed notification polling is safe in a fresh wake.
                from_interruption = (interrupted and row.get('autonomy_run_id') == interrupted
                                     and canonical_name != 'mcp__galatea_garden__list_notifications')
                recently_verified = (row.get('verified_by') in ('user', 'readback')
                                     and timeline_time(row.get('time')) > previous_finished)
                if uncertain:
                    blocked = (in_request or in_task or not row.get('task_id')) and (same_args or same_target)
                else:
                    blocked = same_args and (in_task or from_interruption or in_request or recently_verified)
                if blocked:
                    evidence = safe_tool_activity_detail(row.get('tool_target') or row.get('path') or name)
                    return f'An earlier autonomous operation on {evidence} was completed or is unverified. Check its receipt; do not replay.'
            return None

        switched = model_switched() if callable(model_switched) else model_switched
        if replay_receipt(tool_fact_rows(current_rows), names, arguments_hash, recovering=switched):
            return ('This side effect already completed or has an unconfirmed outcome in this '
                    'turn; verify or reuse the recorded receipt instead of replaying it.')
        if row := replay_receipt(prior, names, arguments_hash, recovering=True):
            return ('This side effect was already completed or has an unconfirmed outcome in an '
                    'earlier attempt; check the recorded result before doing anything else. '
                    + str(row.get('detail') or row.get('path') or '')[:600])
        return None

    return guard


def verified_not_executed(store, character, checkpoint_request_id, item, arguments):
    request_id = item.get('request_id') or checkpoint_request_id
    call_id = item.get('call_id')
    args_hash = tool_arguments_hash(json.dumps(arguments))
    rows = (row for row in store.read_incremental(f'{character}/tools.jsonl')
            if isinstance(row, dict) and row.get('request_id') == request_id and row.get('call_id')
            and row.get('tool') == item['tool'] and (call_id is None or row['call_id'] == call_id))
    matches = [row for row, orphaned in tool_fact_rows(rows)
               if not orphaned and row.get('arguments_hash') == args_hash]
    # A legacy checkpoint has no call ID. Never choose between repeated calls.
    return (len(matches) == 1 and matches[0].get('verified_by') == 'user'
            and matches[0]['state'] == '已核实未执行')


def interrupted_tool_action_context(store, character, tool_rows, limit=8, *, autonomy=False):
    """Project interrupted tool actions without scheduling another model turn."""
    if autonomy:
        actions = list(unresolved_autonomous_actions(store, character))[-2:]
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
    for row in tool_rows:
        if (not isinstance(row, dict) or row.get('state') != '成功' or not row.get('request_id')
                or row.get('path') in LOOP_DEDUP_TOOLS | {'send_message', 'breath_search'}
                or row.get('tool') in LOOP_DEDUP_TOOLS | {'expand_capability', 'breath_search'}):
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
    rows = list({(row.get('tool'), row.get('path')): row for row in rows}.values())[-limit:]
    actions = '\n'.join('- ' + str(row.get('tool')) + ': ' + str(row.get('path') or row.get('tool'))
                        + ' — success' for row in rows)
    return prompts.text('chat.interrupted_actions').replace('{actions}', actions)


def _result_object(result):
    try:
        parsed = json.loads(result) if isinstance(result, str) else result
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def nowhere_activity_metadata(canonical_name, logged_name, args, result, state):
    """Add optional Nowhere display metadata to the existing role-scoped tool ledger.

    Aliased MCP tools keep their canonical name for display. The upstream ``say``
    result only acknowledges the save; it does not echo the submitted text, so
    preserve that input only after Nowhere confirms it was saved.
    """
    normalized = str(canonical_name or '').casefold().replace('__', '_')
    if not normalized.startswith('mcp_nowhere_'):
        return {}
    metadata = {}
    if logged_name and logged_name != canonical_name:
        metadata['canonical_tool'] = canonical_name
    if normalized != 'mcp_nowhere_say' or state != '成功':
        return metadata
    if not isinstance(args, dict) or not isinstance(args.get('text'), str):
        return metadata
    data = _result_object(result).get('data')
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
_TOOL_FACTS_ALWAYS_SKIP = frozenset({'expand_capability', 'breath_search', 'stay_silent', 'reply_later', 'search_chat_history'})


_HTTP_LINK = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)


def _without_link_credentials(text):
    """Keep the useful location, not URL credentials, in tool metadata."""
    def clean(match):
        try:
            link = urlsplit(match[0])
        except ValueError:
            return '[link omitted]'
        return urlunsplit((link.scheme, link.netloc.rsplit('@', 1)[-1], link.path, '', ''))

    return _HTTP_LINK.sub(clean, text)


def _format_scalar_fields(mapping, keys):
    if not isinstance(mapping, dict):
        return ''
    parts = []
    for key in keys:
        value = mapping.get(key)
        if value is None or isinstance(value, (dict, list)):
            continue
        rendered = _without_link_credentials(str(value).strip().replace('\n', ' '))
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


def mcp_tool_fact_metadata(canonical_name, logged_name, args, result, state):
    """Extract sanitized target and result identifiers for MCP tool calls."""
    name = str(canonical_name or '')
    if not name.startswith('mcp__'):
        return {}
    metadata = {}
    if logged_name and logged_name != canonical_name:
        metadata['canonical_tool'] = canonical_name
    target = _format_scalar_fields(args, _MCP_TARGET_KEYS)
    if target:
        metadata['tool_target'] = target
    if state == '成功':
        payload = _result_object(result)
        data = payload.get('data')
        result_id = _format_scalar_fields(data if isinstance(data, dict) else payload, _MCP_RESULT_KEYS)
        if result_id:
            metadata['result_id'] = result_id
    return metadata


def tool_activity_metadata(canonical_name, logged_name, args, result, state, *, private=False):
    if private:
        args, result = {}, None
    payload = _result_object(result) if state == '成功' and (canonical_name or '').startswith('mcp__') else result
    metadata = nowhere_activity_metadata(canonical_name, logged_name, args, payload, state)
    metadata.update(mcp_tool_fact_metadata(canonical_name, logged_name, args, payload, state))
    if canonical_name == 'read_text_file' and isinstance(args, dict) and 'paths' in args and state == '成功':
        metadata['batch_read'] = True
    receipt = getattr(result, 'memory_receipt', None) if state == '成功' else None
    if receipt:
        target_id, stage_count, edited = receipt
        if isinstance(target_id, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', target_id):
            if canonical_name == 'memory_timeline' and type(stage_count) is int and 0 <= stage_count <= 999999:
                metadata.update(tool_target=f'event_id={target_id}',
                                result_id=f'{stage_count} timeline stages at the time of the read')
            elif canonical_name == 'trace' and edited is True:
                metadata.update(tool_target=f'memory_id={target_id}',
                                result_id='memory body edited; previous version kept; no timeline stages merged')
    return metadata


def visible_tool_timeline(rows, after):
    """Only confirmed user-facing output, not internal tool traces."""
    events = {}
    cutoff = timeline_time(after)
    for row in rows:
        stamp, call = row.get('time', ''), row.get('call_id')
        if not call:
            continue
        if row.get('tool') == 'screen_pop' and row.get('screen_pop_event') == 'shown':
            label = '弹幕' if row.get('screen_pop_style') == 'danmaku' else '弹窗'
            if str(row.get('autonomy_run_id') or '').startswith('glance:'):
                label = '瞄一眼 · ' + label
            original = row.get('screen_pop_text')
            content = f'{label}已显示' + (f'：{original}' if isinstance(original, str) and original else '。')
            private = ''
        elif (row.get('canonical_name') or row.get('tool')) == 'mcp__printer__print_note' and row.get('state') == '成功':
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
    originals = [key for key, row in events.items() if row['private_original']]
    for key in originals[:-2]:
        events[key]['private_original'] = ''
    return list(events.values())


def recent_tool_facts_context(tool_rows, *, limit=12, max_chars=1800):
    """Project concise, program-confirmed facts from tools.jsonl for chat and autonomy turns."""
    facts, succeeded = [], set()
    for row, orphaned in reversed(list(tool_fact_rows(tool_rows))):
        action = str(row.get('canonical_name') or row.get('canonical_tool') or row.get('tool') or '')
        if not action or action in _TOOL_FACTS_ALWAYS_SKIP:
            continue
        confirmed_tag, status = _classify_tool_fact_row(row, orphaned=orphaned)
        if status == 'succeeded' and (action == 'send_message' or row.get('path') == 'send_message'):
            continue
        stamp = local_time_label(row.get('time'), include_seconds=True)
        clean = _without_link_credentials if action.startswith('mcp__') else str
        target = clean(str(row.get('tool_target') or row.get('path') or action)).strip()
        key = action, target
        if status == 'failed' and key in succeeded:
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
        elif status in ('failed', 'stopped', 'unconfirmed', 'partial') and row.get('detail'):
            note = ' '.join(clean(str(row['detail'])).split())[:90]
            if note and note != action:
                bits.append(f'note: {note}')
        bits.append(f'status: {status}')
        facts.append(safe_tool_activity_detail(' | '.join(bits), limit=220))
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


def record_tool_activity(store, character, request_id, name, path, state, *, canonical_name,
                         call_id, detail, stamp, metadata, retry_of_request_id=None,
                         regeneration_parent=None, autonomy_run_id=None, autonomous=False,
                         result_limit=DEFAULT_RESULT_BYTES):
    row = {'request_id': request_id, 'tool': name, 'path': path, 'state': state,
           'time': stamp, 'canonical_name': canonical_name}
    if retry_of_request_id:
        row['retry_of_request_id'] = retry_of_request_id
    if regeneration_parent:
        row['regeneration_parent_message_id'] = regeneration_parent
    if call_id:
        row['call_id'] = call_id
    if detail:
        row['detail'] = _clip_result(safe_tool_activity_detail(detail, limit=None), result_limit)
    row.update(metadata)
    if not autonomous and call_id and row.get('side_effect') is True and state in ('出错', '部分完成', *UNCONFIRMED_STATES):
        row['foreground_unknown'] = True
    if canonical_name.startswith('mcp__'):
        for field in ('path', 'detail', 'tool_target', 'result_id', 'tool_input'):
            if isinstance(row.get(field), str):
                row[field] = _without_link_credentials(row[field])
    if autonomous:
        row['autonomy_run_id'] = autonomy_run_id
    return append_tool_receipt(store, character, row)
