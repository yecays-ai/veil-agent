"""Runtime tool execution: built-in routing, MCP invocation, profile edits, subagents, and tracing."""
import base64
from contextlib import nullcontext
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace

from veil.chat import delivery as chat_delivery, reply_cadence as chat_cadence, tool_schemas as chat_tools
from veil.chat.interactions import RecallRejected, execute_message_interact
from veil.core.agent_types import ToolRejected, UserError, _ToolExecution, now
from veil.core.facts import decode_tool_arguments, wrap_untrusted_tool_data
from veil.core.model_settings import request_options_for
from veil.integrations.mcp_local import change_local
from veil.tools import approvals, pending_approvals as approval_requests, tool_failures
from veil.tools.tool_activity import private_browser_tool

_UNSET_TOOL_SCHEMAS = object()


def _stop_check(chat, autonomy):
    return lambda: chat.user_stop.is_set() or bool(autonomy and chat.bg and chat.bg.should_yield and chat.bg.should_yield())


def preview_args(args, reader):
    if not isinstance(path := args.get('file'), str) or not path.strip() or not callable(reader):
        raise ValueError('Use a PNG or JPEG file in your Lab.')
    try:
        image = reader(path)
    except (UserError, OSError, ValueError) as exc:
        raise ValueError('Could not read that image from the Lab.') from exc
    if image['mime'] not in {'image/png', 'image/jpeg'}:
        raise ValueError('Use PNG or JPEG for printing.')
    return {**args, 'file': base64.b64encode(image['data']).decode('ascii')}


def connection_tool(chat, function, autonomy):
    from veil.integrations.mcp_services import MCPConfigError
    services = chat.mcp_services
    if function.name == 'mcp_status':
        return services.status_tool(function.arguments)
    if autonomy or not chat_tools.can_manage_mcp(chat):
        return 'Only available in a user host task.', '被拒绝', function.name
    try:
        if not isinstance(args := decode_tool_arguments(function.arguments), dict):
            raise MCPConfigError('Expected a JSON object.')
        folder = chat.files.workspace.resolve() / 'mcp-local'
        if not args:
            with services.lock:
                return f'python={sys.executable}\nrevision={services.revision}\nscript folder={folder}', '成功', function.name
        result = change_local(services, args, chat.user_stop, folder=folder)
        chat.refresh_tool_inventory()
        return result, '成功', function.name
    except ValueError as exc:
        return str(exc), '被拒绝', function.name
    except OSError:
        return 'Local MCP file operation failed.', '出错', function.name


def invoke_mcp(chat, name, args, request_id, tool_call_id, autonomy):
    if not (chat.cfg.tools or {}).get('enabled', True) or (chat.cfg.tools or {}).get('max_steps', 1) == 1:
        return 'MCP tools are unavailable for this role.', '被拒绝', name
    if name == 'mcp__printer__preview_image':
        try:
            args = preview_args(args, chat.attachment_reader)
        except ValueError as exc:
            return str(exc), '被拒绝', name
    approval, should_stop = chat_delivery.turn_approval(chat, autonomy), _stop_check(chat, autonomy)
    bg = chat.bg if autonomy else None
    if (bg and (runner := getattr(chat, 'autonomy_controller', None)) and not bg.is_glance
            and chat.mcp_services.managed_provider(name) in ('github', 'chrome_bridge')):
        wake_stop = should_stop
        def should_stop():
            return chat.bg is not bg or wake_stop()
        def stop_waiting():
            if should_stop():
                return True
            if runner.hub.is_user_composing():
                runner.hub.background_state.request_interrupt()
                return True
            return False
        def approval(prompt):
            return runner.hub.approval(prompt, should_stop=stop_waiting)
    ctx = getattr(type(chat.mcp_services), 'tool_context', None)
    with (ctx(chat.mcp_services, name, request_id, tool_call_id, bg.run_id if bg else None) if callable(ctx) else nullcontext()):
        result, state, summary = chat.mcp_services.invoke(
            name, args, approval, should_stop=should_stop,
            host_task=not autonomy and chat.host_turn.host_access())
    if name == 'mcp__printer__submit_print' and state == '成功':
        try:
            status = chat_delivery._deliver_message(
                chat, {'text': '🖨️ 已提交一次打印。'}, request_id, tool_call_id, None,
                print_receipt=args.get('proof'),
            )[1]
            recorded = status in ('成功', '已存在')
        except (OSError, ValueError, UserError):
            recorded = False
        if not recorded:
            result = str(result) + '\n打印已提交，但聊天通知未写入；不要重打。'
    return result, state, summary


def _approve_profile(chat, autonomy, op, section, preview, denied_text):
    approval = chat_delivery.turn_approval(chat, autonomy)
    if autonomy or approval is None:
        return preview.get('approval_message') or "Nothing changed; night maintenance does not rewrite the user's text."
    prompt = '\n'.join(p for p in (preview.get('approval_prompt') or '', preview.get('diff') or '', 'Allow this one change? y/N') if p)
    try:
        approvals.authorize_now(
            approval, kind='action', summary=(preview.get('summary') or op)[:200],
            scope={'op': op, 'section': section, 'change': (preview.get('base') or {}).get('fingerprint', '')},
            prompt=prompt, should_stop=lambda: bool(getattr(chat, 'user_stop', None) and chat.user_stop.is_set()))
        return None
    except approvals.ApprovalDenied:
        return denied_text
    except UserError as exc:
        return str(exc)


def execute_profile_tool(chat, call, *, autonomy, request_id, tool_call_id):
    name = call.function.name
    try:
        args = chat_tools.tool_arguments(call.function.arguments)
    except ValueError:
        return 'arguments must be an object.', '被拒绝', name
    if name == 'profile_manifest':
        return chat.profile.invoke('profile_manifest', args if isinstance(args, dict) else {})
    if not isinstance(args, dict):
        return 'arguments must be an object.', '被拒绝', name
    if name == 'ongoing_update':
        preview = chat.profile.preview_ongoing(args)
        if not preview.get('ok'):
            return preview.get('message', 'Nothing was changed.'), '被拒绝', name
        approved = False
        if preview.get('needs_approval'):
            if refusal := _approve_profile(chat, autonomy, name, 'ongoing', preview, 'Nothing changed: the user did not approve changing her text.'):
                return refusal, '被拒绝', name
            approved = True
        base = preview.get('base') or {}
        return chat.profile.invoke(name, args, operation_id=f'{request_id}:{tool_call_id}' if tool_call_id else None,
                                   allow_protected=approved, expected_updated_at=base.get('updated_at'), expected_fingerprint=base.get('fingerprint'))
    if not isinstance(result := chat.profile.profile_edit(args, approval_preview=True), dict):
        return result
    refusal = _approve_profile(
        chat, autonomy, 'profile_edit', args['section'], result,
        'Nothing changed: the user did not approve replacing her text.',
    )
    if refusal:
        return refusal, '被拒绝', 'profile_edit'
    return chat.profile.profile_edit(args, approved_base=result['base'])


def _invoke_generate_image(chat, args, autonomy):
    if not isinstance(args, dict) or not isinstance(prompt := args.get('prompt'), str) or not prompt.strip():
        return 'generate_image requires a non-empty prompt.', '被拒绝', 'generate_image'
    aspect = args.get('aspect_ratio')
    if aspect is not None and aspect not in ('1:1', '3:4', '4:3', '9:16', '16:9'):
        return 'aspect_ratio must be one of 1:1, 3:4, 4:3, 9:16, 16:9.', '被拒绝', 'generate_image'
    include_self = args.get('include_self_reference') is True
    ref_image, final_prompt = None, prompt.strip()
    if include_self:
        from veil.persona.persona_versions import read_identity_reference
        ref = read_identity_reference(chat.store.root, chat.cfg.id, with_bytes=True)
        parts = []
        if ref.get('description'):
            parts.append(f"Fixed appearance of {chat.cfg.name}: {ref['description']}")
        if ref.get('has_image') and ref.get('image_bytes'):
            ref_image = (ref['mime'], ref['image_bytes'])
            parts.append('Use the attached reference photo for face identity; follow the prompt for clothing, pose, expression, and scene.')
        if parts:
            final_prompt = '\n'.join(parts) + '\n\n' + final_prompt
    from veil.chat.attachment_utils import CapturePayload, CaptureToolResult
    from veil.core.agent_types import BudgetExceeded, RequestNotSent
    from veil.core.model_client import ProviderHTTPError, generate_image
    try:
        raw, suffix, mime, note = generate_image(
            chat.cfg.root or '.', chat.cfg, chat.budget, final_prompt,
            reference_image=ref_image, aspect_ratio=aspect, stopped=_stop_check(chat, autonomy),
        )
    except (RequestNotSent, BudgetExceeded, ProviderHTTPError, UserError) as exc:
        return f'Image generation failed: {exc}', '出错', 'generate_image'
    summary = prompt.strip()[:80]
    uri = f'data:{mime};base64,{base64.b64encode(raw).decode("ascii")}'
    text = f'Generated image ({len(raw)} bytes, {mime}).' + (f'\n{note}' if note else '')
    return CaptureToolResult(
        text, capture_payload=(CapturePayload(f'generated{suffix}', raw, 'generate_image', summary=summary),),
        image_data_uris=[uri], image_prompt='Image generated by generate_image.',
    ), '成功', summary


def _invoke_subagent_tool(chat, args, autonomy):
    if (subagents := getattr(chat.user_notices, 'subagents', None)) is None:
        return 'Subagents are unavailable for this role.', '被拒绝', 'subagent'
    is_glance = bool(chat.bg and chat.bg.is_glance)
    host_access = not autonomy and not is_glance and chat.host_turn.host_access()
    owner_controls = not autonomy and not is_glance and chat.host_turn.owner_job_controls()
    should_stop = _stop_check(chat, autonomy)

    def start_fn(start_args):
        models = chat.cfg.models
        if models is not None and models.selected('delegate') is not None:
            route, pname, provider, purpose = (*models.chosen('delegate'), 'delegate')
        elif ov := getattr(chat.model_router.turn, 'override', None):
            route, pname, provider, purpose = ov['id'], ov.get('channel') or chat.cfg.provider_name, dict(ov['provider']), 'peter'
        else:
            route = models.primary_id() if models else chat.cfg.provider_name
            pname, provider, purpose = chat.cfg.provider_name, dict(chat.cfg.provider), 'peter'
        if models is not None:
            provider['_request_options'] = request_options_for(provider, models.data, purpose)
        selected = replace(chat.cfg, provider=provider, provider_name=pname)
        tool_out, window = chat.model_router._output_capacity(selected, purpose, True)
        step_cfg = replace(selected, max_output_tokens=tool_out or chat.cfg.tools.get('max_output_tokens', chat.cfg.max_output_tokens))
        deps = {'model': chat.model, 'step_cfg': step_cfg, 'purpose': purpose, 'context_window': window, 'router': chat.model_router,
                'route': route, 'budget': chat.budget, 'store': chat.store, 'tools': chat.tools,
                'mcp_services': chat.mcp_services if (chat.cfg.tools or {}).get('enabled') else None,
                'mcp_visibility': (chat.tool_groups, frozenset(chat.expanded_groups)),
                'workspace': getattr(chat.files, 'workspace', Path(chat.store.root) / chat.cfg.id / 'workspace'),
                'host_access': bool(host_access and getattr(chat.files, 'host_execution_enabled', False) is True),
                'max_steps': (chat.cfg.tools or {}).get('max_steps', 0), 'parse_args': chat_tools.tool_arguments}
        return subagents.start(start_args.get('task'), label=start_args.get('label', ''), cwd=start_args.get('cwd', ''),
                               mode=start_args.get('mode', 'full'), deps=deps, should_stop=should_stop)

    return subagents.control(args, owner=owner_controls, allow_start=owner_controls and (chat.cfg.tools or {}).get('enabled'),
                             task_control=host_access, start_fn=start_fn, should_stop=should_stop)


def _dispatch_builtin(chat, name, call, request_id, tool_call_id, autonomy, offered, messages):
    jargs = lambda: decode_tool_arguments(call.function.arguments)
    if name == 'send_message':
        before = len(chat.turn.sent_message_ids)
        res, st, summ = chat_delivery.send_message(chat, call.function.arguments, request_id, tool_call_id)
        if sent := chat.turn.sent_message_ids[before:]:
            res += ' ' + (f'message_id={sent[0]}' if len(sent) == 1 else 'message_ids=' + ','.join(sent))
        return res, st, summ
    if name == 'recall_message':
        if not isinstance(mid := (a.get('message_id') if isinstance(a := jargs(), dict) else None), str):
            return 'This recall request is not available.', '被拒绝', name
        try:
            from veil.chat.interactions import recall_message
            chat_delivery.publish_own_recall(chat, recall_message(chat, mid, 'assistant'))
            return 'Message withdrawn.', '成功', name
        except RecallRejected as exc:
            return f'Not withdrawn: {exc} The message stays as it is.', '被拒绝', name
    if name == 'screen_pop':
        if not isinstance(args := jargs(), dict) or not callable(chat.display_tool):
            return 'VEIL Desktop shell is not open; nothing was shown.', '出错', name
        return chat.display_tool(args, request_id=request_id, call_id=f'{request_id}:{tool_call_id}',
                                 autonomy_run_id=chat.bg.run_id if autonomy and chat.bg else None, handler=chat.screen_pop_handler)
    if name in ('set_next_wake', 'set_wake_rhythm'):
        args = jargs()
        if name == 'set_next_wake' and not isinstance(args, dict):
            return 'The scheduled wake was not changed because the arguments are invalid.', '被拒绝', name
        if chat.autonomy_controller is None:
            return ('Scheduled wakes' if name == 'set_next_wake' else 'Wake rhythm') + ' are unavailable in this session.', '被拒绝', name
        return getattr(chat.autonomy_controller, name)(args)
    if name == 'stickers':
        from veil.chat import stickers
        try:
            sargs = jargs()
        except ValueError:
            sargs = None
        send_name = getattr(offered, 'aliases', chat.active_tool_aliases).get('send_message', 'send_message')
        has_send = any(s.get('function', {}).get('name') == send_name for s in offered)
        return (*stickers.run_tool(
            chat.sticker_library, sargs, chat.attachment_reader,
            send_tool=send_name if has_send else None, author=chat.cfg.id,
        ), name)
    if name == 'search_chat_history':
        from veil.chat.chat_search import query_chat_history
        return (*query_chat_history(chat, jargs(), wrap_untrusted_tool_data, tool_call_id=tool_call_id), name)
    if chat.profile and name in ('profile_manifest', 'profile_edit', 'ongoing_update'):
        return execute_profile_tool(chat, call, autonomy=autonomy, request_id=request_id, tool_call_id=tool_call_id)
    if name == 'bookkeeping':
        from veil.life.bookkeeping import invoke
        return invoke(chat, jargs(), f'{request_id}:{tool_call_id}' if request_id and tool_call_id else None)
    if name == 'wallet':
        from veil.life.wallet import invoke
        return invoke(chat, jargs(), f'{request_id}:{tool_call_id}' if request_id and tool_call_id else None)
    simple = {
        'reply_later': lambda: chat_cadence.reply_later(chat, call.function.arguments),
        'stay_silent': lambda: chat_cadence.stay_silent(chat),
        'card_action': lambda: chat_delivery.card_action(chat, call.function.arguments),
        'message_interact': lambda: execute_message_interact(chat, call.function.arguments),
        'expand_capability': lambda: chat_tools.expand_capability(chat, call.function.arguments),
        'mcp_status': lambda: connection_tool(chat, call.function, autonomy),
        'mcp_local': lambda: connection_tool(chat, call.function, autonomy),
        'model_routing': lambda: chat.model_router.invoke_tool(
            chat.cfg, chat.budget, chat.model, jargs(),
            role='glance' if (chat.bg and chat.bg.is_glance) else 'autonomy' if autonomy else 'peter',
            messages=messages, tools=offered, autonomy=chat.turn.autonomy, actual_model=chat.turn.actual_model, find_paused_task=chat.paused_tasks.find),
        'capability_history': lambda: (chat_tools.capability_history_record(chat) or 'No capability changes are recorded yet.', '成功', name),
        'autonomy_history': lambda: approval_requests.read_activity(chat, chat_tools.tool_arguments(call.function.arguments)),
        'life_record': lambda: chat.life_records.invoke(jargs()),
        'request_approval': lambda: chat._request_approval(jargs()),
        'thought': lambda: chat_delivery.manage_thought(chat, jargs()),
        'subagent': lambda: _invoke_subagent_tool(chat, jargs(), autonomy),
        'generate_image': lambda: _invoke_generate_image(chat, jargs(), autonomy),
    }
    return simple[name]() if name in simple else None


def _execute_tool_call(chat, call, request_id, tool_call_id, autonomy, offered=_UNSET_TOOL_SCHEMAS, *, messages=None, canonical_name=None):
    from veil.windows.windows_interaction import WINDOWS_DESKTOP_TOOL_NAMES
    model_name, offered = call.function.name, chat_tools.tool_schemas(chat) if offered is _UNSET_TOOL_SCHEMAS else offered
    if offered is None:
        return _ToolExecution('The program rejected this call because the current step has no available tools.', '被拒绝', model_name)
    if (canonical := chat_tools._resolve_tool_name(chat, model_name, offered) if canonical_name is None else canonical_name) is None:
        return _ToolExecution('That tool is not offered on this step. Use a listed tool or open an available group.', '被拒绝', model_name)
    call = SimpleNamespace(id=getattr(call, 'id', None), function=SimpleNamespace(name=canonical, arguments=call.function.arguments))
    activity_detail = failure_detail = None
    private_browser = private_browser_tool(getattr(chat, 'mcp_services', None), canonical)
    try:
        if (dispatched := _dispatch_builtin(chat, canonical, call, request_id, tool_call_id, autonomy, offered, messages)) is not None:
            result, state, summary = dispatched
        else:
            args = {} if (raw_args := decode_tool_arguments(call.function.arguments)) is None else raw_args
            if not isinstance(args, dict):
                raise ValueError('arguments must be an object')
            if canonical.startswith('mcp__'):
                result, state, summary = invoke_mcp(chat, canonical, args, request_id, tool_call_id, autonomy)
                if private_browser and isinstance(result, tool_failures.Refusal):
                    activity_detail = result.detail
            elif chat.long_tasks.handles(canonical):
                result, state, summary = chat.long_tasks.invoke(
                    canonical, args, chat_delivery.turn_approval(chat, autonomy),
                    jobs=chat.user_notices, owner=not autonomy and chat.host_turn.owner_job_controls(),
                )
            elif chat.tools:
                visual = canonical in WINDOWS_DESKTOP_TOOL_NAMES or canonical == 'preview_lab_page'
                kw = {'should_stop': _stop_check(chat, autonomy)}
                if (canonical in ('windows_control_action', 'windows_manage', 'windows_launch')
                        or (not visual and getattr(chat.files, 'host_execution_enabled', False) is True)):
                    kw['owner_host_turn'] = not autonomy and chat.host_turn.host_access()
                result, state, summary = chat.tools.invoke(canonical, args, chat_delivery.turn_approval(chat, autonomy), **kw)
                if visual:
                    activity_detail = getattr(result, 'activity_detail', None)
            else:
                result, state, summary = 'The program rejected this call because the tool is unavailable.', '被拒绝', canonical
    except (json.JSONDecodeError, tool_failures.ArgumentError):
        raw = getattr(call.function, 'arguments', None)
        msg = 'The program rejected this call because the arguments are not a valid JSON object.' + (
            ' The tool received: ' + tool_failures.redact(raw).replace('\n', ' ')[:160] if isinstance(raw, str) and raw.strip() else '')
        result, state, summary = msg, '被拒绝', canonical
    except ToolRejected as exc:
        result, state, summary = str(exc), '被拒绝', canonical
    except UserError:
        raise
    except Exception as exc:
        result, activity_detail, eid = tool_failures.internal_failure(canonical, exc)
        if private_browser:
            activity_detail = activity_detail.split('；', 1)[0] + '。'
        state, summary, failure_detail = '出错', canonical, activity_detail
        _record_internal_failure(chat, canonical, eid, exc, getattr(call.function, 'arguments', None))
    text, ledger = tool_failures.finalize(result, state, activity_detail)
    structured = getattr(result, 'fix', None) is not None or getattr(result, 'received', None) is not None
    return _ToolExecution(
        text, state, summary, activity_detail,
        failure_detail or (ledger if structured else None), outcome_unknown=failure_detail is not None,
    )


def _record_internal_failure(chat, tool, error_id, exc, arguments):
    import traceback
    try:
        private_browser = private_browser_tool(getattr(chat, 'mcp_services', None), tool)
        chat.store.append(f'{chat.cfg.id}/tool-errors.jsonl', {
            'time': now(), 'error_id': error_id, 'tool': tool, 'type': type(exc).__name__,
            'arguments': tool_failures.redact(arguments) if arguments and not private_browser else None,
            'traceback': None if private_browser else tool_failures.redact(traceback.format_exc(), limit=8000),
        })
    except Exception:
        pass


def _internal_note(chat, tool, exc, arguments):
    if isinstance(exc, UserError):
        return str(exc) or type(exc).__name__
    _, detail, eid = tool_failures.internal_failure(tool, exc)
    _record_internal_failure(chat, tool, eid, exc, arguments)
    return detail


def _trace(chat, text, trace):
    from veil.tools.tools_agent import TraceLine
    started = chat.turn.trace_started
    elapsed = round(time.monotonic() - started, 1) if started is not None else None
    output = getattr(chat, 'message_receipt_output', None) if chat.turn.steered_message_ids else None
    (output or chat_delivery.turn_output(chat))(TraceLine(text, trace, chat.turn.trace_request_id, elapsed))


def _record_tool_result(chat, call, execution, result_state, display_detail, summaries, log_tool, *, canonical_name=None):
    from veil.tools.tools_agent import display_call
    name = call.function.name
    canonical = chat_tools._resolve_tool_name(chat, name) if canonical_name is None else canonical_name
    if canonical not in ('send_message', 'stay_silent', 'reply_later', 'message_interact') or result_state != '成功':
        detail = ' '.join(str(display_detail).split()) if result_state != '成功' else None
        _trace(chat, display_call(chat.cfg, name, execution.summary, result_state, detail), 'tool')
    delivery = {'result_state': result_state} if result_state != execution.state else {}
    summaries.append({'tool': name, 'path': execution.summary, 'state': execution.state, **delivery,
                      **({'failure_digest': hashlib.sha256(str(execution.failure_detail or execution.result).encode('utf-8', 'replace')).hexdigest()[:12]}
                         if result_state != '成功' else {})})
    log_tool(name, execution.summary, execution.state, **delivery)
