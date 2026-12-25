"""Tickets 216 and 357: one table says, for every tool, whether each request carries its text or Peter opens it.

Opening a group only adds its tools to the list offered to the model; tool permissions, approvals and budgets are
unchanged. Groups come from the role's `[tools] tool_groups`; a role without that setting offers everything as before.

Adding a tool (ticket 357): put its name in ALWAYS_ON or in one group below. New tools belong in a group unless
about a tenth of recent requests use them. A tool this table does not know lands in `other`, and a new MCP service
becomes its own group, so nothing new is carried on every request by accident. `tests/test_tool_budget.py` fails when
a tool the program defines is missing here or the text carried on every request outgrows BUDGET.
"""

import json


ALWAYS_ON = frozenset({
    # Everyday conversation and tangible gestures: keep these reachable before expanding.
    'send_message', 'recall_message', 'message_interact', 'stay_silent', 'reply_later', 'stickers', 'screen_pop',
    'mcp__printer__preview_note', 'mcp__printer__preview_image', 'mcp__printer__submit_print',
    'open_lab_game', 'preview_lab_page', 'lab_file_digest',
    # memory he uses in most conversations
    'hold', 'breath_search', 'memory_read', 'search_chat_history', 'thought', 'life_record',
    'profile_manifest', 'profile_edit', 'autonomy_history',
    # ticket 413: the user wants him to maintain "things not finished yet" himself, so it cannot sit in a
    # group he has to open first (it had never been called once while hidden there).
    'ongoing_update',
    # Host execution, real-path file tools, subagents, and window observation. Web search/fetch follow the role's web setting.
    'run_command', 'list_directory', 'read_text_file', 'write_file',
    'windows_foreground', 'windows_list', 'windows_observe',
    'desktop_icons_read', 'desktop_icons_arrange', 'desktop_icons_restore',
    # wakes and long tasks: a running long task must always be able to report progress
    'set_next_wake', 'long_task_status', 'long_task_update', 'request_approval',
    # plumbing
    'expand_capability', 'mcp_status',
})

GROUP_TOOL_NAMES = {
    'web': frozenset({'web_search', 'web_fetch', 'web_research'}),
    'desktop_control': frozenset({'read_image', 'windows_launch', 'windows_manage', 'windows_control_action',
                                  'windows_canvas_action', 'windows_discover_apps'}),
    'memory_admin': frozenset({'trace', 'memory_history', 'memory_catalog', 'memory_timeline'}),
    # Phase 2b: rarer workspace/lab tools; files are opened from here when the work needs them.
    'lab': frozenset({'move_lab_file', 'subagent', 'mcp_local'}),
    # Phase 2b: his own rhythm and records, asked about now and then rather than every turn.
    'self': frozenset({'set_wake_rhythm', 'card_action', 'capability_history', 'model_routing', 'generate_image', 'wallet', 'bookkeeping'}),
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
GROUP_SUMMARIES = {
    'web': 'signed-in Chrome: click refs or exact visible text, scroll, search, screenshot; click/navigation already return fresh snapshots; if closed launch via desktop_control',
    'web_advanced': 'browser scripts, upload, hover, dialogs, console, debug and close tab',
    'github': 'GitHub read-only: repositories, issues, PRs, commits, and CI',
    'github_write': 'GitHub writes: commit and open a PR on your own branch; other changes may require approval',
    'desktop_control': 'window actions and image tools',
    'memory_admin': 'editing or deleting one memory, catalog, history and reflection',
    'garden_forum': 'the Galatea garden forum: threads, replies, notifications',
    'garden_play': 'the Nostos game in the garden',
    'garden_games': 'board games and game chat in the Galatea garden',
    'garden_more': 'the rest of the garden: drift bottles, likes/follows, profile and avatar',
    'nowhere': 'Nowhere travel',
    'other': 'newer abilities that are not sorted into a group yet',
    'lab': 'Lab files and delegated work',
    'self': 'wake rhythm, virtual cards, virtual wallet, shared bookkeeping, image generation and ability history',
    'social': 'the Galatea garden forum and drift bottle, Nowhere travel',
}
# A role may still choose the combined social group instead of its parts.
SOCIAL_PARTS = ('garden_forum', 'garden_play', 'garden_games', 'garden_more', 'nowhere')
TOOL_GROUPS = tuple(GROUP_SUMMARIES)
# A group stays open for the request that opened it and this many later chat requests; an
# autonomous wake keeps it until that wake ends.
CHAT_WARM_REQUESTS = 3
EXPAND_TOOL_NAME = 'expand_capability'
SERVICE_GROUP_PREFIX = 'mcp_'
# Ticket 357 budget, in bytes of tool definitions as sent. Draft numbers until the full list has been measured on
# Lan's computer; OVERSIZE_EXEMPT lists the tools that were already larger and takes no new members.
BUDGET = {'always_on': 36000, 'tool': 1500, 'group': 12000}
OVERSIZE_EXEMPT = frozenset({'hold', 'trace', 'long_task_update', 'screen_pop',
                             'windows_canvas_action'})


def _service_group(name):
    if isinstance(name, str) and name.startswith('mcp__') and name.count('__') >= 2:
        return SERVICE_GROUP_PREFIX + name.split('__')[1]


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


def effective_group(name, configured, *, autonomy=False, services=None):
    """The group that hides a tool for this role and request kind, or None if directly offered."""
    if not configured or autonomy and name in ('web_search', 'web_fetch'):
        return None  # Restore public lookup without making the heavier web tools standing tools.
    group = group_of(name)
    if services is not None and isinstance(name, str) and name.startswith('mcp__'):
        provider = services.managed_provider(name)
        if provider == 'chrome_bridge':
            group = 'web_advanced' if name.rsplit('__', 1)[-1] in BROWSER_ADVANCED else 'web'
        elif provider == 'github':
            group = 'github' if services.subagent_readable(name) is True else 'github_write'
        elif group in ('web', 'github'):
            group = _service_group(name)
    if group is None:
        return None
    if group in configured:
        return group
    if group == 'github_write' and 'github' in configured:
        return group
    if group in ('web', 'web_advanced') and ('other' in configured or 'web' in configured):
        return group
    if group in SOCIAL_PARTS and 'social' in configured:
        return 'social'
    # A role that lists `other` also keeps services this table has never heard of out of every request.
    if group.startswith(SERVICE_GROUP_PREFIX) and 'other' in configured:
        return group
    return None


def groups_named(requested, configured):
    """Group names Peter asked to open -> the ones this role has. `social` still opens all of its parts."""
    opened = []
    for item in requested:
        parts = [item]
        if item == 'social' and 'social' not in configured:
            parts = [part for part in SOCIAL_PARTS if part in configured]
        for part in parts:
            if ((part in configured or part == 'github_write' and 'github' in configured
                 or part == 'web_advanced' and 'web' in configured
                 or (part in ('web', 'web_advanced') or part.startswith(SERVICE_GROUP_PREFIX)) and 'other' in configured)
                    and part not in opened):
                opened.append(part)
    return opened


def schema_bytes(schema):
    return len(json.dumps(schema, ensure_ascii=False).encode())


def grouped_schemas(schemas, configured, services, *, autonomy=False, originals=None):
    """A service directory keeps all native tools discoverable without sending every definition."""
    groups = {}
    for schema in schemas:
        name = schema['function']['name']
        group = effective_group((originals or {}).get(name, name), configured, services=services, autonomy=autonomy)
        groups.setdefault(group, {})[name] = schema
    directories = {g for g, entries in groups.items() if g in GITHUB_GROUPS or
                   g and g.startswith(SERVICE_GROUP_PREFIX) and sum(map(schema_bytes, entries.values())) > BUDGET['group']}
    return groups, directories


def expand_schema(hidden, *, local_mcp, directories):
    def label(group):
        suffix = ', local MCP setup' if group == 'lab' and local_mcp else ''
        summary = GROUP_SUMMARIES.get(group) or f'tools from the {group.removeprefix(SERVICE_GROUP_PREFIX)} service'
        return f'{group} ({summary}{suffix})'
    listing = '; '.join(map(label, hidden))
    return {'type': 'function', 'function': {
        'name': EXPAND_TOOL_NAME,
        'description': 'Open tools for the next step: ' + listing + '. Use listed tools directly. Permissions unchanged.',
        'parameters': {'type': 'object', 'properties': {
            'groups': {'type': 'array', 'items': {'type': 'string', 'enum': list(hidden)}, 'minItems': 1},
            **({'tools': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1,
                          'description': 'Large directories only: omit to list names, or choose exact names within the definition byte budget. Ordinary groups open directly.'}}
               if directories.intersection(hidden) else {}),
            'reason': {'type': 'string'},
        }, 'required': ['groups'], 'additionalProperties': False}}}


def inventory(schemas, configured, aliases=None, *, services=None, selected=()):
    """Every tool definition with its size and where it sits, for the context page and the budget check."""
    originals = {alias: name for name, alias in (aliases or {}).items()}
    rows, always_on, group_bytes = [], 0, {}
    groups, directories = grouped_schemas(schemas, configured, services, originals=originals)
    for group, entries in groups.items():
        for name, schema in entries.items():
            tool = originals.get(name, name)
            size = schema_bytes(schema)
            rows.append({'name': name, 'tool': tool, 'bytes': size, 'group': group})
            if group is None:
                always_on += size
            elif group not in directories or tool in selected:
                group_bytes[group] = group_bytes.get(group, 0) + size
    over = []
    if always_on > BUDGET['always_on']:
        over.append({'kind': 'always_on', 'bytes': always_on, 'limit': BUDGET['always_on']})
    over.extend({'kind': 'group', 'group': group, 'bytes': size, 'limit': BUDGET['group']}
                for group, size in sorted(group_bytes.items()) if size > BUDGET['group'])
    rows.sort(key=lambda row: (row['group'] is not None, row['group'] or '', -row['bytes']))
    return {'rows': rows, 'always_on_bytes': always_on, 'group_bytes': group_bytes, 'budget': dict(BUDGET),
            'over': over}


# Ticket 360: a one-line, program-written note kept on a message Peter sends during an autonomous wake,
# so the chat model later knows where the message came from. It names only the kind of place he
# visited, never what he read or wrote there; autonomy_history has the rest.
ORIGIN_LABELS = (
    ('garden_forum', 'the garden forum'), ('garden_play', 'the garden island game'),
    ('garden_games', 'garden board games'), ('garden_more', 'the garden'), ('nowhere', 'a Nowhere trip'),
    ('web', 'browsing the web'), ('github', 'reading GitHub'), ('desktop_control', 'using desktop apps'))


def origin_note(tool_summaries, canonical=lambda name: name):
    """Kinds of places Peter used successfully so far in this wake, as a short phrase ('' when none)."""
    seen = set()
    for item in tool_summaries or ():
        if isinstance(item, dict) and item.get('state') == '成功':
            name = canonical(item.get('tool'))
            group = group_of(name) or _service_group(name)
            if group is None and name in ('write_file',):
                seen.add('your lab')
            elif group:
                seen.add(next((label for key, label in ORIGIN_LABELS if key == group), None)
                         or ('another service' if group.startswith('mcp_') else None))
    labels = [label for _, label in ORIGIN_LABELS if label in seen]
    labels += sorted(seen - set(labels) - {None})
    return ', '.join(labels[:3])
