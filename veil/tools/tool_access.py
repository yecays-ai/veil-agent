"""One table for what each tool does to Lan's things.

Three places used to keep their own lists (long tasks: read-only and side-effect; delegated investigations:
read-only). They are now derived from this table, so a new tool is classified once.

Flags: r = read-only inside a long task, w = has side effects inside a long task, d = read-only subagent
mode may use it. This table decides nothing about permission: asking, allowing and refusing stay in tools_agent.tool_policy
and in each tool.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import threading
import time


_execution_task = ContextVar('execution_task', default='')
_host_work = ContextVar('host_work', default=None)
_subagent_id = ContextVar('subagent_id', default='')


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


class HostTurn(threading.local):
    def __init__(self, character_id):
        self.character_id = character_id
        self.owner_host_turn = self.host_work_followup = False

    @contextmanager
    def scope(self, chat, text, autonomy, kwargs):
        system_event = kwargs.get('system_event')
        work = current_host_work() if system_event else None
        eligible = not (autonomy or chat.glance_mode or kwargs.get('reaction_notice'))
        self.owner_host_turn = bool(eligible and (
            (work and work.valid(chat.cfg.id)) if system_event else kwargs.get('persist_user', True)))
        self.host_work_followup = bool(system_event and self.owner_host_turn)
        notices = getattr(chat, 'user_notices', None)
        if self.owner_host_turn and not system_event and (
                getattr(notices, 'host_jobs', None) or getattr(notices, 'subagents', None)):
            work = HostWork(chat.cfg.id, text)
        try:
            with host_work_scope(work if self.owner_host_turn else None):
                yield
        finally:
            self.owner_host_turn = self.host_work_followup = False

    def host_access(self):
        if not self.owner_host_turn:
            return False
        if not self.host_work_followup:
            return True
        work = current_host_work()
        return bool(work and work.valid(self.character_id))

    def owner_job_controls(self):
        return self.host_access() and not self.host_work_followup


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


def current_subagent_id():
    return _subagent_id.get()


@contextmanager
def subagent_scope(sub_id):
    """Tag background work launched inside one subagent so stopping it stops only its own jobs."""
    token = _subagent_id.set(sub_id or '')
    try:
        yield
    finally:
        _subagent_id.reset(token)


WINDOWS_WRITES = frozenset({
    'windows_launch', 'windows_manage', 'windows_control_action', 'windows_canvas_action',
    'desktop_icons_arrange', 'desktop_icons_restore',
})

TOOL_ACCESS = {
    **dict.fromkeys(WINDOWS_WRITES, 'w'),
    'append_file': 'w',
    'breath_search': 'rd',
    'create_directory': 'w',
    'delete_file': 'w',
    'directory_tree': 'rd',
    'edit_file': 'w',
    'get_file_info': 'rd',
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
    'mcp__xiaohongshu__xiaohongshu': 'rd',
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
    'read_image': 'rd',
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
    'desktop_icons_read',
    'expand_capability',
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


def _unwrap_files(files):
    return getattr(files, 'files', files)


def task_jobs(files, task_id):
    target = _unwrap_files(files)
    host = getattr(target, 'host_jobs', None)
    subs = getattr(target, 'subagents', None)
    data = (*(host.snapshot() if host else ()), *(subs.snapshot() if subs else ()))
    return [{key: record[key] for key in ('job_id', 'subagent_id', 'label', 'status', 'files', 'native_outputs')
             if key in record}
            for record in data if record.get('execution_task_id') == task_id]


def is_live_job_poll(name, args, result):
    if (name != 'long_task_status' or not isinstance(args, dict) or not args.get('job_id')
            or args.get('action', 'status') not in ('status', 'output') or not isinstance(result, str)):
        return False
    try:
        row = json.loads(result)
    except ValueError:
        return False
    return (isinstance(row, dict) and args['job_id'] in (row.get('job_id'), row.get('subagent_id'))
            and row.get('status') in ('running', 'stopping'))


def job_control(files, args, *, owner=False):
    target = _unwrap_files(files)
    host = getattr(target, 'host_jobs', None)
    subs = getattr(target, 'subagents', None)
    job_id = str(args.get('job_id', ''))
    if subs and job_id.startswith('sub-'):
        return subs.control({**args, 'action': args.get('action', 'status')}, owner=owner)
    if args.get('action') == 'list' and set(args) == {'action'} and owner:
        if host and subs:
            rows = [
                *({k: row.get(k) for k in ('job_id', 'status', 'cwd', 'started_at')} for row in host.snapshot()),
                *({k: row.get(k) for k in ('job_id', 'subagent_id', 'label', 'status', 'started_at')}
                  for row in subs.snapshot()),
            ]
            return json.dumps(rows, ensure_ascii=False), '成功', 'background jobs'
        if host:
            return host.control(args, owner=owner)
        if subs:
            return subs.control(args, owner=owner)
    if host and job_id.startswith('host-'):
        return host.control(args, owner=owner)
    job_id, action = args.get('job_id'), args.get('action', 'status')
    if set(args) - {'job_id', 'action'} or not isinstance(job_id, str) or action not in ('status', 'stop'):
        return 'Give a job_id and status or stop.', '被拒绝', 'job'
    return 'Unknown job.', '被拒绝', 'job'
