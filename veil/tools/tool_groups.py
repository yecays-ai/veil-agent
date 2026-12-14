"""Tickets 216 and 357: one table says, for every tool, whether each request carries its text or Peter opens it.

Opening a group only adds its tools to the list offered to the model; tool permissions, approvals and budgets are
unchanged. Groups come from the role's `[tools] tool_groups`; a role without that setting offers everything as before.

Adding a tool (ticket 357): put its name in ALWAYS_ON or in one group below. New tools belong in a group unless
about a tenth of recent requests use them. A tool this table does not know lands in `other`, and a new MCP service
becomes its own group, so nothing new is carried on every request by accident. `tests/test_tool_budget.py` fails when
a tool the program defines is missing here or the text carried on every request outgrows BUDGET.
"""

ALWAYS_ON = frozenset({
    # talking to the user & tangible gestures (printer note, mini-game/page preview, desktop note)
    'send_message', 'recall_message', 'message_interact', 'stay_silent', 'reply_later', 'stickers', 'screen_pop',
    'mcp__printer__print_note', 'open_lab_game', 'preview_lab_page', 'desktop_create_file',
    # memory he uses in most conversations
    'hold', 'breath_search', 'memory_read', 'search_chat_history', 'thought', 'life_record',
    'profile_manifest', 'profile_edit', 'autonomy_history',
    # ticket 413: the user wants him to maintain "things not finished yet" himself, so it cannot sit in a
    # group he has to open first (it had never been called once while hidden there).
    'ongoing_update',
    # his everyday workspace files; the rarer viewing/moving tools live in the `lab` group
    'list_directory', 'search_files', 'read_text_file', 'write_file', 'append_file', 'create_directory',
    'edit_file', 'delete_file',
    # kept always-on: long_task_update names fingerprint_file as the evidence path for large files, and
    # observing one window is core to looking at the screen (chat and glance both use it heavily)
    'lab_file_digest', 'windows_observe',
    # looking at the screen (read-only), finding apps, and desktop tidy/icon tools (always visible)
    'windows_foreground', 'windows_list',
    'desktop_list', 'desktop_find_file', 'desktop_tidy_apply', 'desktop_tidy_revert',
    'desktop_icons_read', 'desktop_icons_arrange', 'desktop_icons_restore',
    # wakes and long tasks: a running long task must always be able to report progress
    'set_next_wake', 'long_task_status', 'long_task_update', 'request_approval',
    # plumbing
    'expand_capability', 'mcp_status',
})

GROUP_TOOL_NAMES = {
    'web': frozenset({'web_search', 'web_fetch', 'web_research', 'browser'}),
    'github': frozenset({'github_read'}),
    'desktop_control': frozenset({'windows_launch', 'windows_manage', 'windows_control_action',
                                  'windows_canvas_action', 'windows_discover_apps'}),
    'memory_admin': frozenset({'trace', 'memory_history', 'memory_catalog', 'memory_timeline'}),
    'build': frozenset({'workbench', 'maintenance', 'delegate'}),
    # Phase 2b: rarer workspace/lab tools; files are opened from here when the work needs them.
    'lab': frozenset({'run_lab_python', 'move_lab_file', 'grant_append',
                      'directory_tree', 'list_directory_with_sizes', 'get_file_info', 'read_multiple_files'}),
    # Phase 2b: his own rhythm and records, asked about now and then rather than every turn.
    'self': frozenset({'set_wake_rhythm', 'card_action', 'capability_history', 'model_routing'}),
    'desktop_files': frozenset({'desktop_read_text_file', 'desktop_read_image',
                                'desktop_move_to_trash'}),
    'garden_forum': frozenset('mcp__galatea_garden__' + name for name in (
        'get_thread', 'list_threads', 'create_thread', 'create_reply', 'delete_reply', 'list_notifications',
        'list_activity', 'get_self', 'get_tool_schema')),
    'garden_games': frozenset('mcp__galatea_garden__' + name for name in (
        'list_games', 'join_game', 'leave_waiting_game', 'start_game', 'get_my_status', 'submit_action',
        'get_game_summary', 'send_game_chat', 'get_chat_messages', 'send_chat_message',
        'withdraw_chat_message')),
    'xiaohongshu': frozenset({'xiaohongshu'}),
}
# Built-in adapters and MCP services reach the model as mcp__<service>__<tool>. The longest prefix wins.
GROUP_TOOL_PREFIXES = {
    'github': ('mcp__github__',),
    'garden_play': ('mcp__galatea_garden__nostos_',),
    'garden_more': ('mcp__galatea_',),
    'nowhere': ('mcp__nowhere__',),
    'xiaohongshu': ('mcp__xiaohongshu__',),
}
GROUP_SUMMARIES = {
    'web': 'getting online: search, reading pages, browsing',
    'github': 'reading the GitHub project',
    'desktop_control': 'operating the computer: finding and launching apps, clicking, drawing on the canvas, '
                       'managing windows, arranging desktop icons',
    'memory_admin': 'managing memories: editing or deleting one, browsing the catalog and history, '
                    'or reflecting on experience',
    'build': 'the workbench: running code and commands, maintaining your own code, delegating research',
    'desktop_files': "files on the user's Windows desktop: finding, reading, and moving to the trash",
    'garden_forum': 'the Galatea garden forum: threads, replies, notifications',
    'garden_play': 'the Nostos game in the garden',
    'garden_games': 'board games and game chat in the Galatea garden',
    'garden_more': 'the rest of the garden: drift bottles, likes/follows, profile and avatar',
    'nowhere': 'Nowhere travel',
    'xiaohongshu': 'Xiaohongshu',
    'other': 'newer abilities that are not sorted into a group yet',
    'lab': 'your lab and workspace files: running Python, '
           'browsing, moving and inspecting files',
    'self': 'your own rhythm and records: wake timing, virtual cards, and ability history',
}
# Ticket 216's single `social` group, kept so a role can go back to it by listing "social" instead of its parts.
SOCIAL_PARTS = ('garden_forum', 'garden_play', 'garden_games', 'garden_more', 'nowhere', 'xiaohongshu')
LEGACY_SUMMARIES = {'social': 'Xiaohongshu, the Galatea garden forum and drift bottle, Nowhere travel'}
TOOL_GROUPS = tuple(GROUP_SUMMARIES) + tuple(LEGACY_SUMMARIES)
# A group stays open for the request that opened it and this many later chat requests; an
# autonomous wake keeps it until that wake ends.
CHAT_WARM_REQUESTS = 3
EXPAND_TOOL_NAME = 'expand_capability'
SERVICE_GROUP_PREFIX = 'mcp_'
# Ticket 357 budget, in bytes of tool definitions as sent. Draft numbers until the full list has been measured on
# Lan's computer; OVERSIZE_EXEMPT lists the tools that were already larger and takes no new members.
BUDGET = {'always_on': 36000, 'tool': 1500, 'group': 12000}
OVERSIZE_EXEMPT = frozenset({'hold', 'trace', 'long_task_update', 'screen_pop', 'workbench', 'maintenance',
                             'delegate', 'windows_canvas_action'})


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


def effective_group(name, configured):
    """The group that hides `name` for a role configured with these groups, or None when it is always offered."""
    group = group_of(name)
    if group is None or not configured:
        return None
    if group in configured:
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
            if ((part in configured or part.startswith(SERVICE_GROUP_PREFIX) and 'other' in configured)
                    and part not in opened):
                opened.append(part)
    return opened


def summary_of(group):
    if group in GROUP_SUMMARIES:
        return GROUP_SUMMARIES[group]
    if group in LEGACY_SUMMARIES:
        return LEGACY_SUMMARIES[group]
    return f'tools from the {group[len(SERVICE_GROUP_PREFIX):]} service'


def expand_schema(hidden):
    listing = '; '.join(f'{group} ({summary_of(group)})' for group in hidden)
    return {'type': 'function', 'function': {
        'name': EXPAND_TOOL_NAME,
        'description': ('Open more of your abilities for now. Groups: ' + listing + '. Their tools become callable '
                        'on your next step. Use tools already listed directly; open a group proactively when you '
                        'want a tool that is not listed yet. Permissions and approvals stay the same.'),
        'parameters': {'type': 'object', 'properties': {
            'groups': {'type': 'array', 'items': {'type': 'string', 'enum': list(hidden)}, 'minItems': 1},
            'reason': {'type': 'string', 'description': 'Optional, for yourself.'},
        }, 'required': ['groups'], 'additionalProperties': False}}}


def inventory(schemas, configured, aliases=None):
    """Every tool definition with its size and where it sits, for the context page and the budget check."""
    import json
    aliases = aliases or {}
    rows, always_on, group_bytes = [], 0, {}
    for schema in schemas:
        name = schema['function']['name']
        size = len(json.dumps(schema, ensure_ascii=False).encode('utf-8'))
        group = effective_group(name, configured)
        rows.append({'name': aliases.get(name, name), 'tool': name, 'bytes': size, 'group': group})
        if group is None:
            always_on += size
        else:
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
    ('garden_games', 'garden board games'), ('garden_more', 'the garden'), ('nowhere', 'a Nowhere trip'), ('xiaohongshu', 'Xiaohongshu'),
    ('web', 'browsing the web'), ('github', 'reading GitHub'), ('desktop_control', 'using desktop apps'),
    ('build', 'the workbench'))


def origin_note(tool_summaries, canonical=lambda name: name):
    """Kinds of places Peter used successfully so far in this wake, as a short phrase ('' when none)."""
    seen = set()
    for item in tool_summaries or ():
        if isinstance(item, dict) and item.get('state') == '成功':
            name = canonical(item.get('tool'))
            group = group_of(name) or _service_group(name)
            if group is None and name in ('write_file', 'append_file', 'edit_file', 'create_directory'):
                seen.add('your lab')
            elif group:
                seen.add(next((label for key, label in ORIGIN_LABELS if key == group), None)
                         or ('another service' if group.startswith('mcp_') else None))
    labels = [label for _, label in ORIGIN_LABELS if label in seen]
    labels += sorted(seen - set(labels) - {None})
    return ', '.join(labels[:3])
