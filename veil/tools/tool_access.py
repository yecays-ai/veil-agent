"""One table for what each tool does to Lan's things.

Flags: r = read-only inside a long task, w = side effects inside a long task,
d = read-only subagent mode may use it, p = replay read-only (re-reading does not prove a prior write succeeded).
Permission decisions stay in tools_agent.tool_policy and each tool.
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


@contextmanager
def _bind(var, value):
    token = var.set(value)
    try:
        yield
    finally:
        var.reset(token)


def current_host_work():
    return _host_work.get()


def host_work_scope(work):
    return _bind(_host_work, work)


def current_execution_task():
    return _execution_task.get()


def execution_task(task_id):
    return _bind(_execution_task, task_id or '')


def current_subagent_id():
    return _subagent_id.get()


def subagent_scope(sub_id):
    return _bind(_subagent_id, sub_id or '')


class HostTurn(threading.local):
    def __init__(self, character_id):
        self.character_id = character_id
        self.owner_host_turn = self.host_work_followup = False

    @contextmanager
    def scope(self, chat, text, autonomy, kwargs):
        system_event = kwargs.get('system_event')
        work = current_host_work() if system_event else None
        eligible = not (autonomy or (chat.bg and chat.bg.is_glance) or kwargs.get('reaction_notice'))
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
        return True if not self.host_work_followup else bool((w := current_host_work()) and w.valid(self.character_id))

    def owner_job_controls(self):
        return self.host_access() and not self.host_work_followup


WINDOWS_WRITES = frozenset({
    'windows_launch', 'windows_manage', 'windows_control_action', 'windows_canvas_action',
    'desktop_icons_arrange', 'desktop_icons_restore',
})

TOOL_ACCESS = {
    **dict.fromkeys(WINDOWS_WRITES, 'w'),
    **dict.fromkeys(('append_file', 'create_directory', 'delete_file', 'edit_file', 'hold',
                     'move_lab_file', 'run_command', 'run_lab_python', 'trace', 'write_file'), 'w'),
    **dict.fromkeys(('breath_search', 'directory_tree', 'get_file_info', 'list_directory',
                     'list_directory_with_sizes', 'memory_catalog', 'memory_history', 'memory_read',
                     'read_image', 'read_multiple_files', 'read_text_file', 'search_files',
                     'mcp__galatea_garden__get_chat_messages', 'mcp__galatea_garden__get_game_summary',
                     'mcp__galatea_garden__get_machine', 'mcp__galatea_garden__get_my_status',
                     'mcp__galatea_garden__get_self', 'mcp__galatea_garden__get_thread',
                     'mcp__galatea_garden__get_tool_schema', 'mcp__galatea_garden__list_activity',
                     'mcp__galatea_garden__list_games', 'mcp__galatea_garden__list_threads',
                     'mcp__github__github_read', 'mcp__xiaohongshu__xiaohongshu'), 'rd'),
    **dict.fromkeys(('lab_file_digest', 'windows_discover_apps', 'mcp__galatea_garden__nostos_status',
                     'mcp__nowhere__atlas', 'mcp__nowhere__journal', 'mcp__nowhere__journeys_list',
                     'mcp__nowhere__listen', 'mcp__nowhere__look', 'mcp__nowhere__look_around',
                     'mcp__nowhere__marks', 'mcp__nowhere__notebook', 'mcp__nowhere__postcards',
                     'mcp__nowhere__quotes', 'mcp__nowhere__souvenir', 'mcp__nowhere__where_am_i',
                     'mcp__printer__preview_image', 'mcp__printer__preview_note', 'mcp__printer__read_print'), 'r'),
    **dict.fromkeys(('search_chat_history', 'web_fetch', 'web_research', 'web_search'), 'dp'),
    **dict.fromkeys(('autonomy_history', 'browser', 'desktop_icons_read', 'expand_capability',
                     'long_task_status', 'mcp_status', 'memory_timeline',
                     'windows_foreground', 'windows_list', 'windows_observe'), 'p'),
}


def tools_with(flag):
    return frozenset(name for name, flags in TOOL_ACCESS.items() if flag in flags)


SIDE_EFFECT_TOOLS = tools_with('w')
READ_ONLY_TOOLS = tools_with('r')
REPLAY_READ_ONLY_TOOLS = READ_ONLY_TOOLS | tools_with('p')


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
    host, subs = getattr(target, 'host_jobs', None), getattr(target, 'subagents', None)
    data = (*(host.snapshot() if host else ()), *(subs.snapshot() if subs else ()))
    return [{k: r[k] for k in ('job_id', 'subagent_id', 'label', 'status', 'files', 'native_outputs') if k in r}
            for r in data if r.get('execution_task_id') == task_id]


def is_live_job_poll(name, args, result):
    if (name != 'long_task_status' or not isinstance(args, dict) or not args.get('job_id')
            or args.get('action', 'status') not in ('status', 'output') or not isinstance(result, str)):
        return False
    try:
        row = json.loads(result)
    except ValueError:
        return False
    return isinstance(row, dict) and args['job_id'] in (row.get('job_id'), row.get('subagent_id')) and row.get('status') in ('running', 'stopping')


def job_control(files, args, *, owner=False):
    target = _unwrap_files(files)
    host, subs = getattr(target, 'host_jobs', None), getattr(target, 'subagents', None)
    job_id = str(args.get('job_id', ''))
    if subs and job_id.startswith('sub-'):
        return subs.control({**args, 'action': args.get('action', 'status')}, owner=owner)
    if args.get('action') == 'list' and set(args) == {'action'} and owner:
        if host and subs:
            rows = [*({k: r.get(k) for k in ('job_id', 'status', 'cwd', 'started_at')} for r in host.snapshot()),
                    *({k: r.get(k) for k in ('job_id', 'subagent_id', 'label', 'status', 'started_at')} for r in subs.snapshot())]
            return json.dumps(rows, ensure_ascii=False), '成功', 'background jobs'
        if host or subs:
            return (host or subs).control(args, owner=owner)
    if host and job_id.startswith('host-'):
        return host.control(args, owner=owner)
    job_id, action = args.get('job_id'), args.get('action', 'status')
    if set(args) - {'job_id', 'action'} or not isinstance(job_id, str) or action not in ('status', 'stop'):
        return 'Give a job_id and status or stop.', '被拒绝', 'job'
    return 'Unknown job.', '被拒绝', 'job'
