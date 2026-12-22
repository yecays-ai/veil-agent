"""Read and write role-local tool receipts, including incomplete calls."""
from collections import deque
import json
import re
from urllib.parse import urlsplit, urlunsplit

from veil.brain.content_safety import safe_tool_activity_detail
from veil.core.agent_types import UserError, now as clock, timeline_time
from veil.autonomy.long_tasks import LongTaskStore
from veil.chat.stickers import sticker_write_requested
from veil.core.facts import UNCONFIRMED_STATES, autonomy_tool_refs, stable_hash, tool_arguments_hash
from veil.tools.host_files import host_file_operation
from veil.tools.tool_access import POLLING_TOOLS, SIDE_EFFECT_TOOLS, WINDOWS_WRITES, replay_has_side_effect

DEFAULT_RESULT_BYTES = 8192

# Only deterministic read-only tools are compacted when a repeat returns the exact same result.
# Every call still executes, so a changed file/window/page is never hidden behind a stale cache.
LOOP_DEDUP_TOOLS = frozenset({
    'read_text_file', 'read_multiple_files', 'list_directory', 'list_directory_with_sizes',
    'directory_tree', 'search_files', 'get_file_info', 'lab_file_digest', 'stickers',
    'memory_read', 'memory_catalog', 'memory_history', 'autonomy_history', 'capability_history',
    'long_task_status', 'check_the_quest', 'read_the_notes', 'search_chat_history',
})


def _clip_result(text, limit):
    raw = text.encode('utf-8')
    if len(raw) <= limit:
        return text
    note = '\n…(cut; narrow the query)'.encode('utf-8')
    return (raw[:max(0, limit - len(note))].decode('utf-8', 'ignore').rstrip()
            + note[:limit].decode('utf-8', 'ignore'))


_FACT_STATUS_DISPLAY = {
    'in_progress': ('[unconfirmed]', 'unconfirmed'),
    'confirmation_required': ('[reported]', 'confirmation requested by tool'),
    'succeeded': ('[confirmed]', 'succeeded'),
    'partial': ('[confirmed]', 'partial'),
    'stopped': ('[confirmed]', 'stopped'),
    'unconfirmed': ('[unconfirmed]', 'unconfirmed'),
    'verified_executed': ('[confirmed]', 'executed (verified by user)'),
    'verified_not_executed': ('[confirmed]', 'not executed (verified by user)'),
    'rejected': ('[confirmed]', 'failed'),
    'failed': ('[confirmed]', 'failed'),
}


def structured_fact_status(state, *, result_state='', foreground_unknown=False, explicit=None):
    """Derive canonical execution fact status purely from structured fields (never free-text detail)."""
    if explicit in _FACT_STATUS_DISPLAY:
        return explicit
    if state == '进行中':
        return 'in_progress'
    if state == '已核实执行':
        return 'verified_executed'
    if state == '已核实未执行':
        return 'verified_not_executed'
    if state in UNCONFIRMED_STATES or (state == '出错' and foreground_unknown):
        return 'unconfirmed'
    if state == '成功':
        return 'partial' if result_state in ('已截断', '结果过长') else 'succeeded'
    if state == '已存在':
        return 'succeeded'
    if state in ('已降级', '已暂缓', '部分完成'):
        return 'partial'
    if state in ('已停止', '中断'):
        return 'stopped'
    if state == '被拒绝':
        return 'rejected'
    return 'failed'


def _legacy_fact_status(row):
    """Single legacy-format read boundary for historical rows written without structured fact_status."""
    state = str(row.get('state') or '')
    result_state = str(row.get('result_state') or '')
    detail = str(row.get('detail') or '')
    if state == '成功' and detail:
        try:
            parsed = json.loads(detail)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and (
            parsed.get('status') == 'write_confirmation_required'
            or (isinstance(parsed.get('data'), dict)
                and parsed['data'].get('status') == 'write_confirmation_required')
        ):
            return 'confirmation_required'
        # Long confirmation guidance written before structured fact_status may have been truncated.
        if re.match(r'^\{\s*"status"\s*:\s*"write_confirmation_required"', detail):
            return 'confirmation_required'
    if state == '出错' and not row.get('foreground_unknown'):
        if '执行结果未知' in detail or 'outcome was not recorded' in detail.lower():
            return 'unconfirmed'
    return structured_fact_status(
        state, result_state=result_state, foreground_unknown=bool(row.get('foreground_unknown'))
    )


def tool_fact_status(row, *, orphaned=False):
    if orphaned:
        return 'unconfirmed'
    state = str(row.get('state') or '')
    explicit = row.get('fact_status')
    if explicit in _FACT_STATUS_DISPLAY:
        if explicit == 'confirmation_required' and state == '成功':
            return 'confirmation_required'
        return structured_fact_status(
            state,
            result_state=str(row.get('result_state') or ''),
            foreground_unknown=bool(row.get('foreground_unknown')),
        )
    return _legacy_fact_status(row)


def classify_tool_fact_row(row, *, orphaned=False):
    return _FACT_STATUS_DISPLAY[tool_fact_status(row, orphaned=orphaned)]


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
    if terminal and 'fact_status' not in terminal:
        outcome.pop('fact_status', None)
    if terminal and terminal.get('state') in ('已核实执行', '已核实未执行'):
        outcome.pop('foreground_unknown', None)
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
    for row, orphaned in tool_fact_rows(rows):
        name = row.get('canonical_name') or row['tool']
        if name in WINDOWS_WRITES or row.get('side_effect', name in SIDE_EFFECT_TOOLS or name.startswith('mcp__')):
            status = tool_fact_status(row, orphaned=orphaned)
            if status in ('succeeded', 'verified_executed') or (row.get('state') == '成功' and not orphaned):
                yield row, False
            elif orphaned or status == 'unconfirmed' or row.get('state') == '部分完成':
                yield row, True


def _target_hash(target):
    return stable_hash(LongTaskStore.normalized_target(target)) if target else None


def autonomous_receipt_metadata(name, target, autonomy):
    return {'target_hash': _target_hash(target)} if autonomy and target != name else {}


def _pending_receipts(store, character, active_run, *, include_foreground=False, active_subagents=()):
    """Only pending, attributable calls are eligible for user verification."""
    if include_foreground:
        yield from _foreground_receipts(store, character, active_subagents)
    for row, uncertain in autonomous_action_receipts(store, character):
        if (uncertain and row.get('autonomy_run_id') != active_run
                and row.get('request_id') and row.get('call_id')):
            yield row


def _legacy_pending(store, character):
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


def _foreground_receipts(store, character, active_subagents):
    rows = (row for row in store.read_incremental(f'{character}/tools.jsonl')
            if isinstance(row, dict) and row.get('side_effect') is True
            and (row.get('foreground_unknown') is True or row.get('subagent_id')))
    for row, orphaned in tool_fact_rows(rows):
        if not row.get('request_id') or not row.get('call_id'):
            continue
        pending = (row.get('subagent_id') and row['subagent_id'] not in active_subagents if orphaned
                   else row.get('foreground_unknown') is True and row['state'] in ('出错', '结果未确认', '部分完成'))
        if pending:
            yield row


def unresolved_foreground_actions(store, character, *, active_subagents=()):
    return map(_verification_view, _foreground_receipts(store, character, active_subagents))


def append_tool_receipt(store, character, row):
    """Save evidence from the execution, verification, or display that produced it."""
    store.append(f'{character}/tools.jsonl', row)
    return row


def verify_autonomous_action(store, character, request_id, call_id, outcome, evidence, *,
                             active_run=None, allow_foreground=False, active_subagents=()):
    states = {'executed': '已核实执行', 'not_executed': '已核实未执行'}
    evidence = safe_tool_activity_detail(evidence, limit=400).strip() if isinstance(evidence, str) else ''
    if outcome not in states or not evidence:
        raise UserError('请填写目标核实依据，并选择已执行或未执行。')
    with store.mutex:
        pending = (_legacy_pending(store, character) if request_id.startswith('legacy-long-task:') else
                   _pending_receipts(store, character, active_run, include_foreground=allow_foreground,
                                     active_subagents=active_subagents))
        for row in pending:
            if (row['request_id'], row['call_id']) == (request_id, call_id):
                verified = {**row, 'state': states[outcome], 'time': clock(),
                            'detail': evidence, 'verified_by': 'user',
                            'fact_status': 'verified_executed' if outcome == 'executed' else 'verified_not_executed'}
                append_tool_receipt(store, character, verified)
                return True
    return False


def requires_replay_guard(name, arguments, side_effect):
    if name == 'stickers':
        return sticker_write_requested(arguments)
    return replay_has_side_effect(name, side_effect)


def _blocks_replay(row, orphaned, *, recovering):
    status = tool_fact_status(row, orphaned=orphaned)
    if status in ('verified_not_executed', 'failed', 'rejected'):
        return False
    state = row.get('state')
    if status in ('unconfirmed', 'in_progress', 'verified_executed') or state == '部分完成':
        return True
    if not recovering:
        return False
    return status == 'succeeded' or state in ('成功', '已停止')


def replay_receipt(facts, names, arguments_hash, *, recovering=False):
    """Find durable evidence that blocks another dispatch of the same side effect."""
    return next((row for row, orphaned in facts
                 if (row.get('canonical_name') or row['tool']) in names
                 and row.get('arguments_hash') == arguments_hash
                 and _blocks_replay(row, orphaned, recovering=recovering)), None)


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
                                     and canonical_name not in POLLING_TOOLS)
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
                    + str((None if tool_fact_status(row) == 'confirmation_required' else row.get('detail'))
                          or row.get('path') or '')[:600])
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


_HTTP_LINK = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)


def resource_location(uri):
    """Keep hierarchical resource locations, not URI credentials or opaque payloads."""
    try:
        link = urlsplit(str(uri or ''))
        if link.hostname or (link.scheme == 'file' and link.path.startswith('/')):
            return urlunsplit((link.scheme, link.netloc.rsplit('@', 1)[-1], link.path, '', ''))
    except ValueError:
        pass
    return '[link omitted]'


def strip_link_credentials(text):
    return _HTTP_LINK.sub(lambda m: resource_location(m[0]), text)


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
    if not autonomous and call_id and row.get('side_effect') is True and state in ('部分完成', *UNCONFIRMED_STATES):
        row['foreground_unknown'] = True
    row['fact_status'] = structured_fact_status(
        state,
        result_state=str(row.get('result_state') or ''),
        foreground_unknown=bool(row.get('foreground_unknown')),
        explicit=row.get('fact_status'),
    )
    if canonical_name.startswith('mcp__'):
        for field in ('path', 'detail', 'tool_target', 'result_id', 'tool_input'):
            if isinstance(row.get(field), str):
                row[field] = strip_link_credentials(row[field])
    if autonomous:
        row['autonomy_run_id'] = autonomy_run_id
    return append_tool_receipt(store, character, row)
