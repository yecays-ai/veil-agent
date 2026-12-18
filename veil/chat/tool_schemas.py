"""Program-defined tool schemas kept out of the chat core (B1 2.2)."""
from copy import deepcopy

from veil import prompts
from veil.core.agent_types import identity_text


def render_tool_identity(schema, cfg):
    """Render names in tool descriptions without editing shared schema definitions."""
    if isinstance(schema, list):
        return [render_tool_identity(item, cfg) for item in schema]
    if isinstance(schema, dict):
        return {key: identity_text(value, cfg) if key == 'description' and isinstance(value, str)
                else render_tool_identity(value, cfg) for key, value in schema.items()}
    return schema


CAPABILITY_HISTORY = {'type': 'function', 'function': {
    'name': 'capability_history',
    'description': ('Look up the dated record of when your abilities were added or changed. '
                    'Read-only; it grants nothing.'),
    'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False},
}}

AUTONOMY_HISTORY = {'type': 'function', 'function': {
    'name': 'autonomy_history',
    'description': ('Look up what you did during your recent autonomous activity (when you were awake on your '
                    'own), newest first. Read-only.'),
    'parameters': {'type': 'object', 'properties': {
        'count': {'type': 'integer', 'minimum': 1, 'maximum': 10,
                  'description': 'How many recent activities to return; default 3.'},
    }, 'additionalProperties': False},
}}

AUTONOMY_HISTORY_WITH_STATUS = {'type': 'function', 'function': {
    'name': 'autonomy_history',
    'description': ('See what you’ve been up to on your own, or check how many wakes you have left today. Read-only.'),
    'parameters': {'type': 'object', 'properties': {
        'view': {'type': 'string', 'enum': ['recent', 'wakes_today'],
                 'description': 'Recent activities (default), or today’s wake count and remaining wakes.'},
        'count': {'type': 'integer', 'minimum': 1, 'maximum': 10,
                  'description': 'How many recent activities to return; default 3.'},
    }, 'additionalProperties': False},
}}

AUTONOMY_SET_NEXT_WAKE = {'type': 'function', 'function': {
    'name': 'set_next_wake',
    'description': ('Set an alarm to wake yourself at an exact local time, with a short note to your future self '
                    'about why (what you want to continue, or that you want to come back to the user). You can keep '
                    'several alarms; each rings once. It must be at least 15 minutes from now and no more than '
                    '7 days away. Alarms ring even when your natural rhythm is quiet or off, but count toward '
                    "the daily wake limit and never ring in the user's night quiet hours. To cancel, pass an empty at "
                    'and cancel set to the alarm id, or "all". Saved across restarts.'),
    'parameters': {'type': 'object', 'properties': {
        'at': {'type': 'string', 'maxLength': 64,
               'description': 'Local ISO timestamp, for example 2026-10-26T08:00:00; empty string to cancel.'},
        'reason': {'type': 'string', 'maxLength': 300,
                   'description': 'One short note to your future self: why you want to wake then.'},
        'cancel': {'type': 'string', 'maxLength': 32,
                   'description': 'Only with an empty at: the alarm id to cancel, or "all".'},
    }, 'required': ['at', 'reason'], 'additionalProperties': False},
}}

REQUEST_APPROVAL = {'type': 'function', 'function': {
    'name': 'request_approval',
    'description': (('Send an interactive decision card to {user_name} in chat (instead of asking her to toggle things '
                    'manually). Use kind "enable" (setting="mcp:<id>", "glance", or "autonomy") to ask to turn a '
                    'disabled tool or feature back on; "extra_wake" when today’s autonomous wakes are used up or '
                    'low and you want to come back; "budget" with amount_cny for a one-off allowance; or "action" '
                    'for a decision only. A tool with its own approval card does not need a second request.')),
    'parameters': {'type': 'object', 'properties': {
        'kind': {'type': 'string', 'enum': ['budget', 'action', 'extra_wake', 'enable']},
        'amount_cny': {'type': 'number', 'minimum': 0, 'maximum': 50,
                       'description': 'budget 必填：这次活动需要的金额（元），最多 50。'},
        'setting': {'type': 'string', 'description': 'For enable: glance, autonomy, or mcp:<service id>.'},
        'summary': {'type': 'string', 'maxLength': 200,
                    'description': 'One sentence: exactly what you want to do.'},
        'reason': {'type': 'string', 'maxLength': 200,
                   'description': 'One sentence: why it cannot wait or cannot be done inside the limits.'},
        'activity': {'type': 'string', 'enum': ['autonomy', 'glance', 'chat'],
                     'description': 'budget 放行给哪类活动；默认 autonomy。'},
    }, 'required': ['kind', 'summary', 'reason'], 'additionalProperties': False},
}}
# A background wake can request exactly one further wake, not other privileges.
APPROVAL_EXTRA_WAKE = {'type': 'function', 'function': {
    'name': 'request_approval',
    'description': (('Ask {user_name} for one more wake today if there’s something you want to come back to. This only sends a request; '
                    'it does not change today’s budget or bypass quiet hours.')),
    'parameters': {'type': 'object', 'properties': {
        **{key: REQUEST_APPROVAL['function']['parameters']['properties'][key] for key in ('summary', 'reason')},
        'kind': {'type': 'string', 'enum': ['extra_wake']},
    }, 'required': ['kind', 'summary', 'reason'], 'additionalProperties': False},
}}

AUTONOMY_SET_WAKE_RHYTHM = {'type': 'function', 'function': {
    'name': 'set_wake_rhythm',
    'description': ('Choose how often you wake on your own for a while. normal: the usual rhythm. quieter: fewer '
                    'natural wakes. silent: no natural wakes at all (alarms you set still ring). custom: about '
                    'every interval_minutes. The choice lasts minutes, then goes back to normal by itself; '
                    'mode normal ends it early. Setting it again replaces the current choice.'),
    'parameters': {'type': 'object', 'properties': {
        'mode': {'type': 'string', 'enum': ['normal', 'quieter', 'silent', 'custom']},
        'minutes': {'type': 'integer', 'minimum': 15, 'maximum': 4320,
                    'description': 'How long the choice lasts (not needed for normal).'},
        'interval_minutes': {'type': 'integer', 'minimum': 30, 'maximum': 360,
                             'description': 'Only for custom: average minutes between natural wakes.'},
        'reason': {'type': 'string', 'maxLength': 300,
                   'description': 'One short sentence on why, for your future self.'},
    }, 'required': ['mode'], 'additionalProperties': False},
}}


def with_text(schema, entry_id):
    """A tool definition whose description is read from the instructions registry on every request."""
    function = dict(schema['function'])
    function['description'] = prompts.text(entry_id)
    return {**schema, 'function': function}


SEND_MESSAGE = {'type': 'function', 'function': {
    'name': 'send_message',
    'description': '',  # filled from prompts/defaults/chat.send_message.md
    'parameters': {'type': 'object', 'properties': {
        'text': {'type': 'string'},
        # some models never end a step with empty text; this lets Peter end his own turn.
        'done': {'type': 'boolean', 'description': 'true if this is your last message for now; nothing more is asked of you this turn.'}},
                   'required': [], 'additionalProperties': False},
}}

STAY_SILENT = {'type': 'function', 'function': {
    'name': 'stay_silent',
    'description': '',  # prompts/defaults/chat.stay_silent.md
    'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False},
}}

REPLY_LATER = {'type': 'function', 'function': {
    'name': 'reply_later',
    'description': '',  # prompts/defaults/chat.reply_later.md
    'parameters': {'type': 'object', 'properties': {
        'minutes': {'type': 'integer', 'minimum': 1},
        'at': {'type': 'string', 'maxLength': 64},
        'note': {'type': 'string', 'minLength': 1, 'maxLength': 300},
        'cancel': {'type': 'boolean'},
    }, 'additionalProperties': False},
}}


def send_message_schema(voice=False, files=False, stickers=False, captures=False):
    schema = deepcopy(SEND_MESSAGE)
    schema['function']['description'] = prompts.text('chat.send_message')
    properties = schema['function']['parameters']['properties']
    properties['reply_to'] = {'type': 'string', 'description': 'Optional chat:ID of the user message you are quoting.'}
    if voice:
        schema['function']['description'] = (
            'When you want the user to actually hear your voice, set voice to true. '
            + schema['function']['description'])
        properties['voice'] = {'type': 'boolean', 'description': 'Send audio and keep the text.'}
    properties['transfer'] = {
        'type': 'object', 'description': 'Virtual transfer in chat; no real money.',
        'properties': {'amount': {'type': 'number'}, 'note': {'type': 'string'}},
        'required': ['amount'],
    }
    properties['gift'] = {
        'type': 'object', 'description': 'Virtual gift in chat; no purchase or delivery.',
        'properties': {'icon': {'type': 'string'}, 'content': {'type': 'string'}},
        'required': ['content'],
    }
    if stickers:
        properties['sticker'] = {
            'type': 'string', 'maxLength': 80,
            'description': 'Optional sticker to send as this message, written "pack/name" (see the stickers tool). '
                           'A sticker always shows as its own bubble; any text sent with it appears as a '
                           'separate bubble right after. You may reply with just a sticker.'}
    if files:
        properties['file'] = {
            'type': 'string', 'minLength': 1, 'maxLength': 240,
            'description': ('Optional path to one ordinary file inside your own workspace, e.g. '
                            '"lab/game.html". The program rejects paths outside it, links, unsupported '
                            'types, non-UTF-8 text, and files over 5 MB. The sent copy is a snapshot.')}
    if captures:
        properties['capture_ref'] = {
            'type': 'string', 'minLength': 1, 'maxLength': 80,
            'description': ('Optional capture_ref token returned by a browsing tool in this turn to send that '
                            'captured view as a chat image (do not combine with file).')}
    return schema


RECALL_MESSAGE = {'type': 'function', 'function': {
    'name': 'recall_message',
    'description': '',  # prompts/defaults/chat.recall_message.md
    'parameters': {'type': 'object', 'properties': {
        'message_id': {'type': 'string', 'minLength': 1, 'maxLength': 100}},
        'required': ['message_id'], 'additionalProperties': False},
}}

import ast
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import time

from veil.chat.request_context import (
    wrap_untrusted_tool_data,
)
from veil.core.budget import ActivityState
from veil.core.agent_types import (
    UserError, _ToolExecution,
    now,
)
from veil.core.facts import (
    decode_tool_arguments,
)
from veil.core.model_routing import MODEL_ROUTING_TOOL


def _repair_tool_arguments(raw):
    """Repair the usual model slips in a JSON tool-call payload (ticket 408).

    Models often send a passage verbatim: smart quotes copied from chat, literal newlines inside
    a JSON string, or a trailing comma. None of that changes what the model meant, so repair it
    once before refusing the call. Payloads that are still broken afterwards are refused as before.
    """
    if not isinstance(raw, str) or not raw.lstrip().startswith(('{', '[')):
        return None
    text = raw
    if '"' not in text:
        # The model used curly quotes as the JSON delimiters; nothing else can be meant.
        text = text.replace('\u201c', '"').replace('\u201d', '"')
    out = []
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                out.append(char)
                escaped = False
            elif char == '\\':
                out.append(char)
                escaped = True
            elif char == '"':
                out.append(char)
                in_string = False
            elif char in '\r\n\t':
                out.append({'\n': '\\n', '\r': '\\r', '\t': '\\t'}[char])
            else:
                out.append(char)
        else:
            if char == '"':
                in_string = True
            out.append(char)
    return re.sub(r',(\s*[}\]])', r'\1', ''.join(out))


from veil.chat.chat_search import safe_tool_activity_detail
def capability_record(tools):
    record = getattr(tools, 'capability_record', None) if tools else None
    return record if isinstance(record, str) else None


from veil.chat.interactions import MESSAGE_INTERACT_TOOL, RecallRejected, execute_message_interact
from veil.chat.mcp_turn import connection_schemas, connection_tool
from veil.tools.tool_aliases import alias_tool_schemas, resolve_tool_name
from veil.tools import approval_requests, tool_failures
from veil.tools.subagents import SUBAGENT_TOOL

_UNSET_TOOL_SCHEMAS = object()


class ChatToolsMixin:
    def tool_schemas(self, inventory=False, full=False):
        from veil.tools.tools_agent import permitted_tools
        configurable = inventory or full
        host_enabled = (self.cfg.tools or {}).get('host_execution') is True
        owner = host_enabled if configurable else self.host_turn.host_access()
        task_tools = [{'type': 'function', 'function': {
            'name': tool.name, 'description': tool.description, 'parameters': tool.inputSchema}}
            for tool in self.long_tasks.offered_tools(owner=(host_enabled if configurable else self.host_turn.owner_job_controls()))] if self.task_tools_enabled else []
        existing_tools = permitted_tools(self.tools.tools if self.tools else [], host_execution=owner)
        messaging = [send_message_schema(self.voice is not None,
                                         files=callable(self.attachment_reader)
                                         and callable(self.attachment_saver),
                                         stickers=self.sticker_library is not None,
                                         captures=callable(self.attachment_saver)),
                     with_text(RECALL_MESSAGE, 'chat.recall_message')] if (
            (self.cfg.tools and self.cfg.tools.get('enabled', True))
            or (self.tools and self.tools.tools)) else []
        if messaging:
            from veil.life.virtual_cards import CARD_ACTION
            messaging.extend((CARD_ACTION, MESSAGE_INTERACT_TOOL))
        if messaging and not self.force_reply:
            choices = (STAY_SILENT, REPLY_LATER) if not self.autonomy_mode or self.reply_later_batch else (REPLY_LATER,)
            messaging.extend(with_text(schema, f'chat.{schema["function"]["name"]}') for schema in choices)
        if messaging and self.sticker_library is not None:
            from veil.chat import stickers
            messaging.append(stickers.tool_schema(self.sticker_library))
        from veil.chat.chat_search import TOOL_SCHEMA as CHAT_SEARCH
        activity_tool = AUTONOMY_HISTORY_WITH_STATUS if self.autonomy_controller else AUTONOMY_HISTORY
        history = [CAPABILITY_HISTORY, activity_tool, CHAT_SEARCH] if existing_tools or task_tools or messaging else []
        wake_tools = [AUTONOMY_SET_NEXT_WAKE, AUTONOMY_SET_WAKE_RHYTHM] if self.autonomy_controller is not None else []
        last_wake = approval_requests.last_wake_slot(self)
        approval_tools = ([REQUEST_APPROVAL] if not self.autonomy_mode and self.tool_groups else
                          [APPROVAL_EXTRA_WAKE] if last_wake and self.autonomy_mode else [])
        profile = []
        if self.profile and history:
            from veil.tools.learned_tools import PROFILE_MANIFEST, PROFILE_EDIT, ONGOING_TOOL
            profile = [PROFILE_MANIFEST, PROFILE_EDIT, ONGOING_TOOL]
        from veil.autonomy.thoughts import THOUGHT_TOOL
        from veil.life.life_records import LIFE_TOOL
        thought = [THOUGHT_TOOL] if history else []
        mcp_tools = connection_schemas(self, configurable and host_enabled)
        schemas = [*existing_tools, *task_tools, *messaging, *history, *wake_tools, *approval_tools, *profile, *thought, *([{'type': 'function', 'function': {'name': LIFE_TOOL.name, 'description': LIFE_TOOL.description, 'parameters': LIFE_TOOL.inputSchema}}] if self.cfg.id == 'peter' and self.task_tools_enabled and (self.cfg.tools or {}).get('enabled', True) else []),
                   *mcp_tools]
        if (self.tool_mode and not self.autonomy_mode and not self.glance_mode
                and getattr(self.user_notices, 'subagents', None) is not None
                and (owner and (self.cfg.tools or {}).get('enabled', True))):
            schemas.append({'type': 'function', 'function': dict(SUBAGENT_TOOL['function'])})
        if self.tool_mode and not self.glance_mode and getattr(self.cfg, 'models', None) is not None and (self.tool_groups or self.cfg.models.data.get('authorized_models') or inventory or full):
            schemas.append({'type': 'function', 'function': dict(MODEL_ROUTING_TOOL['function'])})
        if self.tool_groups and not configurable:
            from veil.tools.tool_groups import effective_group, expand_schema
            kept, hidden = [], []
            hidden_local_mcp = False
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
        from veil.tools.tools_agent import ALLOW, AUTONOMY_DIRECT, LAB_ONLY, NATIVE, OWN_WORK
        reserved_names = (ALLOW | AUTONOMY_DIRECT | LAB_ONLY | OWN_WORK | NATIVE | {
            'send_message', 'recall_message', 'message_interact', 'card_action', 'stay_silent', 'reply_later', 'screen_pop',
            'capability_history', 'autonomy_history', 'search_chat_history', 'profile_manifest', 'profile_edit',
            'thought', 'life_record', 'long_task_status', 'long_task_update', 'set_next_wake', 'set_wake_rhythm',
            'request_approval', 'expand_capability', 'stickers', 'mcp_status', 'mcp_local', 'model_routing', 'subagent',
            'experience_reflect',  # retired callable name must not be repurposed by old alias settings
        })
        schemas, active_aliases = alias_tool_schemas(
            schemas, self.tool_aliases, reserved_names)
        # overrides are keyed by the name the model sees (after aliasing), and are applied
        # to a copy so the module-level default schemas are never rewritten in place.
        overrides = prompts.tool_overrides()
        if overrides:
            for index, schema in enumerate(schemas):
                function = schema.get('function') or {}
                name = function.get('name')
                if (isinstance(name, str) and name not in prompts.registry.TEXT_TOOL_IDS
                        and name in overrides):
                    schemas[index] = {**schema, 'function': {**function, 'description': overrides[name]}}
        schemas[:] = (render_tool_identity(schema, self.cfg) for schema in schemas)
        if inventory:
            from veil.tools.tool_groups import inventory as tool_inventory
            return tool_inventory(schemas, self.tool_groups, active_aliases)
        if not full:
            self.active_tool_aliases = active_aliases
        return schemas

    def expand_capability(self, arguments):
        args = json.loads(arguments or '{}')
        groups = args.get('groups') if isinstance(args, dict) else None
        if (not isinstance(groups, list) or not groups or not set(args) <= {'groups', 'reason'}
                or any(not isinstance(item, str) for item in groups)):
            return 'expand_capability needs a list of group names.', '被拒绝', 'expand_capability'
        from veil.tools.tool_groups import CHAT_WARM_REQUESTS, effective_group, groups_named
        opened = groups_named(groups, self.tool_groups)
        if not opened:
            return ('None of those groups can be opened. Choose from the groups in this tool\'s description.',
                    '被拒绝', 'expand_capability')
        for group in opened:
            self.expanded_groups[group] = 1 if self.autonomy_mode else CHAT_WARM_REQUESTS + 1
        schemas = self.tool_schemas()
        names = [schema['function']['name'] for schema in schemas
                 if effective_group(self._resolve_tool_name(schema['function']['name'], schemas),
                                    self.tool_groups, autonomy=self.autonomy_mode) in opened]
        return (f'Opened: {", ".join(opened)}. Available from your next step: {", ".join(names) or "none"}.',
                '成功', 'expand_capability')

    def _tick_expanded_groups(self, autonomy):
        """Called once at the start of each request: an autonomous wake starts closed, chat groups age out."""
        if autonomy:
            self.expanded_groups.clear()
            return
        self.expanded_groups = {group: left - 1 for group, left in self.expanded_groups.items() if left > 1}

    def _resolve_tool_name(self, name, schemas=None):
        schemas = self.tool_schemas() if schemas is None else schemas
        active = getattr(schemas, 'aliases', self.active_tool_aliases)
        reverse = {alias: original for original, alias in active.items()}
        model_names = {schema.get('function', {}).get('name') for schema in schemas}
        available = {reverse.get(tool_name, tool_name) for tool_name in model_names}
        available.discard(None)
        return resolve_tool_name(name, self.tool_aliases, active, available)

    def canonical_tool_name(self, name):
        reverse = {alias: original for original, alias in self.tool_aliases.items()}
        return reverse.get(name, name)

    def current_request_tool_schemas(self):
        config = self.cfg.tools or {}
        if self.tool_mode and config.get('max_steps', 1) != 1:
            return self.tool_schemas()
        return []

    def current_capability_snapshot(self, schemas=None, *, include_names=True):
        """Describe only abilities the program will actually offer on this request.

        ``include_names=False`` is the request-budget fallback: it keeps the
        permission groups and counts but drops the name list, which is already
        carried by the attached tool definitions. The web panel always asks for
        names so its inventory stays complete.
        """
        from veil.tools.tool_access import capability_policy_label
        from veil.tools.tools_agent import tool_policy
        if schemas is None:
            schemas = (self._active_capability_schemas if self._capability_request_active
                       else self.current_request_tool_schemas())
        # The attached schemas already carry names and instructions; repeat only live state here.
        groups = {}
        offered_names = []
        for schema in schemas:
            name = schema.get('function', {}).get('name')
            if not isinstance(name, str):
                continue
            canonical_name = self._resolve_tool_name(name, schemas) or name
            offered_names.append(name)
            policy = (self.mcp_services.permission_for(canonical_name)
                      if canonical_name.startswith('mcp__') else tool_policy(canonical_name))
            label = capability_policy_label(policy, canonical_name, self.cfg)
            if include_names:
                groups.setdefault(label, []).append(name)
            else:
                groups[label] = groups.get(label, 0) + 1
        fingerprint = hashlib.sha256('\n'.join(sorted(offered_names)).encode('utf-8')).hexdigest()[:12]
        count = (sum(len(names) for names in groups.values()) if include_names else sum(groups.values()))
        rows = [f'- Current attached tool definitions: {count} callable tools (set {fingerprint}).']
        if include_names:
            rows.extend(f'- {label}: {", ".join(names)}.' for label, names in groups.items())
        else:
            rows.extend(f'- {label}: {count} tools.' for label, count in groups.items())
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
        activity = (True if self.autonomy_mode else
                    self.activity_enabled() if callable(self.activity_enabled) else False)
        rows.append(f'- Autonomous activity: {"enabled" if activity else "paused or unavailable"}.')
        glance = self.glance_enabled() if callable(getattr(self, 'glance_enabled', None)) else False
        rows.append(f'- Glance: {"enabled" if glance else "paused or unavailable"}.')
        rows.append('- VEIL enforces permissions; this list grants none.')
        return 'CURRENT CAPABILITIES (live runtime):\n' + '\n'.join(rows)

    @property
    def capability_history_record(self):
        record = capability_record(self.tools)
        if record:
            return record
        path = self.store.root / self.cfg.id / 'capabilities.json'
        try:
            row = json.loads(path.read_text(encoding='utf-8'))
            updates = row.get('capability_updates', [])
            from veil.core.capability_state import local_stamp
            lines = [f'{local_stamp(item["at"])}: {item["text"]}' for item in updates
                     if isinstance(item, dict) and isinstance(item.get('at'), str)
                     and isinstance(item.get('text'), str)]
            return ('CAPABILITY RECORD (program-maintained; use it when asked what changed, do not claim an '
                    'unlisted permission).\n' + '\n'.join(lines)) if lines else None
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def record_capability_change(self, event):
        files = getattr(self.tools, 'files', None) if self.tools else None
        if files is None:
            files = self.tools
        recorder = getattr(files, 'record_capability_change', None) if files else None
        if callable(recorder):
            return recorder(event)
        from veil.core.capability_state import capability_lock, save_capabilities
        path = self.store.root / self.cfg.id / 'capabilities.json'
        with capability_lock(path):
            try:
                row = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
                if not isinstance(row, dict):
                    raise ValueError('invalid capability record')
                updates = row.get('capability_updates')
                updates = updates if isinstance(updates, list) else []
                if not updates or not isinstance(updates[-1], dict) or updates[-1].get('text') != event:
                    updates = [*updates[-20:], {'at': datetime.now(timezone.utc).isoformat(), 'text': event}]
                row['capability_updates'] = updates
                save_capabilities(path, row)
            except Exception as exc:
                raise UserError('能力记录无法保存，未切换自主活动状态；请保留 data 文件夹。') from exc

    def set_activity_enabled(self, activity, enabled):
        previous = activity.enabled()
        if previous == enabled:
            return False
        activity.set(enabled)
        try:
            state = 'enabled' if enabled else 'paused'
            self.record_capability_change(
                identity_text(f'Autonomous activity was {state} by {{user_name}}; scheduled autonomous tool use is '
                f'{"available" if enabled else "not available"} while this state remains in effect.', self.cfg))
        except Exception:
            activity.set(previous)
            raise
        return True

    def _refresh_request_capabilities(self, messages, schemas, *, include_names=True):
        self._active_capability_schemas = schemas or []
        snapshot = self.current_capability_snapshot(self._active_capability_schemas,
                                                    include_names=include_names)
        for message in messages:
            if message.get('role') == 'system' and message.get('content', '').startswith('CURRENT CAPABILITIES'):
                message['content'] = snapshot
                break


    @staticmethod
    def tool_arguments(raw):
        """JSON, Python-style dicts, a repaired JSON object, or plain text."""
        raw = raw or '{}'
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            pass
        try:
            return ast.literal_eval(raw)
        except (ValueError, SyntaxError, TypeError):
            pass
        repaired = _repair_tool_arguments(raw)
        if repaired is not None:
            try:
                return json.loads(repaired)
            except (ValueError, TypeError):
                pass
        if isinstance(raw, str) and not raw.lstrip().startswith(('{', '[')):
            return raw
        raise tool_failures.ArgumentError('invalid tool arguments')

    def _execute_tool_call(self, call, request_id, tool_call_id, autonomy,
                           offered=_UNSET_TOOL_SCHEMAS):
        from veil.windows.windows_interaction import WINDOWS_DESKTOP_TOOL_NAMES
        from types import SimpleNamespace
        model_name = call.function.name
        if offered is _UNSET_TOOL_SCHEMAS:
            offered = self.tool_schemas()
        if offered is None:
            return _ToolExecution(
                'The program rejected this call because the current step has no available tools.',
                '被拒绝', model_name)
        canonical_name = self._resolve_tool_name(model_name, offered)
        if canonical_name is None:
            return _ToolExecution(
                'That tool is not offered on this step. Use a listed tool or open an available group.',
                '被拒绝', model_name)
        call = SimpleNamespace(id=getattr(call, 'id', None), function=SimpleNamespace(
            name=canonical_name, arguments=call.function.arguments))
        def json_arguments():
            return decode_tool_arguments(call.function.arguments)

        activity_detail = None
        failure_detail = None
        try:
            checkpoint_verified = False
            if call.function.name == 'send_message':
                before = len(self.sent_message_ids)
                result, state, summary = self.send_message(call.function.arguments, request_id, tool_call_id)
                sent = self.sent_message_ids[before:]
                if sent:
                    result += ' ' + (f'message_id={sent[0]}' if len(sent) == 1 else 'message_ids=' + ','.join(sent))
            elif call.function.name == 'reply_later':
                result, state, summary = self.reply_later(call.function.arguments)
            elif call.function.name == 'stay_silent':
                result, state, summary = self.stay_silent()
            elif call.function.name == 'card_action':
                result, state, summary = self.card_action(call.function.arguments)
            elif call.function.name == 'message_interact':
                result, state, summary = execute_message_interact(self, call.function.arguments)
            elif call.function.name == 'recall_message':
                args = json_arguments()
                message_id = args.get('message_id') if isinstance(args, dict) else None
                if not isinstance(message_id, str):
                    result, state = 'This recall request is not available.', '被拒绝'
                else:
                    try:
                        self.publish_own_recall(self.recall_message(message_id, 'assistant'))
                    except RecallRejected as exc:
                        result, state = f'Not withdrawn: {exc} The message stays as it is.', '被拒绝'
                    else:
                        result, state = 'Message withdrawn.', '成功'
                summary = 'recall_message'
            elif call.function.name == 'expand_capability':
                result, state, summary = self.expand_capability(call.function.arguments)
            elif call.function.name in ('mcp_status', 'mcp_local'):
                result, state, summary = connection_tool(self, call.function, autonomy)
            elif call.function.name == 'model_routing':
                ctx = getattr(self.model_router.turn, 'tool_request', {})
                result, state, summary = self.model_router.invoke_tool(self, json_arguments(), role='glance' if self.glance_mode else 'autonomy' if autonomy else 'peter', messages=ctx.get('messages'), tools=ctx.get('tools'))
            elif call.function.name == 'capability_history':
                result = self.capability_history_record or 'No capability changes are recorded yet.'
                state, summary = '成功', 'capability_history'
            elif call.function.name == 'screen_pop':
                args = json_arguments()
                files = getattr(self.tools, 'files', self.tools) if self.tools else None
                invoke_screen_pop = getattr(files, 'invoke_screen_pop', None)
                if not isinstance(args, dict) or not callable(invoke_screen_pop):
                    result, state, summary = 'VEIL Desktop shell is not open; nothing was shown.', '出错', 'screen_pop'
                else:
                    result, state, summary = invoke_screen_pop(
                        args, request_id=request_id, call_id=f'{request_id}:{tool_call_id}',
                        autonomy_run_id=self.autonomy_run_id if autonomy else None,
                        handler=self.screen_pop_handler)
            elif self.profile and call.function.name in ('profile_manifest', 'profile_edit', 'ongoing_update'):
                from veil.chat.profile_tools import execute as execute_profile_tool
                result, state, summary = execute_profile_tool(
                    self, call, autonomy=autonomy, request_id=request_id, tool_call_id=tool_call_id)
            elif call.function.name == 'autonomy_history':
                result, state, summary = approval_requests.read_activity(self, self.tool_arguments(call.function.arguments))
            elif call.function.name == 'search_chat_history':
                from veil.chat.chat_search import execute_chat_search
                result, state = execute_chat_search(self, json_arguments(),
                                                    wrap_untrusted_tool_data)
                summary = 'search_chat_history'
            elif call.function.name == 'stickers':
                from veil.chat import stickers
                try:
                    sticker_args = json_arguments()
                except ValueError:
                    sticker_args = None
                send_name = getattr(offered, 'aliases', self.active_tool_aliases).get('send_message', 'send_message')
                result, state = stickers.run_tool(
                    self.sticker_library, sticker_args, self.attachment_reader,
                    send_tool=send_name if self._resolve_tool_name(send_name, offered) else None,
                    author=self.cfg.id)
                summary = 'stickers'
            elif call.function.name == 'life_record':
                result, state, summary = self.life_records.invoke(json_arguments())
            elif call.function.name == 'set_next_wake':
                args = json_arguments()
                if not isinstance(args, dict):
                    result, state, summary = 'The scheduled wake was not changed because the arguments are invalid.', '被拒绝', 'set_next_wake'
                elif self.autonomy_controller is None:
                    result, state, summary = 'Scheduled wakes are unavailable in this session.', '被拒绝', 'set_next_wake'
                else:
                    result, state, summary = self.autonomy_controller.set_next_wake(args)
            elif call.function.name == 'request_approval':
                args = json_arguments()
                result, state, summary = self._request_approval(args)
            elif call.function.name == 'thought':
                result, state, summary = self.thoughts.invoke(json_arguments())
            elif call.function.name == 'set_wake_rhythm':
                args = json_arguments()
                if self.autonomy_controller is None:
                    result, state, summary = 'Wake rhythm is unavailable in this session.', '被拒绝', 'set_wake_rhythm'
                else:
                    result, state, summary = self.autonomy_controller.set_wake_rhythm(args)
            elif call.function.name == 'subagent':
                args = json_arguments()
                result, state, summary = self._invoke_subagent_tool(args, autonomy)
            else:
                # some models send empty or null arguments for tools without parameters.
                args = json_arguments()
                if args is None:
                    args = {}
                if not isinstance(args, dict):
                    raise ValueError('arguments must be an object')
                if call.function.name.startswith('mcp__'):
                    from veil.chat.mcp_turn import invoke_mcp
                    result, state, summary = invoke_mcp(self, call.function.name, args, request_id, tool_call_id, autonomy)
                elif self.long_tasks.handles(call.function.name):
                    result, state, summary = self.long_tasks.invoke(call.function.name, args,
                                                                    self.approval, files=self.tools, owner=not autonomy and self.host_turn.owner_job_controls())
                    checkpoint_verified = self.long_tasks.take_checkpoint_verified()
                elif self.tools:
                    summary = (self.tools.preview_summary(call.function.name, args)
                               if hasattr(self.tools, 'preview_summary') else call.function.name)
                    should_stop = lambda: (self.user_stop.is_set() or bool(autonomy and self.autonomy_should_yield and self.autonomy_should_yield()))
                    if call.function.name in WINDOWS_DESKTOP_TOOL_NAMES or call.function.name in ('browser', 'preview_lab_page', 'run_lab_python'):
                        result, state, summary = self.tools.invoke(call.function.name, args, self.approval, should_stop=should_stop)
                        activity_detail = getattr(result, 'activity_detail', None)
                    else:
                        kwargs = {'should_stop': should_stop}
                        if getattr(self.tools, 'host_execution_enabled', False) is True:
                            kwargs['owner_host_turn'] = (not autonomy and self.host_turn.host_access())
                        result, state, summary = self.tools.invoke(call.function.name, args, self.approval, **kwargs)
                else:
                    result, state, summary = 'The program rejected this call because the tool is unavailable.', '被拒绝', call.function.name
        except (json.JSONDecodeError, tool_failures.ArgumentError):
            message = 'The program rejected this call because the arguments are not a valid JSON object.'
            received = getattr(call.function, 'arguments', None)
            if isinstance(received, str) and received.strip():
                # this path used to echo the raw arguments.  It
                # goes through the same redaction as every other failure now.
                message += ' The tool received: ' + tool_failures.redact(received).replace('\n', ' ')[:160]
            result, state, summary = message, '被拒绝', call.function.name
        except UserError:
            # Authored control-flow messages (UserError / RequestFailed /
            # BudgetExceeded) keep their own wording and their own handling.
            raise
        except Exception as exc:
            # this used to be reported as "the arguments are not a valid
            # JSON object" (409's leftover), which disguised program failures as
            # Peter's mistake.  Catching every ordinary exception gives all tools -
            # including ones added later - the same safe backstop instead of letting
            # an unexpected error escape with no explanation.  The exception text may
            # hold local paths or file contents, so only the type name and a
            # trackable id leave this block; the traceback goes to the local-only
            # tool-errors.jsonl.
            result, activity_detail, error_id = tool_failures.internal_failure(
                call.function.name, exc)
            state, summary = '出错', call.function.name
            failure_detail = activity_detail
            self._record_internal_failure(call.function.name, error_id, exc,
                                          getattr(call.function, 'arguments', None))
        text, ledger = tool_failures.finalize(result, state, activity_detail)
        structured = (getattr(result, 'fix', None) is not None
                      or getattr(result, 'received', None) is not None)
        return _ToolExecution(text, state, summary, checkpoint_verified, activity_detail,
                              failure_detail or (ledger if structured else None))

    def _record_internal_failure(self, tool, error_id, exc, arguments):
        """Keep the original program error locally; only its id leaves the machine.

        Ticket 415: the exception text can contain local paths, file contents or
        credentials, so it never reaches the model, the activity ledger or the
        investigation checkpoint.  This file stays on this computer.
        """
        import traceback
        try:
            self.store.append(f'{self.cfg.id}/tool-errors.jsonl', {
                'time': now(), 'error_id': error_id, 'tool': tool,
                'type': type(exc).__name__,
                'arguments': safe_tool_activity_detail(arguments) if arguments else None,
                'traceback': safe_tool_activity_detail(traceback.format_exc(), limit=8000),
            })
        except Exception:
            pass

    def _internal_note(self, tool, exc, arguments):
        """Safe one-line note for a failure that escaped the tool funnel."""
        if isinstance(exc, UserError):
            # UserError / RequestFailed / BudgetExceeded are authored program messages
            # meant to be read; they carry no local paths, so keep their own wording.
            return str(exc) or type(exc).__name__
        text, detail, error_id = tool_failures.internal_failure(tool, exc)
        self._record_internal_failure(tool, error_id, exc, arguments)
        return detail

    def _activity_owner(self):
        owner = getattr(self, 'activity_settings', None) or getattr(self.budget, 'activity_settings', None)
        if owner is None:
            owner = ActivityState(self.store.root / self.cfg.id / 'resident-state.json'); owner.bind(self)
        return owner

    def _subagent_model_choice(self):
        models = self.cfg.models
        if models is not None and models.selected('delegate') is not None:
            return (*models.chosen('delegate'), 'delegate')
        override = getattr(self.model_router.turn, 'override', None)
        if override:
            return override['id'], override.get('channel') or self.cfg.provider_name, dict(override['provider']), 'peter'
        route = models.primary_id() if models else self.cfg.provider_name
        return route, self.cfg.provider_name, dict(self.cfg.provider), 'peter'

    def _invoke_subagent_tool(self, args, autonomy):
        subagents = getattr(self.user_notices, 'subagents', None)
        if subagents is None and self.tools is not None:
            self.user_notices.bind_background_jobs(self.tools)
            subagents = getattr(self.user_notices, 'subagents', None)
        if subagents is None:
            return 'Subagents are unavailable for this role.', '被拒绝', 'subagent'
        host_access = not autonomy and not self.glance_mode and self.host_turn.host_access()
        owner_controls = not autonomy and not self.glance_mode and self.host_turn.owner_job_controls()
        should_stop = lambda: (self.user_stop.is_set()
                               or bool(autonomy and self.autonomy_should_yield and self.autonomy_should_yield()))

        def start_fn(start_args):
            route, provider_name, provider, purpose = self._subagent_model_choice()
            if self.cfg.models is not None:
                provider['_request_options'] = self.cfg.models.data['request_options'].get(purpose, {})
            selected = replace(self.cfg, provider=provider, provider_name=provider_name)
            tool_out, window = self.model_router._output_capacity(selected, purpose, True)
            step_cfg = replace(selected, max_output_tokens=tool_out or self.cfg.tools.get('max_output_tokens', self.cfg.max_output_tokens))
            files = getattr(self.tools, 'files', self.tools)
            workspace = getattr(files, 'workspace', Path(self.store.root) / self.cfg.id / 'workspace')
            deps = {
                'model': self.model, 'step_cfg': step_cfg, 'purpose': purpose, 'context_window': window,
                'router': self.model_router, 'route': route, 'budget': self.budget, 'store': self.store,
                'tools': self.tools,
                'mcp_services': self.mcp_services if (self.cfg.tools or {}).get('enabled') else None,
                'workspace': workspace,
                'host_access': bool(host_access and getattr(files, 'host_execution_enabled', False) is True),
                'max_steps': (self.cfg.tools or {}).get('max_steps', 0),
                'parse_args': self.tool_arguments,
            }
            return subagents.start(
                start_args.get('task'), label=start_args.get('label', ''),
                cwd=start_args.get('cwd', ''), mode=start_args.get('mode', 'full'),
                deps=deps, should_stop=should_stop,
            )

        return subagents.control(
            args, owner=owner_controls,
            allow_start=owner_controls and (self.cfg.tools or {}).get('enabled'),
            task_control=host_access, start_fn=start_fn, should_stop=should_stop,
        )

    def _trace(self, text, trace):
        """show a tool line or the model's reasoning inside this reply's thinking block."""
        from veil.tools.tools_agent import TraceLine
        started = getattr(self, '_trace_started', None)
        self.output(TraceLine(text, trace, getattr(self, '_trace_request_id', None),
                              round(time.monotonic() - started, 1) if started is not None else None))

    def _record_tool_result(self, call, execution, result_state, display_detail, summaries, log_tool):
        from veil.tools.tools_agent import display_call
        name = call.function.name
        canonical_name = self._resolve_tool_name(name)
        # a successful message is already its own bubble, and choosing silence or a later reply
        # should leave nothing in Lan's chat; the activity page still records every call.
        if canonical_name not in ('send_message', 'stay_silent', 'reply_later', 'message_interact') or result_state != '成功':
            # the failure text can carry program lines; keep the trace
            # one line so it stays readable in the chat's thinking block.
            reason = ' '.join(str(display_detail).split()) if result_state != '成功' else None
            self._trace(display_call(self.cfg, name, execution.summary, result_state, reason), 'tool')
        delivery = {'result_state': result_state} if result_state != execution.state else {}
        summaries.append({'tool': name, 'path': execution.summary,
                          'state': execution.state, **delivery,
                          **({'failure_digest': hashlib.sha256(
                              str(execution.failure_detail or execution.result).encode('utf-8', 'replace')
                          ).hexdigest()[:12]} if result_state != '成功' else {})})
        verified = {'checkpoint_verified': True} if execution.checkpoint_verified else {}
        log_tool(name, execution.summary, execution.state, **verified, **delivery)

    def _tool_step_limits(self, autonomy):
        configured_steps = (self.cfg.tools or {}).get('max_steps', 1)
        owner = self._activity_owner()
        autonomy_config = owner.autonomy_settings(self.cfg)
        run_cap = getattr(self, 'autonomy_run_budget', None) if (autonomy and not self.glance_mode and self.autonomy_run_id) else None
        if autonomy and not self.glance_mode:
            run_cap = owner.wake_budget(self.cfg, self.budget)['next_run_budget_cny'] if run_cap is None else run_cap
            configured_steps = autonomy_config.get('max_tool_steps', configured_steps)
        self.autonomy_run_budget = run_cap
        configured_steps = configured_steps or float('inf')
        autonomy_tool_limit = min(configured_steps, self.glance_tool_limit) if self.glance_mode else configured_steps
        # Keep one final model turn after the last autonomous tool so Peter can
        # leave the four-line handoff without sacrificing a usable tool step.
        max_steps = configured_steps + 1 if autonomy else configured_steps
        return run_cap, autonomy_tool_limit, max_steps
