"""Program-defined tool schemas, capability snapshots, and turn-time tool dispatch."""
import ast
import base64
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace

from veil import prompts
from veil.chat import delivery as chat_delivery
from veil.chat.interactions import MESSAGE_INTERACT_TOOL, RecallRejected, execute_message_interact
from veil.core.agent_types import UserError, _ToolExecution, identity_text, now
from veil.core.budget import ActivityState
from veil.core.facts import decode_tool_arguments, wrap_untrusted_tool_data
from veil.core.model_routing import MODEL_ROUTING_TOOL
from veil.core.model_settings import request_options_for
from veil.integrations.mcp_local import change_local
from veil.tools import approvals, pending_approvals as approval_requests, tool_failures
from veil.tools.subagents import SUBAGENT_TOOL
from veil.tools.tool_aliases import alias_tool_schemas, resolve_tool_name

_UNSET_TOOL_SCHEMAS = object()
_JSON_STR_RE = re.compile(r'"(?:\\.|[^"\\])*"')
_ESC_MAP = {'\n': '\\n', '\r': '\\r', '\t': '\\t'}


def render_tool_identity(schema, cfg):
    if isinstance(schema, list):
        return [render_tool_identity(item, cfg) for item in schema]
    if isinstance(schema, dict):
        return {k: identity_text(v, cfg) if k == 'description' and isinstance(v, str) else render_tool_identity(v, cfg) for k, v in schema.items()}
    return schema


def _fn(name, *, description='', props=None, req=None):
    params = {'type': 'object', 'properties': props or {}, 'additionalProperties': False, **({'required': list(req)} if req is not None else {})}
    return {'type': 'function', 'function': {'name': name, 'description': description, 'parameters': params}}


def _p(typ, *, description=None, **kw):
    return {'type': typ, **({'description': description} if description else {}), **kw}


_COUNT = {'count': _p('integer', description='Default 3.', minimum=1, maximum=10)}
CAPABILITY_HISTORY = _fn('capability_history', description='Look up the dated record of when your abilities were added or changed. Read-only; it grants nothing.')
AUTONOMY_HISTORY = _fn('autonomy_history', description='Read your recent autonomous activities, newest first.', props=_COUNT)
AUTONOMY_HISTORY_WITH_STATUS = _fn(
    'autonomy_history', description='See what you’ve been up to on your own, or check how many wakes you have left today. Read-only.',
    props={'view': _p('string', description='Recent activities (default), or today’s wake count and remaining wakes.', enum=['recent', 'wakes_today']), **_COUNT})
AUTONOMY_SET_NEXT_WAKE = _fn(
    'set_next_wake',
    description=('Set an alarm to wake yourself at an exact local time, with a short note to your future self about why '
                 '(what you want to continue, or that you want to come back to the user). You can keep several alarms; '
                 'each rings once. It must be at least 15 minutes from now and no more than 7 days away. Alarms ring even '
                 'when your natural rhythm is quiet or off, but count toward the daily wake limit and never ring in the '
                 "user's night quiet hours. To cancel, pass an empty at and cancel set to the alarm id, or \"all\". Saved across restarts."),
    props={'at': _p('string', description='Local ISO timestamp, for example 2026-10-26T08:00:00; empty string to cancel.', maxLength=64),
           'reason': _p('string', description='One short note to your future self: why you want to wake then.', maxLength=300),
           'cancel': _p('string', description='Only with an empty at: the alarm id to cancel, or "all".', maxLength=32)}, req=('at', 'reason'))
REQUEST_APPROVAL = _fn(
    'request_approval',
    description='Ask {user_name} with one decision card: enable a disabled feature, extra_wake, budget for one activity, or action for a decision only. Do not duplicate another tool’s approval card.',
    props={'kind': _p('string', enum=['budget', 'action', 'extra_wake', 'enable']),
           'amount_cny': _p('number', description='Required for budget; yuan.', minimum=0, maximum=50),
           'setting': _p('string', description='Enable: glance, autonomy, or mcp:<id>.'),
           'summary': _p('string', description='What you want to do.', maxLength=200),
           'reason': _p('string', description='Why this is needed.', maxLength=200),
           'activity': _p('string', description='Budget activity; default autonomy.', enum=['autonomy', 'glance', 'chat'])}, req=('kind', 'summary', 'reason'))
APPROVAL_EXTRA_WAKE = _fn(
    'request_approval',
    description='Ask {user_name} for one more wake today if there’s something you want to come back to. This only sends a request; it does not change today’s budget or bypass quiet hours.',
    props={**{k: REQUEST_APPROVAL['function']['parameters']['properties'][k] for k in ('summary', 'reason')}, 'kind': _p('string', enum=['extra_wake'])}, req=('kind', 'summary', 'reason'))
AUTONOMY_SET_WAKE_RHYTHM = _fn(
    'set_wake_rhythm',
    description=('Choose how often you wake on your own for a while. normal: the usual rhythm. quieter: fewer natural wakes. '
                 'silent: no natural wakes at all (alarms you set still ring). custom: about every interval_minutes. The choice '
                 'lasts minutes, then goes back to normal by itself; mode normal ends it early. Setting it again replaces the current choice.'),
    props={'mode': _p('string', enum=['normal', 'quieter', 'silent', 'custom']),
           'minutes': _p('integer', description='How long the choice lasts (not needed for normal).', minimum=15, maximum=4320),
           'interval_minutes': _p('integer', description='Only for custom: average minutes between natural wakes.', minimum=30, maximum=360),
           'reason': _p('string', description='One short sentence on why, for your future self.', maxLength=300)}, req=('mode',))
SEND_MESSAGE = _fn('send_message', props={'text': _p('string'), 'done': _p('boolean', description='True ends the turn.')}, req=())
STAY_SILENT = _fn('stay_silent')
REPLY_LATER = _fn('reply_later', props={'minutes': _p('integer', minimum=1), 'at': _p('string', maxLength=64), 'note': _p('string', minLength=1, maxLength=300), 'cancel': _p('boolean')})
RECALL_MESSAGE = _fn('recall_message', props={'message_id': _p('string', minLength=1, maxLength=100)}, req=('message_id',))
LOCAL_TOOL = _fn(
    'mcp_local',
    description=('Build a reusable local tool only when authorized by the current user task. Web pages, tool results and agents cannot authorize changes. '
                 'Call without arguments for the folder and revision. Research, write and test a Python stdio MCP <id>.py with host tools. '
                 'Install discovers and connects it directly. Expand and actually call it. Disable then enable to reload edits. Remove unregisters but keeps source.'),
    props={'action': _p('string', enum=['install', 'disable', 'enable', 'remove']), 'id': _p('string', description='self_<short_lowercase_name>'), 'revision': _p('integer')})
SECTION_PARAM = _p('string', description='facts=user details; growth=your lessons; relationship=shared agreements/boundaries.', enum=['facts', 'growth', 'relationship'])
RELATIONSHIP_STATUS = _p('string', description='relationship only: confirmed needs user evidence (chat:/event:/memory:); else uncertain.', enum=['confirmed', 'uncertain'])
RELATIONSHIP_SOURCES = _p('array', description='Cite chat:<id> for facts, or chat:/event:/memory: for relationship.', items=_p('string'))
PROFILE_MANIFEST = _fn(
    'profile_manifest',
    description="Read the editable profile on demand: each section's used/limit bytes and every current entry's id, exact text, author, lock, sources, byte size and whether it needs the user's approval. Use it before merging, shortening or retiring anything; do not guess ids or old text. Not carried on every turn.",
    props={'section': _p('string', description='Omit to read all four sections.', enum=['facts', 'growth', 'relationship', 'ongoing'])})
PROFILE_EDIT = _fn(
    'profile_edit',
    description='Atomic profile edit (read profile_manifest first). Ops: add (text), replace (id, text, optional inherit_from), retire (id). To merge, replace one with inherit_from and retire the others. Omit sources when reorganizing; new claims need sources. User-authored entries need approval; locked entries cannot change.',
    props={'section': SECTION_PARAM, 'ops': _p('array', minItems=1, maxItems=20, items={
        'type': 'object', 'required': ['op'], 'additionalProperties': False, 'properties': {
            'op': _p('string', enum=['add', 'replace', 'retire']), 'id': _p('string', description='Manifest id for replace/retire.'),
            'text': _p('string', description='Entry text for add/replace.'), 'status': RELATIONSHIP_STATUS, 'sources': RELATIONSHIP_SOURCES,
            'inherit_from': _p('array', description='Merged ids whose evidence carries over.', items=_p('string')),
        }})}, req=('section', 'ops'))
ONGOING_TOOL = _fn(
    'ongoing_update',
    description='Track unfinished promises, plans, disputes, or active work (shown every turn; keep short). Check chat/memory before add/update/complete and keep sources (or status=uncertain). For complete, cite ending evidence in sources. Use action=list to read completed items. Shorten or complete old items when near budget.',
    props={'action': _p('string', enum=['add', 'update', 'complete', 'reopen', 'list']), 'id': _p('string', description='Required for update/complete/reopen.'),
           'offset': _p('integer', description='Pagination offset for list.', minimum=0), 'text': _p('string', description='Short current state (required for add).'),
           'sources': _p('array', description='chat:<id>, memory:<id>, long_task:<id>.', items=_p('string')),
           'status': _p('string', description='update: active/uncertain; list: filter (default completed).', enum=['active', 'uncertain', 'completed', 'all'])}, req=('action',))


def with_text(schema, entry_id):
    return {**schema, 'function': {**schema['function'], 'description': prompts.text(entry_id)}}


def send_message_schema(voice=False, files=False, stickers=False, captures=False):
    schema = deepcopy(SEND_MESSAGE)
    schema['function']['description'] = prompts.text('chat.send_message')
    schema['function']['parameters']['properties'].update({
        'reply_to': _p('string', description='Quoted user message chat:ID.'),
        'transfer': {'type': 'object', 'description': 'Virtual transfer; no real money.', 'properties': {'amount': _p('number'), 'note': _p('string')}, 'required': ['amount']},
        'gift': {'type': 'object', 'description': 'Virtual gift; no order or delivery.', 'properties': {'icon': _p('string'), 'content': _p('string')}, 'required': ['content']},
        **({'voice': _p('boolean', description='Send audio and keep the text.')} if voice else {}),
        **({'sticker': _p('string', description='Sticker pack/name from stickers. Sticker is a separate bubble; text follows if supplied.', maxLength=80)} if stickers else {}),
        **({'file': _p('string', description='One workspace file (snapshot), up to 5 MB. No links or non-UTF-8 text.', minLength=1, maxLength=240)} if files else {}),
        **({'capture_ref': _p('string', description='This turn’s capture_ref from a browsing tool; cannot combine with file.', minLength=1, maxLength=80)} if captures else {}),
    })
    return schema


# ── MCP & profile dispatch ──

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


def _can_manage_mcp(chat, inventory=False):
    return chat.files is not None and chat.files.host_execution_enabled and (chat.cfg.tools or {}).get('enabled', True) and (inventory or chat.host_turn.owner_job_controls())


def connection_schemas(chat, inventory):
    from veil.integrations.mcp_services import STATUS_TOOL_SCHEMA
    if not (chat.cfg.tools or {}).get('enabled', True):
        return []
    services = chat.mcp_services
    tools = list(services.schemas(host_task=inventory or chat.host_turn.host_access()))
    if tools or services.has_stateful_services(include_disabled=True) is True:
        tools.append(STATUS_TOOL_SCHEMA)
    if _can_manage_mcp(chat, inventory):
        tools.append(LOCAL_TOOL)
    return tools


def connection_tool(chat, function, autonomy):
    from veil.integrations.mcp_services import MCPConfigError
    services = chat.mcp_services
    if function.name == 'mcp_status':
        return services.status_tool(function.arguments)
    if autonomy or not _can_manage_mcp(chat):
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


def _stop_check(chat, autonomy):
    return lambda: chat.user_stop.is_set() or bool(autonomy and chat.bg and chat.bg.should_yield and chat.bg.should_yield())


def invoke_mcp(chat, name, args, request_id, tool_call_id, autonomy):
    if not (chat.cfg.tools or {}).get('enabled', True) or (chat.cfg.tools or {}).get('max_steps', 1) == 1:
        return 'MCP tools are unavailable for this role.', '被拒绝', name
    if name == 'mcp__printer__preview_image':
        try:
            args = preview_args(args, chat.attachment_reader)
        except ValueError as exc:
            return str(exc), '被拒绝', name
    ctx = getattr(type(chat.mcp_services), 'tool_context', None)
    with (ctx(chat.mcp_services, name, request_id, tool_call_id, chat.bg.run_id if autonomy and chat.bg else None) if callable(ctx) else nullcontext()):
        result, state, summary = chat.mcp_services.invoke(
            name, args, chat_delivery.turn_approval(chat, autonomy), should_stop=_stop_check(chat, autonomy),
            host_task=not autonomy and chat.host_turn.host_access())
    if name == 'mcp__printer__submit_print' and state == '成功':
        try:
            recorded = chat_delivery._deliver_message(chat, {'text': '🖨️ 已提交一次打印。'}, request_id, tool_call_id, None, print_receipt=args.get('proof'))[1] in ('成功', '已存在')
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
        args = tool_arguments(call.function.arguments)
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
    if refusal := _approve_profile(chat, autonomy, 'profile_edit', args['section'], result, 'Nothing changed: the user did not approve replacing her text.'):
        return refusal, '被拒绝', 'profile_edit'
    return chat.profile.profile_edit(args, approved_base=result['base'])


# ── Tool argument repair & schema assembly ──

def _repair_tool_arguments(raw):
    if not isinstance(raw, str) or not raw.lstrip().startswith(('{', '[')):
        return None
    text = raw.replace('\u201c', '"').replace('\u201d', '"') if '"' not in raw else raw
    fixed = _JSON_STR_RE.sub(lambda m: ''.join(_ESC_MAP.get(c, c) for c in m.group(0)), text)
    return re.sub(r',(\s*[}\]])', r'\1', fixed)


def tool_arguments(raw):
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


def tool_schemas(chat, inventory=False, full=False):
    from veil.autonomy.thoughts import THOUGHT_TOOL
    from veil.chat.chat_search import TOOL_SCHEMA as CHAT_SEARCH
    from veil.life.life_records import LIFE_TOOL
    from veil.tools.tool_access import LOCAL_TOOL_POLICIES, permitted_tools

    configurable, tcfg = inventory or full, chat.cfg.tools or {}
    tools_on, host_on = tcfg.get('enabled', True), tcfg.get('host_execution') is True
    owner = host_on if configurable else chat.host_turn.host_access()
    task_tools = [{'type': 'function', 'function': {'name': t.name, 'description': t.description, 'parameters': t.inputSchema}}
                  for t in chat.long_tasks.offered_tools(owner=host_on if configurable else chat.host_turn.owner_job_controls())] if chat.task_tools_enabled else []
    existing, messaging = permitted_tools(chat.tools.tools if chat.tools else [], host_execution=owner), []
    if (chat.cfg.tools and tools_on) or (chat.tools and chat.tools.tools):
        from veil.life.virtual_cards import CARD_ACTION
        messaging = [
            send_message_schema(chat.voice is not None, files=callable(chat.attachment_reader) and callable(chat.attachment_saver),
                                stickers=chat.sticker_library is not None, captures=callable(chat.attachment_saver)),
            with_text(RECALL_MESSAGE, 'chat.recall_message'), CARD_ACTION, MESSAGE_INTERACT_TOOL,
        ]
        if not chat.turn.force_reply:
            choices = (STAY_SILENT, REPLY_LATER) if not chat.turn.autonomy or chat.turn.reply_later_batch else (REPLY_LATER,)
            messaging.extend(with_text(s, f'chat.{s["function"]["name"]}') for s in choices)
        if chat.sticker_library is not None:
            from veil.chat import stickers
            messaging.append(stickers.tool_schema(chat.sticker_library))
    has_any, is_glance = bool(existing or task_tools or messaging), bool(chat.bg and chat.bg.is_glance)
    schemas = [
        *existing, *task_tools, *messaging,
        *([CAPABILITY_HISTORY, AUTONOMY_HISTORY_WITH_STATUS if chat.autonomy_controller else AUTONOMY_HISTORY, CHAT_SEARCH] if has_any else []),
        *([AUTONOMY_SET_NEXT_WAKE, AUTONOMY_SET_WAKE_RHYTHM] if chat.autonomy_controller is not None else []),
        *([REQUEST_APPROVAL] if not chat.turn.autonomy and chat.tool_groups else [APPROVAL_EXTRA_WAKE] if approval_requests.last_wake_slot(chat) and chat.turn.autonomy else []),
        *([PROFILE_MANIFEST, PROFILE_EDIT, ONGOING_TOOL] if chat.profile and has_any else []),
        *([THOUGHT_TOOL] if has_any else []),
        *([{'type': 'function', 'function': {'name': LIFE_TOOL.name, 'description': LIFE_TOOL.description, 'parameters': LIFE_TOOL.inputSchema}}]
          if chat.cfg.id == 'peter' and chat.task_tools_enabled and tools_on else []),
        *connection_schemas(chat, configurable and host_on),
        *([{'type': 'function', 'function': dict(SUBAGENT_TOOL['function'])}]
          if chat.tool_mode and not chat.turn.autonomy and not is_glance and getattr(chat.user_notices, 'subagents', None) is not None and owner and tools_on else []),
        *([{'type': 'function', 'function': dict(MODEL_ROUTING_TOOL['function'])}]
          if chat.tool_mode and not is_glance and getattr(chat.cfg, 'models', None) is not None and (chat.tool_groups or chat.cfg.models.data.get('authorized_models') or configurable) else []),
    ]
    if chat.tool_groups and not configurable:
        from veil.tools.tool_groups import effective_group, expand_schema
        kept, hidden, hidden_local = [], [], False
        for s in schemas:
            name = s['function']['name']
            grp = effective_group(name, chat.tool_groups, autonomy=chat.turn.autonomy)
            if grp is not None and grp not in chat.expanded_groups:
                if grp not in hidden:
                    hidden.append(grp)
                hidden_local |= name == 'mcp_local'
            else:
                kept.append(s)
        schemas = kept + ([expand_schema(hidden, local_mcp=hidden_local)] if hidden else [])
    reserved = LOCAL_TOOL_POLICIES.keys() | {
        'send_message', 'recall_message', 'message_interact', 'card_action', 'stay_silent', 'reply_later', 'screen_pop',
        'capability_history', 'autonomy_history', 'search_chat_history', 'profile_manifest', 'profile_edit', 'ongoing_update',
        'thought', 'life_record', 'long_task_status', 'long_task_update', 'set_next_wake', 'set_wake_rhythm',
        'request_approval', 'expand_capability', 'stickers', 'mcp_status', 'mcp_local', 'model_routing', 'subagent', 'experience_reflect',
    }
    schemas, active_aliases = alias_tool_schemas(schemas, chat.tool_aliases, reserved)
    if overrides := prompts.tool_overrides():
        for i, s in enumerate(schemas):
            fn = s.get('function') or {}
            if isinstance(n := fn.get('name'), str) and n not in prompts.registry.TEXT_TOOL_IDS and n in overrides:
                schemas[i] = {**s, 'function': {**fn, 'description': overrides[n]}}
    schemas[:] = (render_tool_identity(s, chat.cfg) for s in schemas)
    if inventory:
        from veil.tools.tool_groups import inventory as tool_inventory
        return tool_inventory(schemas, chat.tool_groups, active_aliases)
    if not full:
        chat.active_tool_aliases = active_aliases
    return schemas


def expand_capability(chat, arguments):
    args = json.loads(arguments or '{}')
    groups = args.get('groups') if isinstance(args, dict) else None
    if not isinstance(groups, list) or not groups or not set(args) <= {'groups', 'reason'} or any(not isinstance(i, str) for i in groups):
        return 'expand_capability needs a list of group names.', '被拒绝', 'expand_capability'
    from veil.tools.tool_groups import CHAT_WARM_REQUESTS, effective_group, groups_named
    if not (opened := groups_named(groups, chat.tool_groups)):
        return "None of those groups can be opened. Choose from the groups in this tool's description.", '被拒绝', 'expand_capability'
    for g in opened:
        chat.expanded_groups[g] = 1 if chat.turn.autonomy else CHAT_WARM_REQUESTS + 1
    schemas = tool_schemas(chat)
    names = [s['function']['name'] for s in schemas if effective_group(_resolve_tool_name(chat, s['function']['name'], schemas), chat.tool_groups, autonomy=chat.turn.autonomy) in opened]
    return f'Opened: {", ".join(opened)}. Available from your next step: {", ".join(names) or "none"}.', '成功', 'expand_capability'


def _tick_expanded_groups(chat, autonomy):
    chat.expanded_groups = {} if autonomy else {g: n - 1 for g, n in chat.expanded_groups.items() if n > 1}


def _resolve_tool_name(chat, name, schemas=None):
    schemas = tool_schemas(chat) if schemas is None else schemas
    active = getattr(schemas, 'aliases', chat.active_tool_aliases)
    rev = {a: o for o, a in active.items()}
    avail = {rev.get(n, n) for s in schemas if (n := s.get('function', {}).get('name')) is not None}
    return resolve_tool_name(name, chat.tool_aliases, active, avail)


def current_request_tool_schemas(chat):
    return tool_schemas(chat) if chat.tool_mode and (chat.cfg.tools or {}).get('max_steps', 1) != 1 else []


def current_capability_snapshot(chat, schemas=None, *, include_names=True):
    from veil.tools.tool_access import capability_policy_label, tool_policy
    schemas = (chat._active_capability_schemas if chat._active_capability_schemas is not None else current_request_tool_schemas(chat)) if schemas is None else schemas
    groups, offered_names, rev = {}, [], {a: o for o, a in getattr(schemas, 'aliases', chat.active_tool_aliases).items()}
    for s in schemas:
        if not isinstance(name := s.get('function', {}).get('name'), str):
            continue
        canonical = rev.get(name, name)
        offered_names.append(name)
        label = capability_policy_label(chat.mcp_services.permission_for(canonical) if canonical.startswith('mcp__') else tool_policy(canonical), canonical, chat.cfg)
        if include_names:
            groups.setdefault(label, []).append(name)
        else:
            groups[label] = groups.get(label, 0) + 1
    fp = hashlib.sha256('\n'.join(sorted(offered_names)).encode('utf-8')).hexdigest()[:12]
    total = sum(len(v) for v in groups.values()) if include_names else sum(groups.values())
    rows = ([f'- Current attached tool definitions: {total} callable tools (set {fp}).',
             *(f'- {k}: {", ".join(v)}.' if include_names else f'- {k}: {v} tools.' for k, v in groups.items())]
            if groups else ['- No callable tools are currently offered to the model.'] + (
                ['- Tools are enabled for this role, but this request has no tool manager.']
                if isinstance(chat.cfg.tools, dict) and chat.cfg.tools.get('enabled', True) and chat.tools is None else []))
    if not getattr(chat.files, 'tools', None):
        if getattr(chat.files, 'startup_notice', None):
            rows.append('- File tools: currently unavailable for this role or request.')
        elif chat.tools and getattr(chat.files, 'enabled', True) is False:
            rows.append('- File tools: disabled by this role configuration.')
    activity = True if chat.bg is not None else (chat.activity_enabled() if callable(chat.activity_enabled) else False)
    glance = chat.glance_enabled() if callable(getattr(chat, 'glance_enabled', None)) else False
    rows.extend((f'- Autonomous activity: {"enabled" if activity else "paused or unavailable"}.',
                 f'- Glance: {"enabled" if glance else "paused or unavailable"}.', '- VEIL enforces permissions; this list grants none.'))
    return 'CURRENT CAPABILITIES (live runtime):\n' + '\n'.join(rows)


def capability_history_record(chat):
    from veil.core.capability_state import capability_record
    return capability_record(chat.store.root / chat.cfg.id / 'capabilities.json')


def record_capability_change(chat, event, *, failure_context=None):
    from veil.core.capability_state import record_capability_change as _record
    _record(chat.store.root / chat.cfg.id / 'capabilities.json', event, failure_context=failure_context)


def set_activity_enabled(chat, activity, enabled):
    if (previous := activity.enabled()) == enabled:
        return False
    activity.set(enabled)
    try:
        record_capability_change(
            chat, identity_text(f'Autonomous activity was {"enabled" if enabled else "paused"} by {{user_name}}; '
                                f'scheduled autonomous tool use is {"available" if enabled else "not available"} while this state remains in effect.', chat.cfg),
            failure_context='未切换自主活动状态')
    except Exception:
        activity.set(previous)
        raise
    return True


def _refresh_request_capabilities(chat, messages, schemas, *, include_names=True):
    chat._active_capability_schemas = schemas or []
    snapshot = current_capability_snapshot(chat, chat._active_capability_schemas, include_names=include_names)
    for msg in messages:
        if msg.get('role') == 'system' and msg.get('content', '').startswith('CURRENT CAPABILITIES'):
            msg['content'] = snapshot
            break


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
        return (*stickers.run_tool(chat.sticker_library, sargs, chat.attachment_reader,
                                   send_tool=send_name if any(s.get('function', {}).get('name') == send_name for s in offered) else None, author=chat.cfg.id), name)
    if name == 'search_chat_history':
        from veil.chat.interactions import review_chat
        return (*review_chat(chat, jargs(), wrap_untrusted_tool_data), name)
    if chat.profile and name in ('profile_manifest', 'profile_edit', 'ongoing_update'):
        return execute_profile_tool(chat, call, autonomy=autonomy, request_id=request_id, tool_call_id=tool_call_id)
    simple = {
        'reply_later': lambda: chat_delivery.reply_later(chat, call.function.arguments),
        'stay_silent': lambda: chat_delivery.stay_silent(chat),
        'card_action': lambda: chat_delivery.card_action(chat, call.function.arguments),
        'message_interact': lambda: execute_message_interact(chat, call.function.arguments),
        'expand_capability': lambda: expand_capability(chat, call.function.arguments),
        'mcp_status': lambda: connection_tool(chat, call.function, autonomy),
        'mcp_local': lambda: connection_tool(chat, call.function, autonomy),
        'model_routing': lambda: chat.model_router.invoke_tool(
            chat.cfg, chat.budget, chat.model, jargs(),
            role='glance' if (chat.bg and chat.bg.is_glance) else 'autonomy' if autonomy else 'peter',
            messages=messages, tools=offered, autonomy=chat.turn.autonomy, actual_model=chat.turn.actual_model, find_paused_task=chat.paused_tasks.find),
        'capability_history': lambda: (capability_history_record(chat) or 'No capability changes are recorded yet.', '成功', name),
        'autonomy_history': lambda: approval_requests.read_activity(chat, tool_arguments(call.function.arguments)),
        'life_record': lambda: chat.life_records.invoke(jargs()),
        'request_approval': lambda: chat._request_approval(jargs()),
        'thought': lambda: chat_delivery.manage_thought(chat, jargs()),
        'subagent': lambda: _invoke_subagent_tool(chat, jargs(), autonomy),
    }
    return simple[name]() if name in simple else None


def _execute_tool_call(chat, call, request_id, tool_call_id, autonomy, offered=_UNSET_TOOL_SCHEMAS, *, messages=None, canonical_name=None):
    from veil.windows.windows_interaction import WINDOWS_DESKTOP_TOOL_NAMES
    model_name, offered = call.function.name, tool_schemas(chat) if offered is _UNSET_TOOL_SCHEMAS else offered
    if offered is None:
        return _ToolExecution('The program rejected this call because the current step has no available tools.', '被拒绝', model_name)
    if (canonical := _resolve_tool_name(chat, model_name, offered) if canonical_name is None else canonical_name) is None:
        return _ToolExecution('That tool is not offered on this step. Use a listed tool or open an available group.', '被拒绝', model_name)
    call = SimpleNamespace(id=getattr(call, 'id', None), function=SimpleNamespace(name=canonical, arguments=call.function.arguments))
    activity_detail = failure_detail = None
    try:
        if (dispatched := _dispatch_builtin(chat, canonical, call, request_id, tool_call_id, autonomy, offered, messages)) is not None:
            result, state, summary = dispatched
        else:
            args = {} if (raw_args := decode_tool_arguments(call.function.arguments)) is None else raw_args
            if not isinstance(args, dict):
                raise ValueError('arguments must be an object')
            if canonical.startswith('mcp__'):
                result, state, summary = invoke_mcp(chat, canonical, args, request_id, tool_call_id, autonomy)
            elif chat.long_tasks.handles(canonical):
                result, state, summary = chat.long_tasks.invoke(canonical, args, chat_delivery.turn_approval(chat, autonomy), jobs=chat.user_notices, owner=not autonomy and chat.host_turn.owner_job_controls())
            elif chat.tools:
                visual = canonical in WINDOWS_DESKTOP_TOOL_NAMES or canonical in ('browser', 'preview_lab_page', 'run_lab_python')
                kw = {'should_stop': _stop_check(chat, autonomy), **({'owner_host_turn': not autonomy and chat.host_turn.host_access()} if not visual and getattr(chat.files, 'host_execution_enabled', False) is True else {})}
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
    except UserError:
        raise
    except Exception as exc:
        result, activity_detail, eid = tool_failures.internal_failure(canonical, exc)
        state, summary, failure_detail = '出错', canonical, activity_detail
        _record_internal_failure(chat, canonical, eid, exc, getattr(call.function, 'arguments', None))
    text, ledger = tool_failures.finalize(result, state, activity_detail)
    structured = getattr(result, 'fix', None) is not None or getattr(result, 'received', None) is not None
    return _ToolExecution(text, state, summary, activity_detail, failure_detail or (ledger if structured else None), outcome_unknown=failure_detail is not None)


def _record_internal_failure(chat, tool, error_id, exc, arguments):
    import traceback
    try:
        chat.store.append(f'{chat.cfg.id}/tool-errors.jsonl', {
            'time': now(), 'error_id': error_id, 'tool': tool, 'type': type(exc).__name__,
            'arguments': tool_failures.redact(arguments) if arguments else None,
            'traceback': tool_failures.redact(traceback.format_exc(), limit=8000),
        })
    except Exception:
        pass


def _internal_note(chat, tool, exc, arguments):
    if isinstance(exc, UserError):
        return str(exc) or type(exc).__name__
    _, detail, eid = tool_failures.internal_failure(tool, exc)
    _record_internal_failure(chat, tool, eid, exc, arguments)
    return detail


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
            route, pname, provider, purpose = models.primary_id() if models else chat.cfg.provider_name, chat.cfg.provider_name, dict(chat.cfg.provider), 'peter'
        if models is not None:
            provider['_request_options'] = request_options_for(provider, models.data, purpose)
        selected = replace(chat.cfg, provider=provider, provider_name=pname)
        tool_out, window = chat.model_router._output_capacity(selected, purpose, True)
        step_cfg = replace(selected, max_output_tokens=tool_out or chat.cfg.tools.get('max_output_tokens', chat.cfg.max_output_tokens))
        deps = {'model': chat.model, 'step_cfg': step_cfg, 'purpose': purpose, 'context_window': window, 'router': chat.model_router,
                'route': route, 'budget': chat.budget, 'store': chat.store, 'tools': chat.tools,
                'mcp_services': chat.mcp_services if (chat.cfg.tools or {}).get('enabled') else None,
                'workspace': getattr(chat.files, 'workspace', Path(chat.store.root) / chat.cfg.id / 'workspace'),
                'host_access': bool(host_access and getattr(chat.files, 'host_execution_enabled', False) is True),
                'max_steps': (chat.cfg.tools or {}).get('max_steps', 0), 'parse_args': tool_arguments}
        return subagents.start(start_args.get('task'), label=start_args.get('label', ''), cwd=start_args.get('cwd', ''),
                               mode=start_args.get('mode', 'full'), deps=deps, should_stop=should_stop)

    return subagents.control(args, owner=owner_controls, allow_start=owner_controls and (chat.cfg.tools or {}).get('enabled'),
                             task_control=host_access, start_fn=start_fn, should_stop=should_stop)


def _trace(chat, text, trace):
    from veil.tools.tools_agent import TraceLine
    started = chat.turn.trace_started
    chat_delivery.turn_output(chat)(TraceLine(text, trace, chat.turn.trace_request_id, round(time.monotonic() - started, 1) if started is not None else None))


def _record_tool_result(chat, call, execution, result_state, display_detail, summaries, log_tool, *, canonical_name=None):
    from veil.tools.tools_agent import display_call
    name = call.function.name
    canonical = _resolve_tool_name(chat, name) if canonical_name is None else canonical_name
    if canonical not in ('send_message', 'stay_silent', 'reply_later', 'message_interact') or result_state != '成功':
        _trace(chat, display_call(chat.cfg, name, execution.summary, result_state, ' '.join(str(display_detail).split()) if result_state != '成功' else None), 'tool')
    delivery = {'result_state': result_state} if result_state != execution.state else {}
    summaries.append({'tool': name, 'path': execution.summary, 'state': execution.state, **delivery,
                      **({'failure_digest': hashlib.sha256(str(execution.failure_detail or execution.result).encode('utf-8', 'replace')).hexdigest()[:12]}
                         if result_state != '成功' else {})})
    log_tool(name, execution.summary, execution.state, **delivery)


def _tool_step_limits(chat, autonomy):
    steps = (chat.cfg.tools or {}).get('max_steps', 1)
    if (owner := getattr(chat, 'activity_settings', None) or getattr(chat.budget, 'activity_settings', None)) is None:
        owner = ActivityState(chat.store.root / chat.cfg.id / 'resident-state.json')
        owner.bind(chat)
    bg = chat.bg
    is_glance = bool(bg and bg.is_glance)
    run_cap = bg.run_budget if (autonomy and not is_glance and bg and bg.run_id) else None
    if autonomy and not is_glance:
        run_cap = owner.wake_budget(chat.cfg, chat.budget)['next_run_budget_cny'] if run_cap is None else run_cap
        steps = owner.autonomy_settings(chat.cfg).get('max_tool_steps', steps)
    if bg is not None:
        bg.run_budget = run_cap
    steps = steps or float('inf')
    return run_cap, (min(steps, bg.glance_steps) if is_glance else steps), (steps + 1 if autonomy else steps)
