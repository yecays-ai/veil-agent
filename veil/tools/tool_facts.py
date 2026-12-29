"""Read and write role-local tool receipts, including incomplete calls."""
from collections import deque
from pathlib import Path
import json
import re

from veil.brain.content_safety import resource_location, safe_tool_activity_detail
from veil.core.agent_types import UserError, _ToolExecution, timeline_time
from veil.core.facts import (
    UNCONFIRMED_STATES, autonomy_tool_refs, queued_delivery, stable_hash, tool_arguments_hash,
    classify_tool_fact_row as classify_tool_fact_row, tool_call_groups as tool_call_groups,
    tool_call_outcome as tool_call_outcome, tool_display_state as tool_display_state,
    tool_fact_rows, tool_fact_status as tool_fact_status,
)
from veil.paths import path_key
from veil.tools.host_files import host_file_operation, normalized_edits, resolve_host_path, workspace_relative_path
from veil.tools.job_control import is_live_job_poll
from veil.tools.recorded_tools import normalized_target, previous_action, recorded_tool_name, recorded_target
from veil.tools.tool_access import (
    POLLING_TOOLS, SIDE_EFFECT_TOOLS, WINDOWS_WRITES, replay_has_side_effect, sticker_write_requested,
)
from veil.tools.windows_file_scope import windows_path

DEFAULT_RESULT_BYTES = 8192


def _clip_result(text, limit):
    raw = text.encode('utf-8')
    if len(raw) <= limit:
        return text
    note = '\n…(cut; narrow the query)'.encode('utf-8')
    return (raw[:max(0, limit - len(note))].decode('utf-8', 'ignore').rstrip()
            + note[:limit].decode('utf-8', 'ignore'))


RESULT_VISIBILITY = {'已截断': 'result truncated', '结果过长': 'result omitted'}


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
        if row.get('request_id') and row.get('call_id'):
            item.update(request_id=row['request_id'], call_id=row['call_id'])
        item['state'] = '结果未确认' if orphaned else tool_display_state(row)
        if row.get('result_state') in ('结果过长', '已截断'):
            item['result_state'] = row['result_state']
        tools.append(item)
    return tools


def side_effect_receipts(rows):
    return _side_effects(tool_fact_rows(rows))


def _side_effect_status(row, orphaned):
    name = recorded_tool_name(row)
    if name in WINDOWS_WRITES or row.get('side_effect', name in SIDE_EFFECT_TOOLS or name.startswith('mcp__')):
        status = tool_fact_status(row, orphaned=orphaned)
        if status in ('succeeded', 'verified_executed', 'confirmation_required'):
            return 'confirmed'
        if status == 'unconfirmed' or row.get('state') == '部分完成':
            return 'pending'
    return None


def _side_effects(facts):
    for row, orphaned in facts:
        if status := _side_effect_status(row, orphaned):
            yield row, status == 'pending'


def _target_hash(target):
    return stable_hash(normalized_target(target)) if target else None


def autonomous_receipt_metadata(name, target, autonomy):
    return {'target_hash': _target_hash(target)} if autonomy and target != name else {}


def _indexed_receipts(store, character, *, autonomous, replay_keys=()):
    # The ledger owns the index lifetime. A replacement or truncation starts a fresh state.
    with store.mutex:
        state, extra = store.incremental_state(f'{character}/tools.jsonl')
        if not state:
            return []
        rows = state['rows']
        # An unterminated final record is readable but may still change.
        if extra:
            rows = rows + extra
            state = {}
        calls, pending, effects, offset = state.get('tool_receipts', ({}, {}, {}, 0))
        changed = {} if offset else calls
        for index in range(offset, len(rows)):
            row = rows[index]
            if not isinstance(row, dict) or not isinstance(row.get('tool'), str) or not row['tool']:
                continue
            wake = bool(row.get('autonomy_run_id'))
            if not wake and row.get('side_effect') is not True:
                continue
            request, call = row.get('request_id'), row.get('call_id')
            key = wake, request, call if isinstance(call, str) and call else index
            indexes = calls.setdefault(key, [])
            indexes.append(index)
            changed[key] = indexes
        for key, indexes in changed.items():
            first = indexes[0]
            row, orphaned = tool_call_outcome([rows[i] for i in indexes])
            if key[0]:
                status = _side_effect_status(row, orphaned)
                unknown = status == 'pending'
                # Keep only references to call positions. Recheck the latest outcome on every match.
                digest = row.get('effect_hash', row.get('arguments_hash'))
                if status == 'confirmed' and isinstance(digest, str):
                    matches = effects.setdefault(digest, [])
                    if not matches or matches[-1] is not indexes:
                        matches.append(indexes)
            else:
                unknown = orphaned or (row.get('foreground_unknown') and row.get('state') in ('出错', '结果未确认', '部分完成'))
            if unknown:
                pending[first] = row, orphaned
            else:
                pending.pop(first, None)
        state['tool_receipts'] = calls, pending, effects, len(rows)
        candidates = pending
        if replay_keys:
            # Pending calls can also match by target, even when the arguments changed.
            candidates = pending.copy()
            for digest in replay_keys:
                for indexes in effects.get(digest, ()):
                    candidates[indexes[0]] = tool_call_outcome([rows[i] for i in indexes])
        return [(row, orphaned) for _, (row, orphaned) in sorted(candidates.items())
                if bool(row.get('autonomy_run_id')) == autonomous
                and (replay_keys or (row.get('request_id') and row.get('call_id')))]


def _verification_view(row):
    return {'request_id': row['request_id'], 'call_id': row['call_id'], 'time': row.get('time'),
            'tool': recorded_tool_name(row),
            'target': safe_tool_activity_detail(row.get('tool_target') or row.get('path') or '', limit=180)}


def unresolved_autonomous_actions(store, character, active_run=None, *, recent_limit=None, long_tasks=None):
    if long_tasks is not None:
        for row in long_tasks.legacy_unknown_actions():
            yield _verification_view({**row, 'path': row['target']})
    current = (row for row, _ in _indexed_receipts(store, character, autonomous=True)
               if row.get('autonomy_run_id') != active_run)
    yield from map(_verification_view, current if recent_limit is None else deque(current, maxlen=recent_limit))


def unresolved_foreground_actions(store, character, *, active_subagents=()):
    return (_verification_view(row) for row, orphaned in _indexed_receipts(store, character, autonomous=False)
            if not orphaned or row.get('subagent_id') not in active_subagents)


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
    if name == 'minime':
        return True
    if name == 'quest_check':
        return action == 'stop'
    if name in ('life_record', 'thought', 'pocket', 'ledger'):
        return action not in ('list', 'view', 'list_closed')
    if name == 'scribble' and arguments.get('dryRun') is True:
        return False
    return None


def requires_replay_guard(name, arguments, side_effect):
    if side_effect is None:
        side_effect = call_effect(name, arguments)
    return replay_has_side_effect(name, side_effect)


def tool_made_progress(name, args, result, state, side_effect):
    if state == '成功' and (side_effect or name in ('bubble_up', 'stay_silent', 'reply_later')):
        return True
    return is_live_job_poll(name, args, result)


FILE_OVERWRITES = ('write', 'restore')


def is_file_overwrite(name, args):
    return name == 'scribble' and isinstance(args, dict) and args.get('operation', 'write') in FILE_OVERWRITES


def _overwrite_superseded(target_hash, hashes, prior, current):
    # A later replacement supersedes an old version. Appends must survive a retry.
    for row, _ in reversed([*prior, *current]):
        if row.get('file_operation') not in FILE_OVERWRITES or row.get('state') != '成功':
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
    return status in ('succeeded', 'confirmation_required') or state == '已停止' or bool(row.get('queued_ids'))


def shell_effect_arguments(args):
    return {key: value for key, value in args.items() if key != 'label'} if isinstance(args, dict) else args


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
    elif name == 'shell':
        body = shell_effect_arguments(args)
    elif workspace and name in ('scribble', 'shove_it'):
        body = args.copy()
        if body.get('operation') == 'move':
            # Preserve the original move receipt identity across upgrades.
            del body['operation']
            body['source'] = body.pop('path', None)
        for key in ('path', 'source', 'destination'):
            if key not in body:
                continue
            raw = body[key]
            if windows_path(raw):
                body[key] = ('windows', normalized_target(raw))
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


def replay_receipt(facts, name, arguments_hash, *, effect_hash=None, recovering=False, legacy_args=None):
    """Find durable evidence that blocks another dispatch of the same side effect."""
    previous, payload = previous_action(name, legacy_args)
    for row, orphaned in facts:
        if recorded_tool_name(row) not in (name, previous) or not _blocks_replay(row, orphaned, recovering=recovering):
            continue
        if _same_action(row, arguments_hash, effect_hash) or (payload is not legacy_args and _same_action(row, stable_hash(payload))):
            return row
        if 'effect_hash' not in row and row.get('arguments_hash') in _legacy_delivery_hashes(name, legacy_args):
            return row
    return None


def replay_refusal(row, where='an earlier attempt'):
    status = tool_fact_status(row)
    if status in ('succeeded', 'verified_executed'):
        message = f'This side effect was already completed in {where}.'
    elif status in ('unconfirmed', 'in_progress'):
        message = f'This side effect has an unknown outcome in {where} (unconfirmed).'
    else:
        message = f'Side effect in {where}: {classify_tool_fact_row(row)[1]}.'
    return message + ' Check the receipt and do not replay.'


def _autonomous_replay(store, character, name, row):
    ids = tuple(row.get('queued_ids', ()))
    if ids:
        row = queued_delivery(store.read_incremental(f'{character}/chat.jsonl'))(row['autonomy_run_id'], row)
    target = safe_tool_activity_detail(row.get('tool_target') or row.get('path') or name)
    status = tool_fact_status(row)
    if status in ('succeeded', 'verified_executed'):
        return _ToolExecution('This action already succeeded. It was not run again.', '已存在', target)
    if ids:
        return _ToolExecution('The earlier delivery is unconfirmed. Check it before retrying.', '已暂缓', name, queued_ids=ids)
    if status == 'confirmation_required':
        return f'The earlier operation on {target} requested confirmation. Check its receipt and do not replay.'
    if status in ('partial', 'stopped'):
        return f'Earlier operation on {target}: {status}. Check its receipt and do not replay.'
    return f'An earlier operation on {target} is unverified. Check its receipt and do not replay.'


def action_replay_guard(store, character, long_tasks, *, autonomy, task_id, prior_request_id,
                        parent_request_id, parent_message_id, resumed_receipts=()):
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
    interrupted = (recent.get('started_at') if recent.get('program_stop_reason')
                   or recent.get('result') in ('部分完成', '被打断', '失败') else None)
    previous_finished = timeline_time(recent.get('finished_at'))

    def guard(name, arguments, target, *, hashes=None, current=(), switched_at=0):
        if long_tasks and target:
            try:
                legacy_name, _ = host_file_operation(name, arguments)
            except ValueError:
                legacy_name = name
            if refusal := long_tasks.legacy_replay_refusal(legacy_name, target):
                return refusal
        hashes = hashes or receipt_hashes(name, arguments)
        target_hash = _target_hash(target)
        overwrite = is_file_overwrite(name, arguments)
        changed = overwrite and target_hash and _overwrite_superseded(target_hash, hashes, prior, current)
        current_hit = replay_receipt(current[:switched_at], name, recovering=not changed, **hashes)
        if not autonomy and not current_hit:
            current_hit = replay_receipt(current[switched_at:], name, **hashes)
        if row := current_hit or replay_receipt(prior, name, recovering=not changed, legacy_args=arguments, **hashes):
            if autonomy:
                return _autonomous_replay(store, character, name, row)
            message = replay_refusal(row, 'this turn' if current_hit else 'an earlier attempt')
            if current_hit or tool_fact_status(row) == 'confirmation_required':
                return message
            return message + ' ' + str(row.get('detail') or row.get('path') or '')[:600]

        if not autonomy:
            return None
        actions = list(_side_effects(current))
        active_requests = {row.get('request_id') for row, _ in actions}
        previous, payload = previous_action(name, arguments)
        keys = set(hashes.values())
        if payload is not arguments:
            keys.add(stable_hash(payload))
        prior_actions = _indexed_receipts(store, character, autonomous=True, replay_keys=keys)
        for row, uncertain in reversed([*_side_effects(prior_actions), *actions]):
            if recorded_tool_name(row) not in (name, previous):
                continue
            same_args = _same_action(row, **hashes) or (payload is not arguments and _same_action(row, stable_hash(payload)))
            same_target = target_hash and row.get('target_hash') == target_hash
            in_task = task_id and row.get('task_id') == task_id
            in_request = row.get('request_id') in active_requests
            # Confirmed notification polling is safe in a fresh wake.
            from_interruption = (not prior_request_id and interrupted and row.get('autonomy_run_id') == interrupted
                                 and name not in POLLING_TOOLS)
            recently_verified = (row.get('verified_by') in ('user', 'readback')
                                 and timeline_time(row.get('time')) > previous_finished)
            if uncertain:
                blocked = (in_request or in_task or not row.get('task_id')) and (same_args or same_target)
            elif overwrite and (in_request or changed):
                continue
            else:
                blocked = same_args and (in_task or from_interruption or in_request or recently_verified)
            if blocked:
                return _autonomous_replay(store, character, name, row)
        return None

    return guard


def verified_not_executed(store, character, checkpoint_request_id, item, arguments):
    request_id = item.get('request_id') or checkpoint_request_id
    call_id = item.get('call_id')
    args_hash = tool_arguments_hash(json.dumps(arguments))
    name = recorded_tool_name(item)
    effect_hash = stable_hash(shell_effect_arguments(arguments)) if name == 'shell' else None
    rows = (row for row in store.read_incremental(f'{character}/tools.jsonl')
            if isinstance(row, dict) and row.get('request_id') == request_id and row.get('call_id')
            and (call_id is None or row['call_id'] == call_id))
    matches = [row for row, orphaned in tool_fact_rows(rows)
               if not orphaned and name and recorded_tool_name(row) == name
               and (row.get('arguments_hash') == args_hash or
                    (effect_hash is not None and _same_action(row, args_hash, effect_hash)))]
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
    if state == '待确认':
        detail = '工具要求确认，尚无执行成功的回执。'
    if detail:
        row['detail'] = _clip_result(safe_tool_activity_detail(detail, limit=None), result_limit)
    row.update(metadata)
    if not autonomous and call_id and row.get('side_effect') is True and state in ('部分完成', *UNCONFIRMED_STATES):
        row['foreground_unknown'] = True
    row['fact_status'] = tool_fact_status(row, legacy=False)
    if name.startswith('mcp__'):
        for field in ('path', 'detail', 'tool_target', 'result_id', 'tool_input'):
            if isinstance(row.get(field), str):
                row[field] = strip_link_credentials(row[field])
    if autonomous:
        row['autonomy_run_id'] = autonomy_run_id
    return append_tool_receipt(store, character, row)
