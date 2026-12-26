"""Single-lock input queue, multi-client composing state, batching, and steer claiming."""

from collections import OrderedDict, deque
from contextlib import contextmanager
from typing import NamedTuple
import threading
import time

TYPING_MAX_WAIT_SECONDS = 90.0
MAX_SUBMISSIONS = 1024


class SubmissionReceipt(NamedTuple):
    status: str
    message: str = ''


class ChatInput(str):
    def __new__(cls, text, media, complete=None, message_id=None, user_events=None, persisted=False, source=None):
        value = super().__new__(cls, text)
        value.media = media
        value.complete = complete or (lambda _: None)
        value.message_id = message_id
        value.user_events = user_events
        value.persisted = persisted
        value.source = source
        return value


class InputCoordinator:
    """Coordinate queued chat inputs, composing deadlines, voice transcription waits, and steer previews."""

    def __init__(self, *, clock=None, composing_timeout=None, is_stopping=None, is_user_stop=None, is_action=None, starting=False):
        self._clock = clock
        self._composing_timeout = None if composing_timeout is None else float(composing_timeout)
        self._is_stopping = is_stopping or (lambda: False)
        self._is_user_stop = is_user_stop or (lambda: False)
        self._is_action = is_action or (lambda item: hasattr(item, 'action') and not isinstance(item, str))
        self.cond = threading.Condition()
        self._queue = deque()
        self.composing_clients = {}
        self.composing_client_seqs = {}
        self.composing_owner = None
        self.transcribing_voice = False
        self.submission_pending = starting
        self.submissions = OrderedDict()

    @contextmanager
    def admission(self, request_id, digest):
        with self.cond:
            if request_id in self.submissions:
                status = 'duplicate' if self.submissions[request_id] == digest else 'conflict'
            elif self._is_stopping():
                status = 'stopped'
            elif self.submission_pending:
                status = 'busy'
            else:
                self.submission_pending, status = True, None
        try:
            yield status
        finally:
            if status is None:
                self.release_admission()

    def release_admission(self):
        with self.cond:
            self.submission_pending = False
            self.cond.notify_all()

    def remember_submission(self, request_id, digest):
        with self.cond:
            self.submissions[request_id] = digest
            if len(self.submissions) > MAX_SUBMISSIONS:
                self.submissions.popitem(last=False)

    def forget_submission(self, request_id):
        with self.cond:
            self.submissions.pop(request_id, None)

    def clock(self):
        return self._clock() if self._clock is not None else time.monotonic()

    @property
    def composing_timeout(self):
        return TYPING_MAX_WAIT_SECONDS if self._composing_timeout is None else self._composing_timeout

    @staticmethod
    def is_command(item):
        return isinstance(item, str) and item.lstrip().startswith('/')

    def is_action(self, item):
        return bool(self._is_action(item))

    def _is_barrier(self, item):
        return self.is_action(item) or self.is_command(item)

    def notify_all(self):
        with self.cond:
            self.cond.notify_all()

    def is_empty(self):
        with self.cond:
            return not self._queue

    def peek_head(self):
        with self.cond:
            return self._queue[0] if self._queue else None

    def has_action(self, action_name):
        with self.cond:
            return any(self.is_action(item) and getattr(item, 'action', None) == action_name for item in self._queue)

    def enqueue(self, item):
        with self.cond:
            source = getattr(item, 'source', None)
            if source in ('phone', 'desktop', 'voice_wake'):
                self.composing_owner = 'desktop' if source == 'voice_wake' else source
            self._queue.append(item)
            self.cond.notify_all()

    def take(self, timeout=0):
        with self.cond:
            if self.cond.wait_for(lambda: self._queue, timeout):
                return self._queue.popleft()

    def set_transcribing(self, active):
        with self.cond:
            self.transcribing_voice = bool(active)
            self.cond.notify_all()

    def prune_composing(self, current=None):
        now_t = self.clock() if current is None else current
        expired = [cid for cid, seen in self.composing_clients.items() if now_t - seen >= self.composing_timeout]
        for cid in expired:
            del self.composing_clients[cid]
        return bool(self.composing_clients)

    def set_composing(self, composing, client_id=None, seq=None, *, source=None, activity=True):
        with self.cond:
            if self._is_stopping():
                return False
            owner = source or 'local'
            key = (owner, str(client_id or 'default'))
            if seq is not None:
                prev = self.composing_client_seqs.get(key)
                if prev is not None and seq <= prev:
                    return True
                self.composing_client_seqs[key] = seq
            now_t = self.clock()
            if composing:
                self.composing_clients[key] = now_t
                if activity:
                    self.composing_owner = owner
            else:
                self.composing_clients.pop(key, None)
            self.prune_composing(now_t)
            self.cond.notify_all()
            return True

    def is_composing(self, *, include_queued=True):
        with self.cond:
            active = self.prune_composing() and self.composing_owner is not None and any(
                source == self.composing_owner for source, _ in self.composing_clients
            )
            return bool(active or self.transcribing_voice or self.submission_pending
                        or (include_queued and self._queue))

    def wait_for_complete_expression(self, *, interruptible=False):
        with self.cond:
            while not self._is_stopping():
                if interruptible and self._is_user_stop():
                    return False
                if not self.is_composing(include_queued=False):
                    return True
                self.cond.wait(0.1)
        return False

    def drain_batch(self, first):
        if self._is_barrier(first):
            return [first]
        rows = [first]
        with self.cond:
            while self._queue and not self._is_barrier(self._queue[0]):
                rows.append(self._queue.popleft())
        return rows

    def steer_pending(self):
        return not self.is_command(self.peek_head()) and self.is_composing()

    def preview_steer(self, *, assemble, is_input=None):
        with self.cond:
            if self.is_composing(include_queued=False):
                return None
            rows = []
            for item in self._queue:
                if self._is_barrier(item) or (is_input is not None and not is_input(item)):
                    break
                rows.append(item)
        if not rows:
            return None

        def consume():
            with self.cond:
                for _ in rows:
                    if self._queue:
                        self._queue.popleft()
                self.cond.notify_all()

        return assemble(rows, consume)

    def pop_steer_head(self):
        with self.cond:
            if not self._queue or self._is_barrier(self._queue[0]):
                return None
            return self._queue.popleft()
