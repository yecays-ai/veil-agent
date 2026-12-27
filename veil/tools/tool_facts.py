"""Read and write role-local tool receipts, including incomplete calls."""
from collections import deque
from pathlib import Path
import json
import re

from veil.brain.content_safety import resource_location, safe_tool_activity_detail
from veil.core.agent_types import UserError, _ToolExecution, timeline_time
from veil.autonomy.long_tasks import LongTaskStore
from veil.chat.stickers import sticker_write_requested
from veil.core.facts import UNCONFIRMED_STATES, autonomy_tool_refs, queued_delivery, stable_hash, tool_arguments_hash
from veil.paths import path_key
from veil.tools.host_files import host_file_operation, normalized_edits, resolve_host_path, workspace_relative_path
from veil.tools.recorded_tools import recorded_tool_name, recorded_target
from veil.tools.tool_access import POLLING_TOOLS, SIDE_EFFECT_TOOLS, WINDOWS_WRITES, replay_has_side_effect
from veil.tools.windows_file_scope import windows_path

DEFAULT_RESULT_BYTES = 8192

# Only deterministic read-only tools are compacted when a repeat returns the exact same result.
# Every call still executes, so a changed file/window/page is never hidden behind a stale cache.
LOOP_DEDUP_TOOLS = frozenset({
    'read_notes', 'read_multiple_files', 'case_the_lab', 'list_directory_with_sizes',
    'directory_tree', 'search_files', 'get_file_info', 'file_hash', 'stickers',
    'read_memory', 'mem_shelf', 'memory_history', 'my_log', 'patch_notes',
    'quest_check', 'dig_back',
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


def lab_files_changed(tools):
    files = {}
    for item in tools:
        if item.get('state') not in ('成功', '部分完成'):
            continue
        if removed := item.get('lab_removed'):
            files.pop(Path(removed.replace('\\', '/')), None)
        outputs = item.get('lab_outputs', ())
        if item.get('tool') in ('append_file', 'edit_file') and item['state'] == '成功':
            outputs = [item['path']]
        for path in outputs:
            if isinstance(path, str):
                files[Path(path.replace('\\', '/'))] = path
    return list(files.values())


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
            terminal = {**terminal, **row} if row.get('result_state') == '已截断' else row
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
        item['tool'] = recorded_tool_name(row)
        item['path'] = recorded_target(row, item['path']) or item['tool']
        item.update(autonomy_tool_refs(row))
        if orphaned:
            item['state'] = '结果未确认'
        if row.get('result_state') in ('结果过长', '已截断'):
            item['result_state'] = row['result_state']
        tools.append(item)
    return tools


def autonomous_action_receipts(store, character):
    """Read the business tool ledger, including outcomes outside the prompt's recent window."""
    rows = (row for row in store.read_incremental(f'{character}/tools.jsonl')
            if isinstance(row, dict) and row.get('autonomy_run_id'))
    yield from side_effect_receipts(rows)


def side_effect_receipts(rows):
    for row, orphaned in tool_fact_rows(rows):
        name = recorded_tool_name(row)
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


def _pending_receipts(store, character, active_run):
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
            'tool': recorded_tool_name(row),
            'target': safe_tool_activity_detail(row.get('tool_target') or row.get('path') or '', limit=180)}


def unresolved_autonomous_actions(store, character, active_run=None, *, recent_limit=None):
    yield from map(_verification_view, _legacy_pending(store, character))
    current = map(_verification_view, _pending_receipts(store, character, active_run))
    yield from current if recent_limit is None else deque(current, maxlen=recent_limit)


def _foreground_receipts(store, character, active_subagents):
    rows = (row for row in store.read_incremental(f'{character}/tools.jsonl')
            if isinstance(row, dict) and row.get('side_effect') is True
            and not row.get('autonomy_run_id'))
    for row, orphaned in tool_fact_rows(rows):
        if not row.get('request_id') or not row.get('call_id'):
            continue
        if orphaned and row.get('subagent_id') not in active_subagents:
            yield row
        elif row.get('foreground_unknown') and row['state'] in ('出错', '结果未确认', '部分完成'):
            yield row


def unresolved_foreground_actions(store, character, *, active_subagents=()):
    return map(_verification_view, _foreground_receipts(store, character, active_subagents))


def append_tool_receipt(store, character, row):
    """Save evidence from the execution or readback that produced it."""
    store.append(f'{character}/tools.jsonl', row)
    return row


def call_effect(name, arguments):
    if name == 'stickers':
        return sticker_write_requested(arguments)
    if name in ('set_my_alarm', 'adjust_my_clock', 'generate_image'):
        return True
    if not isinstance(arguments, dict):
        return None
    action = arguments.get('action')
    if name in ('quest_check', 'minime'):
        return action in ('start', 'stop')
    if name in ('life_record', 'thought', 'pocket', 'ledger'):
        return action not in ('list', 'view')
    if name == 'scribble' and arguments.get('dryRun') is True:
        return False
    return None


def requires_replay_guard(name, arguments, side_effect):
    if side_effect is None:
        side_effect = call_effect(name, arguments)
    return replay_has_side_effect(name, side_effect)


def is_file_overwrite(name, args):
    return name == 'scribble' and isinstance(args, dict) and args.get('operation', 'write') == 'write'


def _overwrite_superseded(target_hash, hashes, prior, current_rows):
    # A later replacement supersedes an old version. Appends must survive a retry.
    for row, _ in reversed([*prior, *tool_fact_rows(current_rows)]):
        if row.get('file_operation') != 'write' or row.get('state') != '成功':
            continue
        if (row.get('target_hash') or _target_hash(row.get('path'))) == target_hash:
            return not _same_action(row, **hashes)
    return False


def _blocks_replay(row, orphaned, *, recovering):
    status = tool_fact_status(row, orphaned=orphaned)
    if status in ('verified_not_executed', 'failed', 'rejected'):
        return False
    state = row.get('state')
    if status in ('unconfirmed', 'in_progress', 'verified_executed') or state == '部分完成':
        return True
    if not recovering:
        return False
    return status == 'succeeded' or state in ('成功', '已停止') or bool(row.get('queued_ids'))


def receipt_hashes(name, args, *, workspace=None):
    """Preserve the supplied arguments for verification, match retries by what would run."""
    hashes = {'arguments_hash': stable_hash(args)}
    if not isinstance(args, dict):
        return hashes
    if name == 'generate_image':
        body = args.copy()
        if isinstance(body.get('prompt'), str):
            body['prompt'] = body['prompt'].strip()
        if body.get('include_self_reference') is False:
            del body['include_self_reference']
    elif workspace and name in ('scribble', 'shove_it'):
        body = args.copy()
        for key in ('path', 'source', 'destination'):
            if key not in body:
                continue
            raw = body[key]
            if windows_path(raw):
                body[key] = ('windows', LongTaskStore.normalized_target(raw))
                continue
            try:
                target = resolve_host_path(workspace, raw, follow_leaf=body.get('operation') != 'delete')
            except ValueError:
                return hashes
            body[key] = path_key(workspace_relative_path(workspace, target))
        if body.get('operation') == 'write':
            del body['operation']
        elif body.get('operation') == 'edit':
            body['edits'] = normalized_edits(body.get('edits'))
        if body.get('dryRun') is False:
            del body['dryRun']
    else:
        return hashes
    hashes['effect_hash'] = stable_hash(body)
    return hashes


def _same_action(row, arguments_hash, effect_hash=None):
    if 'effect_hash' in row:
        return row['effect_hash'] == effect_hash
    # Older receipts only have the original arguments, often already workspace-relative.
    previous = row.get('arguments_hash')
    return previous == arguments_hash or (effect_hash is not None and previous == effect_hash)


def _legacy_delivery_hashes(name, args):
    # Old receipts saved only a digest, including optional controls that do not change delivery.
    if not isinstance(args, dict) or name not in ('bubble_up', 'generate_image'):
        return ()
    body = args.copy()
    option = 'voice' if name == 'bubble_up' else 'include_self_reference'
    if body.get(option) is False:
        del body[option]
    variants = [body]
    if name == 'bubble_up':
        body.pop('done', None)
        variants.extend([dict(body, done=False), dict(body, done=True)])
    elif isinstance(body.get('prompt'), str):
        body['prompt'] = body['prompt'].strip()
    if option not in body:
        variants += [{**item, option: False} for item in variants]
    return map(stable_hash, variants)


def replay_receipt(facts, names, arguments_hash, *, effect_hash=None, recovering=False, legacy_args=None):
    """Find durable evidence that blocks another dispatch of the same side effect."""
    for row, orphaned in facts:
        name = recorded_tool_name(row)
        if name not in names or not _blocks_replay(row, orphaned, recovering=recovering):
            continue
        if _same_action(row, arguments_hash, effect_hash):
            return row
        if 'effect_hash' not in row and row.get('arguments_hash') in _legacy_delivery_hashes(name, legacy_args):
            return row
    return None


def _autonomous_replay(store, character, name, row):
    ids = tuple(row.get('queued_ids', ()))
    if ids:
        row = queued_delivery(store, character)(row['autonomy_run_id'], row)
    target = safe_tool_activity_detail(row.get('tool_target') or row.get('path') or name)
    if tool_fact_status(row) == 'succeeded':
        return _ToolExecution('This action already succeeded. It was not run again.', '已存在', target)
    if ids:
        return _ToolExecution('The earlier delivery is unconfirmed. Check it before retrying.', '已暂缓', name, queued_ids=ids)
    return f'An earlier operation on {target} is unverified. Check its receipt and do not replay.'


def action_replay_guard(store, character, long_tasks, *, autonomy, task_id, prior_request_id,
                        parent_request_id, parent_message_id, current_rows, before_switch=(), resumed_receipts=()):
    """Use one interpretation of persisted receipts at retries, fallbacks and restarts."""
    ledger = f'{character}/tools.jsonl'
    prior = resumed_receipts
    if not autonomy and (prior_request_id or parent_message_id):
        requests = {prior_request_id, parent_request_id} - {None, ''}
        rows = (row for row in store.read_incremental(ledger) if isinstance(row, dict) and row.get('call_id') and (
            row.get('request_id') in requests or row.get('retry_of_request_id') in requests
            or (parent_message_id and row.get('regeneration_parent_message_id') == parent_message_id)))
        prior = list(tool_fact_rows(rows))
    latest = store.read_tail(f'{character}/autonomy.jsonl', 1) if autonomy else []
    recent = latest[0] if latest else {}
    interrupted = recent.get('started_at') if recent.get('result') in ('部分完成', '被打断', '失败') else None
    previous_finished = timeline_time(recent.get('finished_at'))
    autonomous_receipts = None

    def guard(name, arguments, canonical_name, target, *, hashes=None):
        nonlocal autonomous_receipts
        if long_tasks and target:
            try:
                legacy_name, _ = host_file_operation(canonical_name, arguments)
            except ValueError:
                legacy_name = canonical_name
            if refusal := long_tasks.legacy_replay_refusal(legacy_name, target):
                return refusal
        names = (canonical_name, name)
        hashes = hashes or receipt_hashes(canonical_name, arguments)
        target_hash = _target_hash(target)
        overwrite = is_file_overwrite(canonical_name, arguments)
        changed = overwrite and target_hash and _overwrite_superseded(target_hash, hashes, prior, current_rows)
        current_hit = replay_receipt(before_switch, names, recovering=not changed, **hashes)
        if not autonomy and not current_hit:
            current_hit = replay_receipt(tool_fact_rows(current_rows), names, **hashes)
        if row := current_hit or replay_receipt(prior, names, recovering=not changed, legacy_args=arguments, **hashes):
            if autonomy:
                return _autonomous_replay(store, character, canonical_name, row)
            if current_hit:
                return ('This side effect already completed or has an unconfirmed outcome in this '
                        'turn; verify or reuse the recorded receipt instead of replaying it.')
            detail = None if tool_fact_status(row) == 'confirmation_required' else row.get('detail')
            return ('This side effect was already completed or has an unconfirmed outcome in an '
                    'earlier attempt; check the recorded result and do not replay. '
                    + str(detail or row.get('path') or '')[:600])

        if not autonomy:
            return None
        if autonomous_receipts is None:
            autonomous_receipts = list(autonomous_action_receipts(store, character))
        current = list(side_effect_receipts(current_rows))
        active_requests = {row.get('request_id') for row, _ in current}
        for row, uncertain in reversed(autonomous_receipts + current):
            if recorded_tool_name(row) not in names:
                continue
            same_args = _same_action(row, **hashes)
            same_target = target_hash and row.get('target_hash') == target_hash
            in_task = task_id and row.get('task_id') == task_id
            in_request = row.get('request_id') in active_requests
            # Confirmed notification polling is safe in a fresh wake.
            from_interruption = (not prior_request_id and interrupted and row.get('autonomy_run_id') == interrupted
                                 and canonical_name not in POLLING_TOOLS)
            recently_verified = (row.get('verified_by') in ('user', 'readback')
                                 and timeline_time(row.get('time')) > previous_finished)
            if uncertain:
                blocked = (in_request or in_task or not row.get('task_id')) and (same_args or same_target)
            elif overwrite and (in_request or changed):
                continue
            else:
                blocked = same_args and (in_task or from_interruption or in_request or recently_verified)
            if blocked:
                return _autonomous_replay(store, character, canonical_name, row)
        return None

    return guard


def verified_not_executed(store, character, checkpoint_request_id, item, arguments):
    request_id = item.get('request_id') or checkpoint_request_id
    call_id = item.get('call_id')
    args_hash = tool_arguments_hash(json.dumps(arguments))
    rows = (row for row in store.read_incremental(f'{character}/tools.jsonl')
            if isinstance(row, dict) and row.get('request_id') == request_id and row.get('call_id')
            and (call_id is None or row['call_id'] == call_id))
    name = recorded_tool_name(item)
    matches = [row for row, orphaned in tool_fact_rows(rows)
               if not orphaned and name and recorded_tool_name(row) == name and row.get('arguments_hash') == args_hash]
    # A legacy checkpoint has no call ID. Never choose between repeated calls.
    return (len(matches) == 1 and matches[0].get('verified_by') == 'user'
            and matches[0]['state'] == '已核实未执行')


_HTTP_LINK = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)


def strip_link_credentials(text):
    return _HTTP_LINK.sub(lambda m: resource_location(m[0]), text)


def record_tool_activity(store, character, request_id, name, path, state, *,
                         call_id, detail, stamp, metadata, retry_of_request_id=None,
                         regeneration_parent=None, autonomy_run_id=None, autonomous=False,
                         result_limit=DEFAULT_RESULT_BYTES):
    row = {'request_id': request_id, 'tool': name, 'path': path, 'state': state,
           'time': stamp}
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
    if name.startswith('mcp__'):
        for field in ('path', 'detail', 'tool_target', 'result_id', 'tool_input'):
            if isinstance(row.get(field), str):
                row[field] = strip_link_credentials(row[field])
    if autonomous:
        row['autonomy_run_id'] = autonomy_run_id
    return append_tool_receipt(store, character, row)
