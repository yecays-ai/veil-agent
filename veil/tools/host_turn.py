"""Who is acting for whom: the owner request, execution task and sub-agent bound to the current call."""
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

SUBAGENT_RESULT_BYTES = 12000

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
        if self.owner_host_turn:
            chat.active_host_work = work
        try:
            with host_work_scope(work if self.owner_host_turn else None):
                yield
        finally:
            if self.owner_host_turn:
                chat.active_host_work = None
            self.owner_host_turn = self.host_work_followup = False

    def host_access(self):
        if not self.owner_host_turn:
            return False
        return True if not self.host_work_followup else bool((w := current_host_work()) and w.valid(self.character_id))

    def owner_job_controls(self):
        return self.host_access() and not self.host_work_followup
