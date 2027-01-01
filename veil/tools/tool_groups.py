"""Group tool descriptions by visibility. Permissions and spending limits remain independent."""

import json

from veil.integrations.mcp_local import split_tool_name

ALWAYS_ON = frozenset({
    # Everyday conversation and tangible gestures: keep these reachable before expanding.
    'bubble_up', 'unsend', 'nudge', 'stay_silent', 'reply_later', 'stickers', 'ambush_screen',
    'mcp__printer__preview_note', 'mcp__printer__preview_image', 'mcp__printer__submit_print',
    'launch_game', 'test_drive',
    # memory he uses in most conversations
    'hold', 'recall', 'read_memory', 'dig_back', 'thought', 'life_record',
    'profile_sheet', 'profile_edit', 'my_log',
    # Keep ongoing work visible before group expansion.
    'ongoing',
    # Host execution, real-path file tools, subagents, and window observation. Web search/fetch follow the role's web setting.
    'shell', 'case_the_lab', 'read_notes', 'scribble',
    'eye_window', 'check_phone',
    'scout_desktop', 'tidy_icons',
    # wakes and long tasks: a running long task must always be able to report progress
    'set_my_alarm', 'quest_check', 'quest_update', 'request_approval',
    # plumbing
    'expand_capability', 'mcp_status',
})

GROUP_TOOL_NAMES = {
    'web': frozenset({'rabbit_hole', 'skim_page'}),
    'desktop_control': frozenset({'open_app', 'herd_window', 'poke_control'}),
    'memory_admin': frozenset({'memory_checkup', 'trace_mem', 'memory_history', 'mem_shelf', 'memory_timeline'}),
    'lab': frozenset({'minime', 'mcp_local'}),
    'self': frozenset({'adjust_my_clock', 'card_action', 'swap_brain', 'generate_image', 'pocket', 'ledger', 'decorate_chat'}),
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
    'garden_forum', 'garden_play', 'garden_games', 'garden_more', 'nowhere', 'other', 'lab', 'self',
)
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
    return None


def schema_bytes(schema):
    return len(json.dumps(schema, ensure_ascii=False).encode())


def _exceeds(sizes, limit):
    for size in sizes:
        limit -= size
        if limit < 0:
            return True
    return False


def grouped_schemas(schemas, configured, services, *, autonomy=False):
    """A service directory keeps all native tools discoverable without sending every definition."""
    groups = {}
    for schema in schemas:
        name = schema['function']['name']
        group = effective_group(name, configured, services=services, autonomy=autonomy)
        groups.setdefault(group, {})[name] = schema
    directories = {g for g, entries in groups.items() if g in GITHUB_GROUPS or
                   g and any(n.startswith('mcp__') for n in entries)
                   and _exceeds(map(schema_bytes, entries.values()), BUDGET['group'])}
    return groups, directories


_LABELS = {
    'minime': ': delegate to a subagent',
    'pocket': ': virtual allowance', 'ledger': ': shared accounts',
    'rabbit_hole': ': web search', 'skim_page': ': read URL',
}


def expand_schema(hidden, *, directories, can_clear, remaining):
    catalog = directories.intersection(hidden)
    compact = _exceeds((len(n.encode()) + 2 for g in catalog for n in hidden[g]), BUDGET['tool'])

    def label(group):
        names = hidden[group]
        if group not in catalog:
            description = ', '.join(name + _LABELS.get(name, '') for name in sorted(names))
        elif compact and len(names) > 1:
            description = f'{len(names)} tools, search by query'
        else:
            description = 'select with tools: ' + ', '.join(sorted(names))
        return f'{group} ({description})'

    groups = list(dict.fromkeys((*hidden, *can_clear)))
    props = {'groups': {'type': 'array', 'items': {'type': 'string', 'enum': groups}, 'minItems': 1}}
    if catalog or can_clear:
        selection = ('Last selection: choose now. Listing leaves no step to select.' if remaining == 2 else
                     'Directory names to add. Omit to list, [] to release.')
        props['tools'] = {'type': 'array', 'items': {'type': 'string'}, 'description': selection}
    if compact or can_clear:
        props['query'] = {'type': 'string', 'description': 'Match words in names or descriptions. One match opens it, many list names.'}
        props['after'] = {'type': 'string', 'description': 'Continue listing with next_after.'}
    listing = '; '.join([*(label(group) for group in hidden),
                         *(f'{g} (fully selected)' for g in can_clear if g not in hidden)])
    return {'type': 'function', 'function': {
        'name': EXPAND_TOOL_NAME,
        'description': f'Choose a tool group: {listing}.',
        'parameters': {'type': 'object', 'properties': props, 'required': ['groups'], 'additionalProperties': False}}}


def offer_groups(schemas, groups, directories, expanded, *, remaining=float('inf')):
    hidden = {group: names for group, entries in groups.items()
              if group and (group in directories or group not in expanded)
              and (names := entries.keys() - expanded)}
    can_clear = sorted(g for g in directories if groups[g].keys() & expanded)
    if not hidden and not can_clear:
        return schemas
    omitted = set().union(*hidden.values())
    offered = [s for s in schemas if s['function']['name'] not in omitted]
    if remaining > 1:
        offered.append(expand_schema(hidden, directories=directories, can_clear=can_clear, remaining=remaining))
    return offered


def _directory_page(names, after):
    page, used = [], 0
    for name in sorted(names):
        if name <= after:
            continue
        used += len(name.encode()) + 2
        if page and used > BUDGET['tool']:
            return f'Tool directory (next_after={page[-1]}): ' + ', '.join(page)
        page.append(name)
    return 'Tool directory: ' + ', '.join(page) if page else 'No more directory tools.'


def open_groups(args, groups, directories, expanded):
    requested = args.get('groups') if isinstance(args, dict) else None
    if (not isinstance(requested, list) or not requested or set(args) - {'groups', 'tools', 'query', 'after'}
            or any(not isinstance(group, str) for group in requested)):
        return 'expand_capability needs a list of group names.', '被拒绝'

    args = {k: v for k, v in args.items()
            if k not in ('query', 'after') or not isinstance(v, str) or v.strip()}
    missing = set(requested) - groups.keys()
    if not (opened := [g for g in dict.fromkeys(requested) if g and g in groups]):
        return 'No tools in those groups are currently available. Choose a group from the offered directory.', '被拒绝'
    catalog_groups = directories.intersection(opened)
    choices = {name: schema for g in opened if g in catalog_groups for name, schema in groups[g].items()}
    ordinary = set(opened) - directories
    changes, released, listing = ordinary.copy(), [], ''
    tools = args.get('tools')
    if 'tools' in args:
        if not isinstance(tools, list) or 'query' in args or 'after' in args:
            return 'Use a list of tool names or search the directory separately.', '被拒绝'
        lookup = {name: name for name in choices}
        if len(catalog_groups) == 1:
            lookup.update((name.split('__', 2)[-1], name) for name in choices)
        allowed = lookup if choices else {name for group in ordinary for name in groups[group]}
        if any(not isinstance(t, str) or t not in allowed for t in tools):
            if not choices:
                return 'Ordinary groups open without tools.', '被拒绝'
            return 'Choose exact names. ' + _directory_page(choices, ''), '被拒绝'
        if choices:
            tools = {lookup[t] for t in tools}
    elif choices or 'query' in args or 'after' in args:
        query, after = args.get('query', ''), args.get('after', '')
        if not choices or not isinstance(query, str) or not isinstance(after, str):
            return 'Search a directory with query text or list its names.', '被拒绝'
        matches = choices.keys()
        if query:
            words = query.casefold().split()
            matches = []
            for name, schema in choices.items():
                text = (name + ' ' + (schema['function'].get('description') or '')).casefold()
                if all(word in text for word in words):
                    matches.append(name)
            if not matches:
                return 'No matching directory tools. Try fewer words.', '被拒绝'
        if after and after not in matches:
            return 'Directory changed. Restart without after.', '被拒绝'
        if query and len(matches) == 1 and not after:
            tools = matches
        else:
            listing = _directory_page(matches, after)
    if choices and tools:
        prior = {n: s for g in directories for n, s in groups[g].items() if n in expanded}
        offered = {**prior, **{n: choices[n] for n in tools}}
        if len(offered) > 1 and _exceeds(map(schema_bytes, offered.values()), BUDGET['group']):
            return ('Group byte budget exceeded. Release choices with tools=[]. Selected: ' + ', '.join(prior)), '被拒绝'
        changes.update(tools)
    elif choices and tools is not None:
        released = [n for n in choices if n in expanded]
        if not released and not ordinary:
            return 'No selected tools in these directories to release.', '被拒绝'
    added, already = [], []
    for key in sorted(changes):
        (already if key in expanded else added).extend(groups[key] if key in ordinary else (key,))
    expanded.difference_update(released)
    expanded.update(changes)
    return '\n'.join(filter(None, (
        'Opened: ' + ', '.join(added) if added else '',
        'Already open: ' + ', '.join(already) if already else '',
        'Released: ' + ', '.join(released) if released else '',
        listing,
        'Unavailable: ' + ', '.join(sorted(missing)) if missing else '',
    ))), '成功'


def inventory(schemas, configured, *, services=None, selected=()):
    """Every tool definition with its size and where it sits, for the context page and the budget check."""
    rows, always_on, group_bytes = [], 0, {}
    groups, directories = grouped_schemas(schemas, configured, services)
    offered = offer_groups(schemas, groups, directories, set(selected))
    if offered is not schemas:
        groups.setdefault(None, {})[EXPAND_TOOL_NAME] = offered[-1]
    for group, entries in groups.items():
        for name, schema in entries.items():
            size = schema_bytes(schema)
            rows.append({'name': name, 'bytes': size, 'group': group})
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
    return {'rows': rows, 'always_on_bytes': always_on, 'budget': dict(BUDGET),
            'over': over}
