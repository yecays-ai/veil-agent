"""One table for what each tool does to Lan's things.

Three places used to keep their own lists (long tasks: read-only and side-effect; delegated investigations:
read-only). They are now derived from this table, so a new tool is classified once.

Flags: r = read-only inside a long task, w = has side effects inside a long task, d = a delegated investigation
may use it. This table decides nothing about permission: asking, allowing and refusing stay in tools_agent.tool_policy
and in each tool.
"""

TOOL_ACCESS = {
    'append_file': 'w',
    'autonomy_history': 'r',
    'breath_search': 'rd',
    'create_directory': 'w',
    'delete_file': 'w',
    'directory_tree': 'rd',
    'desktop_find_file': 'r',
    'desktop_icons_read': 'r',
    'desktop_list': 'r',
    'edit_file': 'w',
    'get_file_info': 'rd',
    'github_read': 'rd',
    'grant_append': 'w',
    'hold': 'w',
    'lab_file_digest': 'r',
    'list_directory': 'rd',
    'list_directory_with_sizes': 'rd',
    'long_task_status': 'r',
    'mcp__galatea_garden__get_chat_messages': 'rd',
    'mcp__galatea_garden__get_game_summary': 'rd',
    'mcp__galatea_garden__get_machine': 'rd',
    'mcp__galatea_garden__get_my_status': 'rd',
    'mcp__galatea_garden__get_self': 'rd',
    'mcp__galatea_garden__get_thread': 'rd',
    'mcp__galatea_garden__get_tool_schema': 'rd',
    'mcp__galatea_garden__list_activity': 'rd',
    'mcp__galatea_garden__list_games': 'rd',
    'mcp__galatea_garden__list_threads': 'rd',
    'mcp__galatea_garden__nostos_status': 'r',
    'mcp__github__github_read': 'rd',
    'mcp__nowhere__atlas': 'r',
    'mcp__nowhere__journal': 'r',
    'mcp__nowhere__journeys_list': 'r',
    'mcp__nowhere__listen': 'r',
    'mcp__nowhere__look': 'r',
    'mcp__nowhere__look_around': 'r',
    'mcp__nowhere__marks': 'r',
    'mcp__nowhere__notebook': 'r',
    'mcp__nowhere__postcards': 'r',
    'mcp__nowhere__quotes': 'r',
    'mcp__nowhere__souvenir': 'r',
    'mcp__nowhere__where_am_i': 'r',
    'mcp__printer__preview_image': 'r',
    'mcp__printer__preview_note': 'r',
    'mcp__printer__read_print': 'r',
    'memory_catalog': 'rd',
    'memory_history': 'rd',
    'memory_read': 'rd',
    'memory_timeline': 'r',
    'mcp_status': 'r',
    'move_lab_file': 'w',
    'read_multiple_files': 'rd',
    'read_text_file': 'rd',
    'run_lab_python': 'w',
    'search_chat_history': 'rd',
    'search_files': 'rd',
    'trace': 'w',
    'web_fetch': 'rd',
    'web_research': 'rd',
    'web_search': 'd',
    'windows_discover_apps': 'r',
    'windows_foreground': 'r',
    'windows_list': 'r',
    'windows_observe': 'r',
    'write_file': 'w',
}


def tools_with(flag):
    return frozenset(name for name, flags in TOOL_ACCESS.items() if flag in flags)


SIDE_EFFECT_TOOLS = tools_with('w')
READ_ONLY_TOOLS = tools_with('r')


def replay_has_side_effect(name, explicit=None):
    return explicit if explicit is not None else name not in READ_ONLY_TOOLS | {'browser', 'web_search', 'expand_capability'}
