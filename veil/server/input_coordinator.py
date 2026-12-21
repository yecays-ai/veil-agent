"""Per-session input occupancy, multi-client composing state, queueing, batching, and steer claiming.

Owns input waiting and batch release decisions without holding Chat, Hub, models, budget, or memory.
"""
from __future__ import annotations

import queue
import threading
import time

TYPING_GRACE_SECONDS = 2.0
TYPING_MAX_WAIT_SECONDS = 90.0
TYPING_TOTAL_MAX_WAIT_SECONDS = 240.0


class InputCoordinator:
    """Single decision point for input occupancy, waiting, batching, and steer claiming."""

    def __init__(
        self,
        *,
        clock=None,
        wait_grace=None,
        composing_timeout=None,
        total_max_wait=None,
        is_stopping=None,
        is_user_stop=None,
        is_action=None,
    ):
        self._clock = clock
        self._wait_grace = None if wait_grace is None else float(wait_grace)
        self._composing_timeout = None if composing_timeout is None else float(composing_timeout)
        self._total_max_wait = None if total_max_wait is None else float(total_max_wait)
        self._is_stopping = is_stopping or (lambda: False)
        self._is_user_stop = is_user_stop or (lambda: False)
        self._is_action = is_action or (lambda item: hasattr(item, 'action') and not isinstance(item, str))
        self.cond = threading.Condition()
        self._inbox = queue.Queue()
        self.composing_clients = {}
        self.composing_client_seqs = {}
        self.transcribing_voice = False
        self.submission_pending = False

    def clock(self):
        return self._clock() if self._clock is not None else time.monotonic()

    @property
    def wait_grace(self):
        return TYPING_GRACE_SECONDS if self._wait_grace is None else self._wait_grace

    @property
    def composing_timeout(self):
        return TYPING_MAX_WAIT_SECONDS if self._composing_timeout is None else self._composing_timeout

    @property
    def total_max_wait(self):
        return TYPING_TOTAL_MAX_WAIT_SECONDS if self._total_max_wait is None else self._total_max_wait

    @staticmethod
    def is_command(item):
        return isinstance(item, str) and item.lstrip().startswith('/')

    def is_action(self, item):
        return bool(self._is_action(item))

    def notify_all(self):
        with self.cond:
            self.cond.notify_all()

    def is_empty(self):
        return self._inbox.empty()

    def pending_count(self):
        return self._inbox.qsize()

    def peek_head(self):
        with self._inbox.mutex:
            return self._inbox.queue[0] if self._inbox.queue else None

    def has_action(self, action_name):
        with self._inbox.mutex:
            return any(self.is_action(i) and getattr(i, 'action', None) == action_name for i in self._inbox.queue)

    def enqueue(self, item):
        with self.cond:
            self._inbox.put(item)
            self.cond.notify_all()

    def requeue_front(self, items):
        """Return unclaimed items to the front of the queue in original order without losing or duplicating them."""
        if not items:
            return
        with self._inbox.not_empty:
            for item in reversed(items):
                self._inbox.queue.appendleft(item)
            self._inbox.not_empty.notify_all()
        with self.cond:
            self.cond.notify_all()

    def get_nowait(self):
        return self._inbox.get_nowait()

    def get(self, timeout=None):
        return self._inbox.get(timeout=timeout)

    def set_transcribing(self, active):
        with self.cond:
            self.transcribing_voice = bool(active)
            self.cond.notify_all()

    def prune_composing(self, current=None):
        current = self.clock() if current is None else current
        expired = [k for k, seen_at in self.composing_clients.items() if current - seen_at >= self.composing_timeout]
        for cid in expired:
            del self.composing_clients[cid]
        return bool(self.composing_clients)

    def set_composing(self, composing, client_id=None, seq=None):
        """Track per-client composing presence with monotonic sequence guard."""
        with self.cond:
            if self._is_stopping():
                return False
            key = str(client_id or 'default')
            if seq is not None:
                previous = self.composing_client_seqs.get(key)
                if previous is not None and seq <= previous:
                    return True
                self.composing_client_seqs[key] = seq
            now_t = self.clock()
            if composing:
                self.composing_clients[key] = now_t
            else:
                self.composing_clients.pop(key, None)
            self.prune_composing(now_t)
            self.cond.notify_all()
            return True

    def is_composing(self, *, include_queued=True):
        with self.cond:
            return bool(
                self.prune_composing()
                or self.transcribing_voice
                or self.submission_pending
                or (include_queued and not self._inbox.empty())
            )

    def wait_for_complete_expression(self, *, interruptible=False):
        started = arrived = self.clock()
        queued = None
        with self.cond:
            while not self._is_stopping():
                if interruptible and self._is_user_stop():
                    return
                current = self.clock()
                with self._inbox.mutex:
                    if len(self._inbox.queue) != queued:
                        queued, arrived = len(self._inbox.queue), current
                    head = self._inbox.queue[0] if self._inbox.queue else None
                if self.is_action(head) or (head is not None and self.is_command(head)):
                    return
                if (
                    current - arrived >= self.wait_grace
                    and not self.prune_composing(current)
                    and not self.transcribing_voice
                ):
                    return
                if current - started >= self.total_max_wait:
                    self.composing_clients.clear()
                    return
                self.cond.wait(0.1)

    def drain_batch(self, first):
        """Drain contiguous user messages following `first`, stopping before any action or slash command."""
        if self.is_action(first):
            return [first]
        rows = [first]
        while not self.is_command(first):
            with self._inbox.mutex:
                if (
                    not self._inbox.queue
                    or self.is_action(self._inbox.queue[0])
                    or self.is_command(self._inbox.queue[0])
                ):
                    break
                item = self._inbox.queue.popleft()
                self._inbox.not_full.notify()
            rows.append(item)
        return rows

    def steer_pending(self):
        first = self.peek_head()
        return not self.is_command(first) and self.is_composing()

    def preview_steer(self, *, assemble, is_input=None):
        """Preview contiguous queued inputs without removing them until `consume()` runs."""
        if self.is_composing(include_queued=False):
            return None
        with self._inbox.mutex:
            queued = tuple(self._inbox.queue)
        rows = []
        for item in queued:
            if self.is_action(item) or self.is_command(item) or (is_input is not None and not is_input(item)):
                break
            rows.append(item)
        if not rows:
            return None

        def consume():
            with self._inbox.not_full:
                for _ in rows:
                    self._inbox.queue.popleft()
                self._inbox.not_full.notify_all()

        return assemble(rows, consume)

    def claim_steer(self, *, wait=True, assemble_batch, assemble_preview, wait_fn=None, is_input=None):
        first = self.peek_head()
        if self.is_action(first) or self.is_command(first):
            return None
        if not wait:
            return self.preview_steer(assemble=assemble_preview, is_input=is_input)
        if self.is_composing():
            (wait_fn or self.wait_for_complete_expression)(interruptible=True)
            if self._is_user_stop():
                return None
        with self._inbox.mutex:
            if (
                not self._inbox.queue
                or self.is_action(self._inbox.queue[0])
                or self.is_command(self._inbox.queue[0])
            ):
                return None
            first = self._inbox.queue.popleft()
            self._inbox.not_full.notify()
        return assemble_batch(first)
