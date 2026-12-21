"""One table for what each tool does to Lan's things.

Flags: r = read-only inside a long task, w = side effects inside a long task,
d = read-only subagent mode may use it, f = full subagent (including non-host workspace use), p = replay read-only (re-reading does not prove a prior write succeeded),
o = polling: confirmed repeats are safe in a fresh wake after an interruption.
This module owns registration policy and model-facing availability. Implementations enforce their operation-specific scope.
"""
from dataclasses import dataclass
from collections.abc import Callable, Iterable
from typing import Protocol

# Only these built-in tools can enter the service directory. Per-turn tools are
# offered by chat itself; external MCP services use their own explicit configuration.
LOCAL_TOOL_POLICIES = {
    **dict.fromkeys(('run_command', 'list_directory', 'read_text_file', 'write_file', 'read_image',
                     'web_search', 'web_fetch', 'web_research', 'browser', 'screen_pop',
                     'hold', 'trace', 'breath_search', 'memory_read', 'memory_catalog',
                     'memory_history', 'memory_timeline'), 'allow'),
    **dict.fromkeys(('windows_list', 'windows_foreground', 'windows_observe',
                     'windows_discover_apps', 'desktop_icons_read'), 'desktop_read'),
    **dict.fromkeys(('windows_launch', 'windows_manage', 'windows_control_action',
                     'windows_canvas_action', 'desktop_icons_arrange', 'desktop_icons_restore'), 'desktop_control'),
    **dict.fromkeys(('move_lab_file', 'lab_file_digest'), 'workspace'),
    **dict.fromkeys(('preview_lab_page', 'open_lab_game', 'run_lab_python'), 'lab'),
}


def tool_policy(name):
    return 'allow' if name in ('set_next_wake', 'set_wake_rhythm', 'request_approval') else LOCAL_TOOL_POLICIES.get(name, 'deny')


def permitted_tools(server_tools, *, host_execution=True):
    """Convert only application-allowlisted MCP tools to OpenAI tool schemas."""
    result = []
    for tool in server_tools:
        if (tool.name == 'run_command' and not host_execution) or tool.name not in LOCAL_TOOL_POLICIES:
            continue
        parameters = tool.inputSchema
        if isinstance(parameters, dict) and '$schema' in parameters:
            parameters = {k: v for k, v in parameters.items() if k != '$schema'}
        description = tool.description or tool.name
        if not host_execution and tool.name in ('list_directory', 'read_text_file', 'write_file', 'read_image'):
            description = (description.replace('any host path (absolute or relative to workspace)', 'a workspace path')
                           .replace('any host path', 'a workspace path').replace('any host folder', 'a workspace folder'))
            props = parameters.get('properties', {}) if isinstance(parameters, dict) else {}
            if 'Absolute path or relative to workspace.' in (path := props.get('path', {})).get('description', ''):
                parameters = {**parameters, 'properties': {**props, 'path': {**path, 'description':
                    path['description'].replace('Absolute path or relative to workspace.', 'Path relative to workspace.')}}}
        result.append({'type': 'function', 'function': {'name': tool.name, 'description': description, 'parameters': parameters}})
    return result


WINDOWS_WRITES = frozenset(name for name, policy in LOCAL_TOOL_POLICIES.items() if policy == 'desktop_control')

TOOL_ACCESS = {
    **dict.fromkeys(WINDOWS_WRITES, 'w'),
    **dict.fromkeys(('append_file', 'create_directory', 'delete_file', 'edit_file', 'hold',
                     'run_lab_python', 'trace'), 'w'),
    **dict.fromkeys(('move_lab_file', 'run_command', 'write_file'), 'wf'),
    **dict.fromkeys(('directory_tree', 'get_file_info', 'list_directory',
                     'list_directory_with_sizes', 'read_image', 'read_multiple_files', 'read_text_file', 'search_files',
                     'mcp__galatea_garden__get_chat_messages', 'mcp__galatea_garden__get_game_summary',
                     'mcp__galatea_garden__get_machine', 'mcp__galatea_garden__get_my_status',
                     'mcp__galatea_garden__get_self', 'mcp__galatea_garden__get_thread',
                     'mcp__galatea_garden__get_tool_schema', 'mcp__galatea_garden__list_activity',
                     'mcp__galatea_garden__list_games', 'mcp__galatea_garden__list_threads',
                     'mcp__github__github_read', 'mcp__xiaohongshu__xiaohongshu'), 'rd'),
    **dict.fromkeys(('breath_search', 'memory_catalog', 'memory_history', 'memory_read', 'windows_discover_apps', 'mcp__galatea_garden__nostos_status',
                     'mcp__nowhere__atlas', 'mcp__nowhere__journal', 'mcp__nowhere__journeys_list',
                     'mcp__nowhere__listen', 'mcp__nowhere__look', 'mcp__nowhere__look_around',
                     'mcp__nowhere__marks', 'mcp__nowhere__notebook', 'mcp__nowhere__postcards',
                     'mcp__nowhere__quotes', 'mcp__nowhere__souvenir', 'mcp__nowhere__where_am_i',
                     'mcp__printer__preview_image', 'mcp__printer__preview_note', 'mcp__printer__read_print'), 'r'),
    'lab_file_digest': 'rd',
    'mcp__galatea_garden__list_notifications': 'o',
    'browser': 'dp',
    'search_chat_history': 'p',
    **dict.fromkeys(('web_fetch', 'web_research', 'web_search'), 'fp'),
    **dict.fromkeys(('autonomy_history', 'desktop_icons_read', 'expand_capability',
                     'long_task_status', 'mcp_status', 'memory_timeline',
                     'windows_foreground', 'windows_list', 'windows_observe'), 'p'),
}


def tools_with(flag):
    return frozenset(name for name, flags in TOOL_ACCESS.items() if flag in flags)


SIDE_EFFECT_TOOLS = tools_with('w')
READ_ONLY_TOOLS = tools_with('r')
REPLAY_READ_ONLY_TOOLS = READ_ONLY_TOOLS | tools_with('p')
POLLING_TOOLS = tools_with('o')


def replay_has_side_effect(name, explicit=None):
    return explicit if explicit is not None else name not in REPLAY_READ_ONLY_TOOLS


def capability_policy_label(policy, canonical_name, cfg):
    from veil.core.agent_types import identity_text

    if canonical_name == 'trace':
        return identity_text("Deletion needs {user_name}'s approval", cfg)
    return {
        'allow': 'Direct use',
        'desktop_read': 'Direct read-only Windows observation',
        'desktop_control': identity_text('Windows actions inside the program allowlist; saving, sending or overwriting asks {user_name}', cfg),
        'ask': identity_text("Needs {user_name}'s approval where policy requires it", cfg),
        'workspace': 'Direct use anywhere in your own workspace (replaced or deleted files keep a previous version)',
        'lab': 'Preview or open workspace HTML pages',
    }.get(policy, 'Available')


class ToolSchema(Protocol):
    name: str
    description: str
    inputSchema: dict


@dataclass(frozen=True)
class ToolBinding:
    schemas: Callable[[], Iterable[ToolSchema]]
    execute: Callable[[str, dict, Callable, Callable[[], bool] | None, bool], tuple[str, str, str]]
    preview: Callable[[str, dict], str]


class ToolDirectory:
    """One name-to-executor contract. Each service owns its own schemas and flags."""
    def __init__(self, bindings: Iterable[ToolBinding], *,
                 description='', begin=None, startup_notice=None):
        self.bindings = list(bindings)
        self.description = description
        self._begin = begin
        self.startup_notice = startup_notice

    def begin_request(self, autonomy=False):
        if self._begin is not None:
            self._begin(autonomy)

    @property
    def tools(self):
        return list({schema.name: schema for binding in self.bindings for schema in binding.schemas()
                     if schema.name in LOCAL_TOOL_POLICIES}.values())

    def _binding(self, name):
        # Match the offered catalog's last provider without building the entire catalog.
        if name in LOCAL_TOOL_POLICIES:
            return next((binding for binding in reversed(self.bindings)
                         if any(schema.name == name for schema in binding.schemas())), None)

    def invoke(self, name, args, approval=input, *, should_stop=None, owner_host_turn=False):
        if (binding := self._binding(name)) is None:
            return 'This tool is no longer available for the current role.', '被拒绝', name
        return binding.execute(name, args, approval, should_stop, owner_host_turn)

    def preview_summary(self, name, args):
        binding = self._binding(name)
        return binding.preview(name, args) if binding else name
