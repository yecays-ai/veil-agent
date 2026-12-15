"""One table for what each tool does to Lan's things.

Three places used to keep their own lists (long tasks: read-only and side-effect; delegated investigations:
read-only). They are now derived from this table, so a new tool is classified once.

Flags: r = read-only inside a long task, w = has side effects inside a long task, d = a delegated investigation
may use it. This table decides nothing about permission: asking, allowing and refusing stay in tools_agent.tool_policy
and in each tool.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import threading
import time


_execution_task = ContextVar('execution_task', default='')
_host_work = ContextVar('host_work', default=None)


@dataclass(frozen=True)
class HostWork:
    """Provenance for an active owner request, held only in this process."""

    role: str
    request: str
    deadline: float = field(default_factory=lambda: time.monotonic() + 1800)
    cancelled: threading.Event = field(default_factory=threading.Event)

    def valid(self, role):
        return self.role == role and time.monotonic() < self.deadline and not self.cancelled.is_set()


def current_host_work():
    return _host_work.get()


@contextmanager
def host_work_scope(work):
    token = _host_work.set(work)
    try:
        yield
    finally:
        _host_work.reset(token)


def current_execution_task():
    return _execution_task.get()


@contextmanager
def execution_task(task_id):
    """Associate a tool turn with a task. This identity grants no permissions."""
    token = _execution_task.set(task_id or '')
    try:
        yield
    finally:
        _execution_task.reset(token)


TOOL_ACCESS = {
    'append_file': 'w',
    'breath_search': 'rd',
    'create_directory': 'w',
    'delete_file': 'w',
    'desktop_tidy_apply': 'w',
    'desktop_tidy_revert': 'w',
    'directory_tree': 'rd',
    'edit_file': 'w',
    'get_file_info': 'rd',
    'github_read': 'd',
    'grant_append': 'w',
    'hold': 'w',
    'lab_file_digest': 'r',
    'list_directory': 'rd',
    'list_directory_with_sizes': 'rd',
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
    'move_lab_file': 'w',
    'read_multiple_files': 'rd',
    'read_text_file': 'rd',
    'run_command': 'w',
    'run_lab_python': 'w',
    'search_chat_history': 'd',
    'search_files': 'rd',
    'trace': 'w',
    'web_fetch': 'd',
    'web_research': 'd',
    'web_search': 'd',
    'windows_discover_apps': 'r',
    'write_file': 'w',
}


def tools_with(flag):
    return frozenset(name for name, flags in TOOL_ACCESS.items() if flag in flags)


SIDE_EFFECT_TOOLS = tools_with('w')
READ_ONLY_TOOLS = tools_with('r')


# Reading again is not evidence that an interrupted long-task write succeeded.
REPLAY_READ_ONLY_TOOLS = READ_ONLY_TOOLS | {
    'autonomy_history',
    'browser',
    'desktop_find_file',
    'desktop_icons_read',
    'desktop_list',
    'expand_capability',
    'github_read',
    'long_task_status',
    'mcp_status',
    'memory_timeline',
    'search_chat_history',
    'web_fetch',
    'web_research',
    'web_search',
    'windows_foreground',
    'windows_list',
    'windows_observe',
}


def replay_has_side_effect(name, explicit=None):
    return explicit if explicit is not None else name not in REPLAY_READ_ONLY_TOOLS


def capability_policy_label(policy, canonical_name, cfg):
    from veil.core.agent_types import identity_text

    if policy == 'allow':
        label = 'Direct use'
    elif policy == 'desktop_read':
        label = 'Direct read-only Windows observation'
    elif policy == 'desktop_file_read':
        label = identity_text("Direct read-only access to {user_name}'s visible Desktop files", cfg)
    elif policy == 'desktop_control':
        label = identity_text('Windows actions inside the program allowlist; saving, sending or overwriting asks {user_name}', cfg)
    elif policy == 'desktop_create':
        label = identity_text('Create files in {user_name}\'s Windows folders; rewrite or trash only your own', cfg)
    elif policy == 'desktop_tidy':
        label = identity_text("Organize {user_name}'s visible desktop files via one fixed approved list, with revert", cfg)
    elif policy == 'ask':
        label = identity_text("Needs {user_name}'s approval where policy requires it", cfg)
    elif policy == 'workspace':
        label = 'Direct use anywhere in your own workspace (replaced or deleted files keep a previous version)'
    elif policy == 'lab':
        label = 'Direct use on workspace pages and Lab scripts (no host scripts)'
    elif canonical_name == 'trace':
        label = identity_text("Deletion needs {user_name}'s approval", cfg)
    else:
        label = 'Available'
    return label


def _job_handlers(files):
    files = getattr(files, 'files', files)
    reader = getattr(files, 'desktop_file_reads', None)
    sandbox = getattr(files, 'lab_sandbox', None)
    return (reader if reader and reader.enabled else None,
            sandbox.jobs if sandbox and sandbox.enabled else None)


def task_jobs(files, task_id):
    reader, lab = _job_handlers(files)
    scan = getattr(reader, 'scan', None)
    host = getattr(getattr(files, 'files', files), 'host_jobs', None)
    data = (lab.snapshot() if lab else {}, getattr(scan, 'state', {}), *(host.snapshot() if host else []))
    return [{key: record[key] for key in ('job_id', 'status', 'files', 'native_outputs') if key in record}
            for record in data if record.get('execution_task_id') == task_id]


def job_control(files, args, *, owner=False):
    host = getattr(getattr(files, 'files', files), 'host_jobs', None)
    if host and (args.get('action') == 'list' or str(args.get('job_id', '')).startswith('host-')):
        return host.control(args, owner=owner)
    job_id, action = args.get('job_id'), args.get('action', 'status')
    if set(args) - {'job_id', 'action'} or not isinstance(job_id, str) or action not in ('status', 'stop'):
        return 'Give a job_id and status or stop.', '被拒绝', 'job'
    reader, lab = _job_handlers(files)
    scan = getattr(reader, 'scan', None)
    if job_id == getattr(scan, 'state', {}).get('job_id'):
        return reader.invoke('desktop_list', {'scan': action, 'job_id': job_id})
    if lab:
        return lab.control(job_id, action)
    return 'Unknown job.', '被拒绝', 'job'
