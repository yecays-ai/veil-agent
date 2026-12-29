"""Group tool descriptions by visibility. Permissions and spending limits remain independent."""

import json

from veil.integrations.mcp_local import split_tool_name
from veil.tools.recorded_tools import recorded_tool_name


ALWAYS_ON = frozenset({
    # Everyday conversation and tangible gestures: keep these reachable before expanding.
    'bubble_up', 'unsend', 'nudge', 'stay_silent', 'reply_later', 'stickers', 'ambush_screen',
    'mcp__printer__preview_note', 'mcp__printer__preview_image', 'mcp__printer__submit_print',
    'launch_game', 'test_drive', 'file_hash',
    # memory he uses in most conversations
    'hold', 'recall', 'read_memory', 'dig_back', 'thought', 'life_record',
    'profile_sheet', 'jot_about_lan', 'my_log',
    # Keep ongoing work visible before group expansion.
    'ongoing',
    # Host execution, real-path file tools, subagents, and window observation. Web search/fetch follow the role's web setting.
    'shell', 'case_the_lab', 'read_notes', 'scribble',
    'peek_pc_screen', 'snooping_around', 'eye_window', 'check_phone', 'peek_phone_screen',
    'scout_icons', 'tidy_icons', 'restore_icons',
    # wakes and long tasks: a running long task must always be able to report progress
    'set_my_alarm', 'quest_check', 'quest_update', 'beg_lan',
    # plumbing
    'expand_capability', 'mcp_status',
})

GROUP_TOOL_NAMES = {
    'web': frozenset({'rabbit_hole', 'skim_page'}),
    'desktop_control': frozenset({'look_pic', 'open_app', 'herd_window', 'poke_control',
                                  'poke_canvas', 'scout_apps'}),
    'memory_admin': frozenset({'trace_mem', 'memory_history', 'mem_shelf', 'memory_timeline'}),
    'lab': frozenset({'shove_it', 'minime', 'mcp_local'}),
    'self': frozenset({'adjust_my_clock', 'card_action', 'patch_notes', 'swap_brain', 'generate_image', 'pocket', 'ledger', 'decorate_chat'}),
    'garden_forum': frozenset('mcp__galatea_garden__' + name for name in (
        'get_thread', 'list_threads', 'create_thread', 'create_reply', 'delete_reply', 'list_notifications',
        'list_activity', 'get_self', 'get_tool_schema')),
    'garden_games': frozenset('mcp__galatea_garden__' + name for name in (
        'list_games', 'join_game', 'leave_waiting_game', 'start_game', 'get_my_status', 'submit_action',
        'get_game_summary', 'send_game_chat', 'get_chat_messages', 'send_chat_message',
        'withdraw_chat_message')),
}
# Built-in adapters and MCP services reach the model as mcp__<service>__<tool>. The longest prefix wins.
GROUP_TOOL_PREFIXES = {
    'web': ('mcp__chrome_bridge__',),
    'github': ('mcp__github__',),
    'garden_play': ('mcp__galatea_garden__nostos_',),
    'garden_more': ('mcp__galatea_',),
    'nowhere': ('mcp__nowhere__',),
}
GITHUB_GROUPS = frozenset({'github', 'github_write'})
BROWSER_ADVANCED = frozenset(('browser_hover', 'browser_upload', 'browser_evaluate',
                              'browser_console', 'browser_cdp', 'browser_handle_dialog', 'browser_close_tab'))
TOOL_GROUPS = (
    'web', 'web_advanced', 'github', 'github_write', 'desktop_control', 'memory_admin',
    'garden_forum', 'garden_play', 'garden_games', 'garden_more', 'nowhere', 'other', 'lab', 'self', 'social',
)
# A role may still choose the combined social group instead of its parts.
SOCIAL_PARTS = ('garden_forum', 'garden_play', 'garden_games', 'garden_more', 'nowhere')
# A group stays open for the request that opened it and this many later chat requests; an
# autonomous wake keeps it until that wake ends.
CHAT_WARM_REQUESTS = 3
EXPAND_TOOL_NAME = 'expand_capability'
SERVICE_GROUP_PREFIX = 'mcp_'
# Definition bytes as sent: per-tool is advisory; always-on and group budgets retain their existing limits.
BUDGET = {'always_on': 36000, 'tool': 1500, 'group': 12000}


def _service_group(name):
    sid, _ = split_tool_name(name)
    return SERVICE_GROUP_PREFIX + sid if sid is not None else None


def group_of(name):
    """Canonical tool name -> group name, or None when the tool is always offered."""
    if not isinstance(name, str):
        return None
    if name in ALWAYS_ON:
        return None
    for group, names in GROUP_TOOL_NAMES.items():
        if name in names:
            return group
    best = None
    for group, prefixes in GROUP_TOOL_PREFIXES.items():
        for prefix in prefixes:
            if name.startswith(prefix) and (best is None or len(prefix) > len(best[1])):
                best = (group, prefix)
    if best:
        return best[0]
    return _service_group(name) or 'other'


def _configured_group(group, configured):
    return (group in configured or group == 'github_write' and 'github' in configured
            or group == 'web_advanced' and 'web' in configured
            or (group in ('web', 'web_advanced') or group.startswith(SERVICE_GROUP_PREFIX)) and 'other' in configured)


def effective_group(name, configured, *, autonomy=False, services=None):
    """The group that hides a tool for this role and request kind, or None if directly offered."""
    if not configured or autonomy and name in ('rabbit_hole', 'skim_page'):
        return None  # Restore public lookup without making the heavier web tools standing tools.
    group = group_of(name)
    if services is not None and isinstance(name, str) and name.startswith('mcp__'):
        provider = services.managed_provider(name)
        if provider == 'chrome_bridge':
            group = 'web_advanced' if split_tool_name(name)[1] in BROWSER_ADVANCED else 'web'
        elif provider == 'github':
            group = 'github' if services.subagent_readable(name) is True else 'github_write'
        elif group in ('web', 'github'):
            group = _service_group(name)
    if group is None:
        return None
    if _configured_group(group, configured):
        return group
    if group in SOCIAL_PARTS and 'social' in configured:
        return 'social'
    return None


def groups_named(requested, configured):
    """Group names Peter asked to open -> the ones this role has. `social` still opens all of its parts."""
    opened = []
    for item in requested:
        parts = [item]
        if item == 'social' and 'social' not in configured:
            parts = [part for part in SOCIAL_PARTS if part in configured]
        for part in parts:
            if _configured_group(part, configured) and part not in opened:
                opened.append(part)
    return opened


def schema_bytes(schema):
    return len(json.dumps(schema, ensure_ascii=False).encode())


def grouped_schemas(schemas, configured, services, *, autonomy=False):
    """A service directory keeps all native tools discoverable without sending every definition."""
    groups = {}
    for schema in schemas:
        name = schema['function']['name']
        group = effective_group(name, configured, services=services, autonomy=autonomy)
        groups.setdefault(group, {})[name] = schema
    directories = {g for g, entries in groups.items() if g in GITHUB_GROUPS or
                   g and g.startswith(SERVICE_GROUP_PREFIX) and sum(map(schema_bytes, entries.values())) > BUDGET['group']}
    return groups, directories


def expand_schema(hidden, *, directories, can_clear):
    def label(group):
        names = hidden[group]
        description = f'{len(names)} selectable tools' if group in directories else ', '.join(sorted(names))
        return f'{group} ({description})'
    listing = '; '.join(label(group) for group in hidden)
    return {'type': 'function', 'function': {
        'name': EXPAND_TOOL_NAME,
        'description': 'Open tools for the next step: ' + listing + '. Choose a group from the directory.',
        'parameters': {'type': 'object', 'properties': {
            'groups': {'type': 'array', 'items': {'type': 'string', 'enum': list(dict.fromkeys((*hidden, *can_clear)))}, 'minItems': 1},
            **({'tools': {'type': 'array', 'items': {'type': 'string'},
                          'description': 'Directory tools: omit to list, name tools to add, or pass [] to release choices from these directories.'}}
               if directories.intersection(hidden) or can_clear else {}),
            'reason': {'type': 'string'},
        }, 'required': ['groups'], 'additionalProperties': False}}}


def offer_groups(schemas, groups, directories, expanded):
    hidden = {group: names for group, entries in groups.items()
              if group and (group in directories or group not in expanded)
              and (names := entries.keys() - expanded.keys())}
    if not hidden:
        return schemas
    omitted = set().union(*hidden.values())
    can_clear = sorted(g for g in directories if groups[g].keys() & expanded.keys())
    return [s for s in schemas if s['function']['name'] not in omitted] + [
        expand_schema(hidden, directories=directories, can_clear=can_clear)]


def open_groups(args, groups, directories, expanded, *, ttl):
    requested = args.get('groups') if isinstance(args, dict) else None
    if (not isinstance(requested, list) or not requested or set(args) - {'groups', 'reason', 'tools'}
            or any(not isinstance(group, str) for group in requested)):
        return 'expand_capability needs a list of group names.', '被拒绝'

    opened = groups_named(requested, tuple(group for group in groups if group))
    if not (opened := [g for g in opened if g in groups]):
        return 'No tools in those groups are currently available. Choose a group from the offered directory.', '被拒绝'
    catalog_groups = directories.intersection(opened)
    choices = {name: schema for g in opened if g in catalog_groups for name, schema in groups[g].items()}
    catalog = ''
    added, released, already = [], [], []
    if choices:
        tools = args.get('tools')
        lookup = {key: key for key in choices}
        if len(catalog_groups) == 1:
            lookup.update((key.split('__', 2)[-1], key) for key in choices)
        if 'tools' not in args:
            catalog = 'Tool directory (choose exact names with tools): ' + ', '.join(choices)
        elif not isinstance(tools, list) or any(not isinstance(name, str) or name not in lookup for name in tools):
            return 'Choose exact names from this directory: ' + ', '.join(choices), '被拒绝'
        elif tools:
            selected = {lookup[name] for name in tools}
            offered = {name: schema for g in directories for name, schema in groups[g].items() if name in expanded or name in selected}
            if len(offered) > 1 and sum(map(schema_bytes, offered.values())) > BUDGET['group']:
                return ('These definitions exceed the group byte budget. Release choices with tools=[] in a directory to make room. '
                        'Currently selected: ' + ', '.join(name for name in offered if name in expanded), '被拒绝')
            added.extend(name for name in choices if name in selected and name not in expanded)
            already.extend(name for name in choices if name in selected and name in expanded)
            expanded.update(dict.fromkeys(selected, 1))
        else:
            released = [name for name in choices if name in expanded]
            for name in released:
                del expanded[name]
            if not released and all(g in directories for g in opened):
                return 'No selected tools in these directories to release.', '被拒绝'
    elif 'tools' in args and (not isinstance(args['tools'], list) or any(
        not isinstance(name, str) or not any(name in groups[g] for g in opened) for name in args['tools']
    )):
        return 'Tool name does not belong to those groups. Ordinary groups open without tools.', '被拒绝'

    for group in opened:
        if group not in directories:
            (already if group in expanded else added).extend(groups[group])
            expanded[group] = ttl
    return '\n'.join(part for part in (
        'Opened: ' + ', '.join(added) if added else '',
        'Already open: ' + ', '.join(already) if already else '',
        'Released: ' + ', '.join(released) if released else '',
        catalog,
    ) if part), '成功'


def inventory(schemas, configured, *, services=None, selected=()):
    """Every tool definition with its size and where it sits, for the context page and the budget check."""
    rows, always_on, group_bytes = [], 0, {}
    groups, directories = grouped_schemas(schemas, configured, services)
    for group, entries in groups.items():
        for name, schema in entries.items():
            size = schema_bytes(schema)
            rows.append({'name': name, 'tool': name, 'bytes': size, 'group': group})
            if group is None:
                always_on += size
            elif group not in directories or name in selected:
                group_bytes[group] = group_bytes.get(group, 0) + size
    over = []
    if always_on > BUDGET['always_on']:
        over.append({'kind': 'always_on', 'bytes': always_on, 'limit': BUDGET['always_on']})
    over.extend({'kind': 'group', 'group': group, 'bytes': size, 'limit': BUDGET['group']}
                for group, size in sorted(group_bytes.items()) if size > BUDGET['group'])
    rows.sort(key=lambda row: (row['group'] is not None, row['group'] or '', -row['bytes']))
    return {'rows': rows, 'always_on_bytes': always_on, 'group_bytes': group_bytes, 'budget': dict(BUDGET),
            'over': over}


# Expose the source category without copying private activity into chat.
ORIGIN_LABELS = (
    ('garden_forum', 'the garden forum'), ('garden_play', 'the garden island game'),
    ('garden_games', 'garden board games'), ('garden_more', 'the garden'), ('nowhere', 'a Nowhere trip'),
    ('web', 'browsing the web'), ('github', 'reading GitHub'), ('desktop_control', 'using desktop apps'))


def origin_note(tool_summaries):
    """Kinds of places Peter used successfully so far in this wake, as a short phrase ('' when none)."""
    seen = set()
    for item in tool_summaries or ():
        if isinstance(item, dict) and item.get('state') == '成功':
            name = recorded_tool_name(item)
            group = group_of(name) or _service_group(name)
            if group is None and name in ('scribble',):
                seen.add('your lab')
            elif group:
                seen.add(next((label for key, label in ORIGIN_LABELS if key == group), None)
                         or ('another service' if group.startswith('mcp_') else None))
    labels = [label for _, label in ORIGIN_LABELS if label in seen]
    labels += sorted(seen - set(labels) - {None})
    return ', '.join(labels[:3])
