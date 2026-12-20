"""Program-defined tool schemas and dispatch kept out of the chat core."""
import ast
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
import time
from types import SimpleNamespace

from veil import prompts
from veil.chat.interactions import MESSAGE_INTERACT_TOOL, RecallRejected, execute_message_interact
from veil.chat.mcp_turn import connection_schemas, connection_tool
from veil.core.agent_types import UserError, _ToolExecution, identity_text, now
from veil.core.budget import ActivityState
from veil.core.facts import decode_tool_arguments, wrap_untrusted_tool_data
from veil.core.model_routing import MODEL_ROUTING_TOOL
from veil.tools import pending_approvals as approval_requests, tool_failures
from veil.tools.subagents import SUBAGENT_TOOL
from veil.tools.tool_aliases import alias_tool_schemas, resolve_tool_name

_UNSET_TOOL_SCHEMAS = object()


def render_tool_identity(schema, cfg):
    """Render names in tool descriptions without editing shared schema definitions."""
    if isinstance(schema, list):
        return [render_tool_identity(item, cfg) for item in schema]
    if isinstance(schema, dict):
        return {k: identity_text(v, cfg) if k == 'description' and isinstance(v, str)
                else render_tool_identity(v, cfg) for k, v in schema.items()}
    return schema


def _fn(name, *, description='', properties=None, required=None):
    params = {'type': 'object', 'properties': properties or {}, 'additionalProperties': False}
    if required is not None:
        params['required'] = list(required)
    return {'type': 'function', 'function': {'name': name, 'description': description, 'parameters': params}}


def _autonomy_history_schema(with_status):
    props = {'count': {'type': 'integer', 'minimum': 1, 'maximum': 10,
                       'description': 'How many recent activities to return; default 3.'}}
    if with_status:
        return _fn('autonomy_history',
                   description='See what you’ve been up to on your own, or check how many wakes you have left today. Read-only.',
                   properties={'view': {'type': 'string', 'enum': ['recent', 'wakes_today'],
                             'description': 'Recent activities (default), or today’s wake count and remaining wakes.'}, **props})
    return _fn('autonomy_history',
               description='Look up what you did during your recent autonomous activity (when you were awake on your own), newest first. Read-only.',
               properties=props)


CAPABILITY_HISTORY = _fn('capability_history',
                         description='Look up the dated record of when your abilities were added or changed. Read-only; it grants nothing.')
AUTONOMY_HISTORY = _autonomy_history_schema(False)
AUTONOMY_HISTORY_WITH_STATUS = _autonomy_history_schema(True)
AUTONOMY_SET_NEXT_WAKE = _fn(
    'set_next_wake',
    description=('Set an alarm to wake yourself at an exact local time, with a short note to your future self about why '
     '(what you want to continue, or that you want to come back to the user). You can keep several alarms; '
     'each rings once. It must be at least 15 minutes from now and no more than 7 days away. Alarms ring even '
     'when your natural rhythm is quiet or off, but count toward the daily wake limit and never ring in the '
     "user's night quiet hours. To cancel, pass an empty at and cancel set to the alarm id, or \"all\". Saved across restarts."),
    properties={'at': {'type': 'string', 'maxLength': 64, 'description': 'Local ISO timestamp, for example 2026-10-26T08:00:00; empty string to cancel.'},
     'reason': {'type': 'string', 'maxLength': 300, 'description': 'One short note to your future self: why you want to wake then.'},
     'cancel': {'type': 'string', 'maxLength': 32, 'description': 'Only with an empty at: the alarm id to cancel, or "all".'}},
    required=('at', 'reason'))
REQUEST_APPROVAL = _fn(
    'request_approval',
    description=('Send an interactive decision card to {user_name} in chat (instead of asking her to toggle things manually). '
     'Use kind "enable" (setting="mcp:<id>", "glance", or "autonomy") to ask to turn a disabled tool or feature back on; '
     '"extra_wake" when today’s autonomous wakes are used up or low and you want to come back; "budget" with amount_cny '
     'for a one-off allowance; or "action" for a decision only. A tool with its own approval card does not need a second request.'),
    properties={'kind': {'type': 'string', 'enum': ['budget', 'action', 'extra_wake', 'enable']},
     'amount_cny': {'type': 'number', 'minimum': 0, 'maximum': 50, 'description': 'budget 必填：这次活动需要的金额（元），最多 50。'},
     'setting': {'type': 'string', 'description': 'For enable: glance, autonomy, or mcp:<service id>.'},
     'summary': {'type': 'string', 'maxLength': 200, 'description': 'One sentence: exactly what you want to do.'},
     'reason': {'type': 'string', 'maxLength': 200, 'description': 'One sentence: why it cannot wait or cannot be done inside the limits.'},
     'activity': {'type': 'string', 'enum': ['autonomy', 'glance', 'chat'], 'description': 'budget 放行给哪类活动；默认 autonomy。'}},
    required=('kind', 'summary', 'reason'))
APPROVAL_EXTRA_WAKE = _fn(
    'request_approval',
    description=('Ask {user_name} for one more wake today if there’s something you want to come back to. This only sends a request; '
     'it does not change today’s budget or bypass quiet hours.'),
    properties={**{k: REQUEST_APPROVAL['function']['parameters']['properties'][k] for k in ('summary', 'reason')},
     'kind': {'type': 'string', 'enum': ['extra_wake']}},
    required=('kind', 'summary', 'reason'))
AUTONOMY_SET_WAKE_RHYTHM = _fn(
    'set_wake_rhythm',
    description=('Choose how often you wake on your own for a while. normal: the usual rhythm. quieter: fewer natural wakes. '
     'silent: no natural wakes at all (alarms you set still ring). custom: about every interval_minutes. The choice '
     'lasts minutes, then goes back to normal by itself; mode normal ends it early. Setting it again replaces the current choice.'),
    properties={'mode': {'type': 'string', 'enum': ['normal', 'quieter', 'silent', 'custom']},
     'minutes': {'type': 'integer', 'minimum': 15, 'maximum': 4320, 'description': 'How long the choice lasts (not needed for normal).'},
     'interval_minutes': {'type': 'integer', 'minimum': 30, 'maximum': 360, 'description': 'Only for custom: average minutes between natural wakes.'},
     'reason': {'type': 'string', 'maxLength': 300, 'description': 'One short sentence on why, for your future self.'}},
    required=('mode',))
SEND_MESSAGE = _fn(
    'send_message',
    properties={'text': {'type': 'string'},
     'done': {'type': 'boolean', 'description': 'true if this is your last message for now; nothing more is asked of you this turn.'}},
    required=())
STAY_SILENT = _fn('stay_silent')
REPLY_LATER = _fn(
    'reply_later',
    properties={'minutes': {'type': 'integer', 'minimum': 1}, 'at': {'type': 'string', 'maxLength': 64},
     'note': {'type': 'string', 'minLength': 1, 'maxLength': 300}, 'cancel': {'type': 'boolean'}})
RECALL_MESSAGE = _fn(
    'recall_message',
    properties={'message_id': {'type': 'string', 'minLength': 1, 'maxLength': 100}}, required=('message_id',))


def with_text(schema, entry_id):
    return {**schema, 'function': {**schema['function'], 'description': prompts.text(entry_id)}}


def send_message_schema(voice=False, files=False, stickers=False, captures=False):
    schema = deepcopy(SEND_MESSAGE)
    schema['function']['description'] = prompts.text('chat.send_message')
    props = schema['function']['parameters']['properties']
    props['reply_to'] = {'type': 'string', 'description': 'Optional chat:ID of the user message you are quoting.'}
    if voice:
        schema['function']['description'] = 'When you want the user to actually hear your voice, set voice to true. ' + schema['function']['description']
        props['voice'] = {'type': 'boolean', 'description': 'Send audio and keep the text.'}
    props['transfer'] = {'type': 'object', 'description': 'Virtual transfer in chat; no real money.',
                         'properties': {'amount': {'type': 'number'}, 'note': {'type': 'string'}}, 'required': ['amount']}
    props['gift'] = {'type': 'object', 'description': 'Virtual gift in chat; no purchase or delivery.',
                     'properties': {'icon': {'type': 'string'}, 'content': {'type': 'string'}}, 'required': ['content']}
    if stickers:
        props['sticker'] = {'type': 'string', 'maxLength': 80,
                            'description': 'Optional sticker to send as this message, written "pack/name" (see the stickers tool). A sticker always shows as its own bubble; any text sent with it appears as a separate bubble right after. You may reply with just a sticker.'}
    if files:
        props['file'] = {'type': 'string', 'minLength': 1, 'maxLength': 240,
                         'description': 'Optional path to one ordinary file inside your own workspace, e.g. "lab/game.html". The program rejects paths outside it, links, unsupported types, non-UTF-8 text, and files over 5 MB. The sent copy is a snapshot.'}
    if captures:
        props['capture_ref'] = {'type': 'string', 'minLength': 1, 'maxLength': 80,
                                'description': 'Optional capture_ref token returned by a browsing tool in this turn to send that captured view as a chat image (do not combine with file).'}
    return schema


def _repair_tool_arguments(raw):
    """Repair common model slips in JSON tool-call payloads (curly quotes, raw newlines, trailing commas)."""
    if not isinstance(raw, str) or not raw.lstrip().startswith(('{', '[')):
        return None
    text = raw.replace('\u201c', '"').replace('\u201d', '"') if '"' not in raw else raw
    out, in_string, escaped = [], False, False
    for ch in text:
        if in_string:
            if escaped:
                out.append(ch)
                escaped = False
            elif ch == '\\':
                out.append(ch)
                escaped = True
            elif ch == '"':
                out.append(ch)
                in_string = False
            elif ch in '\r\n\t':
                out.append({'\n': '\\n', '\r': '\\r', '\t': '\\t'}[ch])
            else:
                out.append(ch)
        else:
            if ch == '"':
                in_string = True
            out.append(ch)
    return re.sub(r',(\s*[}\]])', r'\1', ''.join(out))


class ChatToolsMixin:
    def tool_schemas(self, inventory=False, full=False):
        from veil.tools.tools_agent import ALLOW, AUTONOMY_DIRECT, LAB_ONLY, NATIVE, OWN_WORK, permitted_tools
        configurable = inventory or full
        host_enabled = (self.cfg.tools or {}).get('host_execution') is True
        owner = host_enabled if configurable else self.host_turn.host_access()
        task_tools = [{'type': 'function', 'function': {'name': t.name, 'description': t.description, 'parameters': t.inputSchema}}
                      for t in self.long_tasks.offered_tools(owner=host_enabled if configurable else self.host_turn.owner_job_controls())] if self.task_tools_enabled else []
        existing_tools = permitted_tools(self.tools.tools if self.tools else [], host_execution=owner)
        messaging = [send_message_schema(self.voice is not None,
                                         files=callable(self.attachment_reader) and callable(self.attachment_saver),
                                         stickers=self.sticker_library is not None,
                                         captures=callable(self.attachment_saver)),
                     with_text(RECALL_MESSAGE, 'chat.recall_message')] if (
            (self.cfg.tools and self.cfg.tools.get('enabled', True)) or (self.tools and self.tools.tools)) else []
        if messaging:
            from veil.life.virtual_cards import CARD_ACTION
            messaging.extend((CARD_ACTION, MESSAGE_INTERACT_TOOL))
        if messaging and not self.force_reply:
            choices = (STAY_SILENT, REPLY_LATER) if not self.autonomy_mode or self.reply_later_batch else (REPLY_LATER,)
            messaging.extend(with_text(s, f'chat.{s["function"]["name"]}') for s in choices)
        if messaging and self.sticker_library is not None:
            from veil.chat import stickers
            messaging.append(stickers.tool_schema(self.sticker_library))
        from veil.chat.chat_search import TOOL_SCHEMA as CHAT_SEARCH
        from veil.autonomy.thoughts import THOUGHT_TOOL
        from veil.life.life_records import LIFE_TOOL
        history = [CAPABILITY_HISTORY, AUTONOMY_HISTORY_WITH_STATUS if self.autonomy_controller else AUTONOMY_HISTORY, CHAT_SEARCH] if existing_tools or task_tools or messaging else []
        wake_tools = [AUTONOMY_SET_NEXT_WAKE, AUTONOMY_SET_WAKE_RHYTHM] if self.autonomy_controller is not None else []
        approval_tools = ([REQUEST_APPROVAL] if not self.autonomy_mode and self.tool_groups else
                          [APPROVAL_EXTRA_WAKE] if approval_requests.last_wake_slot(self) and self.autonomy_mode else [])
        profile = []
        if self.profile and history:
            from veil.chat.profile_tools import ONGOING_TOOL, PROFILE_EDIT, PROFILE_MANIFEST
            profile = [PROFILE_MANIFEST, PROFILE_EDIT, ONGOING_TOOL]
        life = ([{'type': 'function', 'function': {'name': LIFE_TOOL.name, 'description': LIFE_TOOL.description, 'parameters': LIFE_TOOL.inputSchema}}]
                if self.cfg.id == 'peter' and self.task_tools_enabled and (self.cfg.tools or {}).get('enabled', True) else [])
        schemas = [*existing_tools, *task_tools, *messaging, *history, *wake_tools, *approval_tools, *profile,
                   *([THOUGHT_TOOL] if history else []), *life, *connection_schemas(self, configurable and host_enabled)]
        if (self.tool_mode and not self.autonomy_mode and not self.glance_mode
                and getattr(self.user_notices, 'subagents', None) is not None and owner and (self.cfg.tools or {}).get('enabled', True)):
            schemas.append({'type': 'function', 'function': dict(SUBAGENT_TOOL['function'])})
        if (self.tool_mode and not self.glance_mode and getattr(self.cfg, 'models', None) is not None
                and (self.tool_groups or self.cfg.models.data.get('authorized_models') or configurable)):
            schemas.append({'type': 'function', 'function': dict(MODEL_ROUTING_TOOL['function'])})
        if self.tool_groups and not configurable:
            from veil.tools.tool_groups import effective_group, expand_schema
            kept, hidden, hidden_local_mcp = [], [], False
            for schema in schemas:
                name = schema['function']['name']
                group = effective_group(name, self.tool_groups, autonomy=self.autonomy_mode)
                if group is not None and group not in self.expanded_groups:
                    if group not in hidden:
                        hidden.append(group)
                    hidden_local_mcp |= name == 'mcp_local'
                else:
                    kept.append(schema)
            schemas = kept + ([expand_schema(hidden, local_mcp=hidden_local_mcp)] if hidden else [])
        reserved = (ALLOW | AUTONOMY_DIRECT | LAB_ONLY | OWN_WORK | NATIVE | {
            'send_message', 'recall_message', 'message_interact', 'card_action', 'stay_silent', 'reply_later', 'screen_pop',
            'capability_history', 'autonomy_history', 'search_chat_history', 'profile_manifest', 'profile_edit', 'ongoing_update',
            'thought', 'life_record', 'long_task_status', 'long_task_update', 'set_next_wake', 'set_wake_rhythm',
            'request_approval', 'expand_capability', 'stickers', 'mcp_status', 'mcp_local', 'model_routing', 'subagent',
            'experience_reflect',
        })
        schemas, active_aliases = alias_tool_schemas(schemas, self.tool_aliases, reserved)
        if overrides := prompts.tool_overrides():
            for i, schema in enumerate(schemas):
                fn = schema.get('function') or {}
                if isinstance(name := fn.get('name'), str) and name not in prompts.registry.TEXT_TOOL_IDS and name in overrides:
                    schemas[i] = {**schema, 'function': {**fn, 'description': overrides[name]}}
        schemas[:] = (render_tool_identity(s, self.cfg) for s in schemas)
        if inventory:
            from veil.tools.tool_groups import inventory as tool_inventory
            return tool_inventory(schemas, self.tool_groups, active_aliases)
        if not full:
            self.active_tool_aliases = active_aliases
        return schemas

    def expand_capability(self, arguments):
        args = json.loads(arguments or '{}')
        groups = args.get('groups') if isinstance(args, dict) else None
        if not isinstance(groups, list) or not groups or not set(args) <= {'groups', 'reason'} or any(not isinstance(i, str) for i in groups):
            return 'expand_capability needs a list of group names.', '被拒绝', 'expand_capability'
        from veil.tools.tool_groups import CHAT_WARM_REQUESTS, effective_group, groups_named
        if not (opened := groups_named(groups, self.tool_groups)):
            return "None of those groups can be opened. Choose from the groups in this tool's description.", '被拒绝', 'expand_capability'
        for group in opened:
            self.expanded_groups[group] = 1 if self.autonomy_mode else CHAT_WARM_REQUESTS + 1
        schemas = self.tool_schemas()
        names = [s['function']['name'] for s in schemas
                 if effective_group(self._resolve_tool_name(s['function']['name'], schemas), self.tool_groups, autonomy=self.autonomy_mode) in opened]
        return f'Opened: {", ".join(opened)}. Available from your next step: {", ".join(names) or "none"}.', '成功', 'expand_capability'

    def _tick_expanded_groups(self, autonomy):
        if autonomy:
            self.expanded_groups.clear()
        else:
            self.expanded_groups = {g: left - 1 for g, left in self.expanded_groups.items() if left > 1}

    def _resolve_tool_name(self, name, schemas=None):
        schemas = self.tool_schemas() if schemas is None else schemas
        active = getattr(schemas, 'aliases', self.active_tool_aliases)
        reverse = {alias: orig for orig, alias in active.items()}
        available = {reverse.get(n, n) for s in schemas if (n := s.get('function', {}).get('name')) is not None}
        return resolve_tool_name(name, self.tool_aliases, active, available)

    def canonical_tool_name(self, name):
        return {alias: orig for orig, alias in self.tool_aliases.items()}.get(name, name)

    def current_request_tool_schemas(self):
        return self.tool_schemas() if self.tool_mode and (self.cfg.tools or {}).get('max_steps', 1) != 1 else []

    def current_capability_snapshot(self, schemas=None, *, include_names=True):
        from veil.tools.tool_access import capability_policy_label
        from veil.tools.tools_agent import tool_policy
        if schemas is None:
            schemas = self._active_capability_schemas if self._active_capability_schemas is not None else self.current_request_tool_schemas()
        groups, offered_names = {}, []
        reverse = {alias: orig for orig, alias in getattr(schemas, 'aliases', self.active_tool_aliases).items()}
        for schema in schemas:
            name = schema.get('function', {}).get('name')
            if not isinstance(name, str):
                continue
            canonical = reverse.get(name, name)
            offered_names.append(name)
            policy = self.mcp_services.permission_for(canonical) if canonical.startswith('mcp__') else tool_policy(canonical)
            label = capability_policy_label(policy, canonical, self.cfg)
            if include_names:
                groups.setdefault(label, []).append(name)
            else:
                groups[label] = groups.get(label, 0) + 1
        fingerprint = hashlib.sha256('\n'.join(sorted(offered_names)).encode('utf-8')).hexdigest()[:12]
        total = sum(len(v) for v in groups.values()) if include_names else sum(groups.values())
        rows = [f'- Current attached tool definitions: {total} callable tools (set {fingerprint}).']
        rows.extend(f'- {k}: {", ".join(v)}.' if include_names else f'- {k}: {v} tools.' for k, v in groups.items())
        files = getattr(self.tools, 'files', None) if self.tools else None
        if not isinstance(getattr(files, 'tools', None), (list, tuple)):
            files = self.tools
        if not groups:
            rows = ['- No callable tools are currently offered to the model.']
            if isinstance(self.cfg.tools, dict) and self.cfg.tools.get('enabled', True) and self.tools is None:
                rows.append('- Tools are enabled for this role, but this request has no tool manager.')
        if not getattr(files, 'tools', None):
            if getattr(files, 'startup_notice', None):
                rows.append('- File tools: currently unavailable for this role or request.')
            elif self.tools and getattr(files, 'enabled', True) is False:
                rows.append('- File tools: disabled by this role configuration.')
        activity = True if self.autonomy_mode else (self.activity_enabled() if callable(self.activity_enabled) else False)
        glance = self.glance_enabled() if callable(getattr(self, 'glance_enabled', None)) else False
        rows.extend((f'- Autonomous activity: {"enabled" if activity else "paused or unavailable"}.',
                     f'- Glance: {"enabled" if glance else "paused or unavailable"}.',
                     '- VEIL enforces permissions; this list grants none.'))
        return 'CURRENT CAPABILITIES (live runtime):\n' + '\n'.join(rows)

    @property
    def capability_history_record(self):
        from veil.core.capability_state import capability_record
        return capability_record(self.store.root / self.cfg.id / 'capabilities.json')

    def record_capability_change(self, event, *, failure_context=None):
        from veil.core.capability_state import record_capability_change
        record_capability_change(self.store.root / self.cfg.id / 'capabilities.json', event, failure_context=failure_context)

    def set_activity_enabled(self, activity, enabled):
        previous = activity.enabled()
        if previous == enabled:
            return False
        activity.set(enabled)
        try:
            state = 'enabled' if enabled else 'paused'
            self.record_capability_change(
                identity_text(f'Autonomous activity was {state} by {{user_name}}; scheduled autonomous tool use is '
                              f'{"available" if enabled else "not available"} while this state remains in effect.', self.cfg),
                failure_context='未切换自主活动状态')
        except Exception:
            activity.set(previous)
            raise
        return True

    def _refresh_request_capabilities(self, messages, schemas, *, include_names=True):
        self._active_capability_schemas = schemas or []
        snapshot = self.current_capability_snapshot(self._active_capability_schemas, include_names=include_names)
        for msg in messages:
            if msg.get('role') == 'system' and msg.get('content', '').startswith('CURRENT CAPABILITIES'):
                msg['content'] = snapshot
                break

    @staticmethod
    def tool_arguments(raw):
        """JSON, Python-style dicts, a repaired JSON object, or plain text."""
        raw = raw or '{}'
        for fn in (json.loads, ast.literal_eval):
            try:
                return fn(raw)
            except (ValueError, SyntaxError, TypeError):
                pass
        if (repaired := _repair_tool_arguments(raw)) is not None:
            try:
                return json.loads(repaired)
            except (ValueError, TypeError):
                pass
        if isinstance(raw, str) and not raw.lstrip().startswith(('{', '[')):
            return raw
        raise tool_failures.ArgumentError('invalid tool arguments')

    def _dispatch_builtin(self, name, call, request_id, tool_call_id, autonomy, offered, messages):
        def jargs():
            return decode_tool_arguments(call.function.arguments)

        if name == 'send_message':
            before = len(self.sent_message_ids)
            result, state, summary = self.send_message(call.function.arguments, request_id, tool_call_id)
            if sent := self.sent_message_ids[before:]:
                result += ' ' + (f'message_id={sent[0]}' if len(sent) == 1 else 'message_ids=' + ','.join(sent))
            return result, state, summary
        if name == 'recall_message':
            args = jargs()
            msg_id = args.get('message_id') if isinstance(args, dict) else None
            if not isinstance(msg_id, str):
                return 'This recall request is not available.', '被拒绝', name
            try:
                self.publish_own_recall(self.recall_message(msg_id, 'assistant'))
                return 'Message withdrawn.', '成功', name
            except RecallRejected as exc:
                return f'Not withdrawn: {exc} The message stays as it is.', '被拒绝', name
        if name == 'screen_pop':
            args = jargs()
            files = getattr(self.tools, 'files', self.tools) if self.tools else None
            fn = getattr(files, 'invoke_screen_pop', None)
            if not isinstance(args, dict) or not callable(fn):
                return 'VEIL Desktop shell is not open; nothing was shown.', '出错', name
            return fn(args, request_id=request_id, call_id=f'{request_id}:{tool_call_id}',
                      autonomy_run_id=self.autonomy_run_id if autonomy else None, handler=self.screen_pop_handler)
        if name in ('set_next_wake', 'set_wake_rhythm'):
            args = jargs()
            if name == 'set_next_wake' and not isinstance(args, dict):
                return 'The scheduled wake was not changed because the arguments are invalid.', '被拒绝', name
            if self.autonomy_controller is None:
                return ('Scheduled wakes' if name == 'set_next_wake' else 'Wake rhythm') + ' are unavailable in this session.', '被拒绝', name
            return getattr(self.autonomy_controller, name)(args)
        if name == 'stickers':
            from veil.chat import stickers
            try:
                sargs = jargs()
            except ValueError:
                sargs = None
            send_name = getattr(offered, 'aliases', self.active_tool_aliases).get('send_message', 'send_message')
            result, state = stickers.run_tool(
                self.sticker_library, sargs, self.attachment_reader,
                send_tool=send_name if any(s.get('function', {}).get('name') == send_name for s in offered) else None,
                author=self.cfg.id)
            return result, state, name
        if name == 'search_chat_history':
            from veil.chat.chat_search import execute_chat_search
            result, state = execute_chat_search(self, jargs(), wrap_untrusted_tool_data)
            return result, state, name
        if self.profile and name in ('profile_manifest', 'profile_edit', 'ongoing_update'):
            from veil.chat.profile_tools import execute as execute_profile_tool
            return execute_profile_tool(self, call, autonomy=autonomy, request_id=request_id, tool_call_id=tool_call_id)
        simple = {
            'reply_later': lambda: self.reply_later(call.function.arguments),
            'stay_silent': self.stay_silent,
            'card_action': lambda: self.card_action(call.function.arguments),
            'message_interact': lambda: execute_message_interact(self, call.function.arguments),
            'expand_capability': lambda: self.expand_capability(call.function.arguments),
            'mcp_status': lambda: connection_tool(self, call.function, autonomy),
            'mcp_local': lambda: connection_tool(self, call.function, autonomy),
            'model_routing': lambda: self.model_router.invoke_tool(
                self, jargs(), role='glance' if self.glance_mode else 'autonomy' if autonomy else 'peter',
                messages=messages, tools=offered),
            'capability_history': lambda: (self.capability_history_record or 'No capability changes are recorded yet.', '成功', name),
            'autonomy_history': lambda: approval_requests.read_activity(self, self.tool_arguments(call.function.arguments)),
            'life_record': lambda: self.life_records.invoke(jargs()),
            'request_approval': lambda: self._request_approval(jargs()),
            'thought': lambda: self.manage_thought(jargs()),
            'subagent': lambda: self._invoke_subagent_tool(jargs(), autonomy),
        }
        return simple[name]() if name in simple else None

    def _execute_tool_call(self, call, request_id, tool_call_id, autonomy,
                           offered=_UNSET_TOOL_SCHEMAS, *, messages=None, canonical_name=None):
        from veil.windows.windows_interaction import WINDOWS_DESKTOP_TOOL_NAMES
        model_name = call.function.name
        offered = self.tool_schemas() if offered is _UNSET_TOOL_SCHEMAS else offered
        if offered is None:
            return _ToolExecution('The program rejected this call because the current step has no available tools.', '被拒绝', model_name)
        canonical_name = self._resolve_tool_name(model_name, offered) if canonical_name is None else canonical_name
        if canonical_name is None:
            return _ToolExecution('That tool is not offered on this step. Use a listed tool or open an available group.', '被拒绝', model_name)
        call = SimpleNamespace(id=getattr(call, 'id', None), function=SimpleNamespace(name=canonical_name, arguments=call.function.arguments))
        activity_detail = failure_detail = None
        try:
            dispatched = self._dispatch_builtin(canonical_name, call, request_id, tool_call_id, autonomy, offered, messages)
            if dispatched is not None:
                result, state, summary = dispatched
            else:
                args = decode_tool_arguments(call.function.arguments)
                args = {} if args is None else args
                if not isinstance(args, dict):
                    raise ValueError('arguments must be an object')
                if canonical_name.startswith('mcp__'):
                    from veil.chat.mcp_turn import invoke_mcp
                    result, state, summary = invoke_mcp(self, canonical_name, args, request_id, tool_call_id, autonomy)
                elif self.long_tasks.handles(canonical_name):
                    result, state, summary = self.long_tasks.invoke(
                        canonical_name, args, self.approval, files=self.tools, owner=not autonomy and self.host_turn.owner_job_controls())
                elif self.tools:
                    visual = canonical_name in WINDOWS_DESKTOP_TOOL_NAMES or canonical_name in ('browser', 'preview_lab_page', 'run_lab_python')
                    kwargs = {'should_stop': lambda: self.user_stop.is_set() or bool(autonomy and self.autonomy_should_yield and self.autonomy_should_yield())}
                    if not visual and getattr(self.tools, 'host_execution_enabled', False) is True:
                        kwargs['owner_host_turn'] = not autonomy and self.host_turn.host_access()
                    result, state, summary = self.tools.invoke(canonical_name, args, self.approval, **kwargs)
                    if visual:
                        activity_detail = getattr(result, 'activity_detail', None)
                else:
                    result, state, summary = 'The program rejected this call because the tool is unavailable.', '被拒绝', canonical_name
        except (json.JSONDecodeError, tool_failures.ArgumentError):
            msg = 'The program rejected this call because the arguments are not a valid JSON object.'
            if isinstance(received := getattr(call.function, 'arguments', None), str) and received.strip():
                msg += ' The tool received: ' + tool_failures.redact(received).replace('\n', ' ')[:160]
            result, state, summary = msg, '被拒绝', canonical_name
        except UserError:
            raise
        except Exception as exc:
            result, activity_detail, error_id = tool_failures.internal_failure(canonical_name, exc)
            state, summary, failure_detail = '出错', canonical_name, activity_detail
            self._record_internal_failure(canonical_name, error_id, exc, getattr(call.function, 'arguments', None))
        text, ledger = tool_failures.finalize(result, state, activity_detail)
        structured = getattr(result, 'fix', None) is not None or getattr(result, 'received', None) is not None
        return _ToolExecution(text, state, summary, activity_detail, failure_detail or (ledger if structured else None))

    def _record_internal_failure(self, tool, error_id, exc, arguments):
        import traceback
        try:
            self.store.append(f'{self.cfg.id}/tool-errors.jsonl', {
                'time': now(), 'error_id': error_id, 'tool': tool, 'type': type(exc).__name__,
                'arguments': tool_failures.redact(arguments) if arguments else None,
                'traceback': tool_failures.redact(traceback.format_exc(), limit=8000),
            })
        except Exception:
            pass

    def _internal_note(self, tool, exc, arguments):
        if isinstance(exc, UserError):
            return str(exc) or type(exc).__name__
        _text, detail, error_id = tool_failures.internal_failure(tool, exc)
        self._record_internal_failure(tool, error_id, exc, arguments)
        return detail

    def _activity_owner(self):
        owner = getattr(self, 'activity_settings', None) or getattr(self.budget, 'activity_settings', None)
        if owner is None:
            owner = ActivityState(self.store.root / self.cfg.id / 'resident-state.json')
            owner.bind(self)
        return owner

    def _subagent_model_choice(self):
        models = self.cfg.models
        if models is not None and models.selected('delegate') is not None:
            return (*models.chosen('delegate'), 'delegate')
        if override := getattr(self.model_router.turn, 'override', None):
            return override['id'], override.get('channel') or self.cfg.provider_name, dict(override['provider']), 'peter'
        return models.primary_id() if models else self.cfg.provider_name, self.cfg.provider_name, dict(self.cfg.provider), 'peter'

    def _invoke_subagent_tool(self, args, autonomy):
        subagents = getattr(self.user_notices, 'subagents', None)
        if subagents is None and self.tools is not None:
            self.user_notices.bind_background_jobs(self.tools)
            subagents = getattr(self.user_notices, 'subagents', None)
        if subagents is None:
            return 'Subagents are unavailable for this role.', '被拒绝', 'subagent'
        host_access = not autonomy and not self.glance_mode and self.host_turn.host_access()
        owner_controls = not autonomy and not self.glance_mode and self.host_turn.owner_job_controls()

        def should_stop():
            return self.user_stop.is_set() or bool(autonomy and self.autonomy_should_yield and self.autonomy_should_yield())

        def start_fn(start_args):
            route, provider_name, provider, purpose = self._subagent_model_choice()
            if self.cfg.models is not None:
                provider['_request_options'] = self.cfg.models.data['request_options'].get(purpose, {})
            selected = replace(self.cfg, provider=provider, provider_name=provider_name)
            tool_out, window = self.model_router._output_capacity(selected, purpose, True)
            step_cfg = replace(selected, max_output_tokens=tool_out or self.cfg.tools.get('max_output_tokens', self.cfg.max_output_tokens))
            files = getattr(self.tools, 'files', self.tools)
            deps = {
                'model': self.model, 'step_cfg': step_cfg, 'purpose': purpose, 'context_window': window,
                'router': self.model_router, 'route': route, 'budget': self.budget, 'store': self.store,
                'tools': self.tools, 'mcp_services': self.mcp_services if (self.cfg.tools or {}).get('enabled') else None,
                'workspace': getattr(files, 'workspace', Path(self.store.root) / self.cfg.id / 'workspace'),
                'host_access': bool(host_access and getattr(files, 'host_execution_enabled', False) is True),
                'max_steps': (self.cfg.tools or {}).get('max_steps', 0), 'parse_args': self.tool_arguments,
            }
            return subagents.start(start_args.get('task'), label=start_args.get('label', ''),
                                   cwd=start_args.get('cwd', ''), mode=start_args.get('mode', 'full'), deps=deps, should_stop=should_stop)

        return subagents.control(args, owner=owner_controls, allow_start=owner_controls and (self.cfg.tools or {}).get('enabled'),
                                 task_control=host_access, start_fn=start_fn, should_stop=should_stop)

    def _trace(self, text, trace):
        from veil.tools.tools_agent import TraceLine
        started = getattr(self, '_trace_started', None)
        self.output(TraceLine(text, trace, getattr(self, '_trace_request_id', None),
                              round(time.monotonic() - started, 1) if started is not None else None))

    def _record_tool_result(self, call, execution, result_state, display_detail, summaries, log_tool, *, canonical_name=None):
        from veil.tools.tools_agent import display_call
        name = call.function.name
        canonical_name = self._resolve_tool_name(name) if canonical_name is None else canonical_name
        if canonical_name not in ('send_message', 'stay_silent', 'reply_later', 'message_interact') or result_state != '成功':
            reason = ' '.join(str(display_detail).split()) if result_state != '成功' else None
            self._trace(display_call(self.cfg, name, execution.summary, result_state, reason), 'tool')
        delivery = {'result_state': result_state} if result_state != execution.state else {}
        summaries.append({
            'tool': name, 'path': execution.summary, 'state': execution.state, **delivery,
            **({'failure_digest': hashlib.sha256(str(execution.failure_detail or execution.result).encode('utf-8', 'replace')).hexdigest()[:12]}
               if result_state != '成功' else {}),
        })
        log_tool(name, execution.summary, execution.state, **delivery)

    def _tool_step_limits(self, autonomy):
        configured_steps = (self.cfg.tools or {}).get('max_steps', 1)
        owner = self._activity_owner()
        run_cap = getattr(self, 'autonomy_run_budget', None) if (autonomy and not self.glance_mode and self.autonomy_run_id) else None
        if autonomy and not self.glance_mode:
            run_cap = owner.wake_budget(self.cfg, self.budget)['next_run_budget_cny'] if run_cap is None else run_cap
            configured_steps = owner.autonomy_settings(self.cfg).get('max_tool_steps', configured_steps)
        self.autonomy_run_budget = run_cap
        configured_steps = configured_steps or float('inf')
        autonomy_tool_limit = min(configured_steps, self.glance_tool_limit) if self.glance_mode else configured_steps
        return run_cap, autonomy_tool_limit, configured_steps + 1 if autonomy else configured_steps
