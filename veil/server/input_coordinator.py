"""Single-lock input queue, multi-client composing state, batching, and steer claiming."""

import threading
import time
from collections import deque
from contextlib import contextmanager
from typing import NamedTuple

from veil.chat.processing import receipt_digest
from veil.chat.session import is_chat_command
from veil.core.agent_types import MESSAGE_ID_RE, external_chat_source

TYPING_MAX_WAIT_SECONDS = 90.0


class SubmissionReceipt(NamedTuple):
    status: str
    message: str = ''


class ChatInput(str):
    def __new__(cls, text, media, complete=None, message_id=None, user_events=None, persisted=False, source=None, after_media=None, reply_to=None):
        value = super().__new__(cls, text)
        value.stopped = False
        value.received_at = None
        value.after_media = after_media
        value.reply_to = reply_to
        value.media = media
        value.complete = complete or (lambda _: None)
        value.message_id = message_id
        value.user_events = user_events
        value.persisted = persisted
        value.source = source
        return value


class InputCoordinator:
    """Coordinate queued chat inputs, composing deadlines, voice transcription waits, and steer previews."""

    def __init__(self, *, clock=None, composing_timeout=None, is_stopping=None, is_user_stop=None, starting=False):
        self._clock = clock
        self._composing_timeout = None if composing_timeout is None else float(composing_timeout)
        self._is_stopping = is_stopping or (lambda: False)
        self._is_user_stop = is_user_stop or (lambda: False)
        self.cond = threading.Condition()
        self._queue = deque()
        self._batch = []
        self.composing_clients = {}
        self.composing_client_seqs = {}
        self.composing_owner = None
        self.transcribing_voice = False
        self._starting, self._admitting = starting, None
        self.submissions = {}
        self.retryable = {}
        self.stopped_ids = set()

    @property
    def submission_pending(self):
        return self._starting or self._admitting is not None

    @contextmanager
    def admission(self, item, digest):
        request_id = item.message_id
        with self.cond:
            if request_id in self.submissions:
                status = 'duplicate' if self.submissions[request_id] == digest else 'conflict'
            elif not external_chat_source(item.source) and not MESSAGE_ID_RE.fullmatch(request_id):
                status = 'request_id'
            elif request_id in self.retryable and self.retryable[request_id] != digest:
                status = 'conflict'
            elif self._is_stopping():
                status = 'stopped'
            elif self.submission_pending:
                status = 'busy'
            else:
                # Later files and the caption from one click inherit Stop, even if still in transit.
                item.stopped = item.after_media in self.stopped_ids
                self._admitting, status = item, None
        try:
            yield status
        finally:
            if status is None:
                self.release_admission()

    def accept(self, request_id, digest):
        self.retryable.pop(request_id, None)
        self.submissions[request_id] = digest

    def fail_submission(self, mid):
        if digest := self.submissions.pop(mid, None):
            self.retryable[mid] = digest
            return True
        return False

    def restore_receipts(self, settled, media_info):
        for row, state in settled:
            mid = row['message_id']
            media = row.get('media') or {}
            self.accept(mid, receipt_digest(row, media_info))
            if state == 'failed' and media.get('kind') != 'voice':
                self.fail_submission(mid)
            if row.get('stopped'):
                self.stopped_ids.add(mid)

    def release_admission(self):
        with self.cond:
            self._starting, self._admitting = False, None
            self.cond.notify_all()

    def clock(self):
        return self._clock() if self._clock is not None else time.monotonic()

    @staticmethod
    def is_barrier(item):
        return hasattr(item, 'action') or is_chat_command(item)

    def notify_all(self):
        with self.cond:
            self.cond.notify_all()

    def is_empty(self):
        with self.cond:
            return not self._queue

    def peek_head(self):
        with self.cond:
            return self._queue[0] if self._queue else None

    def queued_message_ids(self):
        with self.cond:
            return [item.message_id for item in self._queue if isinstance(item, ChatInput) and item.message_id]

    def has_action(self, action_name):
        with self.cond:
            return any(getattr(item, 'action', None) == action_name for item in self._queue)

    def enqueue(self, item):
        with self.cond:
            source = getattr(item, 'source', None)
            if source in ('phone', 'desktop', 'voice_wake'):
                self.composing_owner = 'desktop' if source == 'voice_wake' else source
            if isinstance(item, ChatInput) and item.stopped:
                self.stopped_ids.add(item.message_id)
            self._queue.append(item)
            self.cond.notify_all()

    def take(self, timeout=0, *, steer=False):
        with self.cond:
            if steer and (not self._queue or self.is_barrier(self._queue[0]) or self._queue[0].stopped):
                return None
            self._batch = []
            if self.cond.wait_for(lambda: self._queue, timeout):
                self._batch.append(self._queue.popleft())
                return self._batch[0]

    def set_transcribing(self, active):
        with self.cond:
            self.transcribing_voice = bool(active)
            self.cond.notify_all()

    def prune_composing(self, current=None):
        now_t = self.clock() if current is None else current
        timeout = TYPING_MAX_WAIT_SECONDS if self._composing_timeout is None else self._composing_timeout
        expired = [cid for cid, seen in self.composing_clients.items() if now_t - seen >= timeout]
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

    def stop_pending(self, active):
        """Include submissions being persisted, even before the first turn starts."""
        with self.cond:
            if not active and self._admitting is None:
                return []
            # Queued reply actions have no user content to preserve.
            self._queue = deque(item for item in self._queue if not hasattr(item, 'action'))
            pending = self._admitting
            rows = [item for item in (*self._batch, *self._queue, pending)
                    if isinstance(item, ChatInput) and not is_chat_command(item)]
            for item in rows:
                item.stopped = True
            if pending is not None:
                self.cond.wait_for(lambda: self._admitting is not pending)
            stopped = [item.message_id for item in rows if item.message_id in self.submissions]
            self.stopped_ids.update(stopped)
            return stopped

    def drain_batch(self, first):
        rows = [first]
        with self.cond:
            while self._queue and not self.is_barrier(self._queue[0]):
                if first.stopped != self._queue[0].stopped:
                    break
                rows.append(self._queue.popleft())
            self._batch = rows
        return rows

    def steer_pending(self):
        return not self.is_barrier(self.peek_head()) and self.is_composing()

    def preview_steer(self, *, assemble):
        with self.cond:
            if self.is_composing(include_queued=False):
                return None
            rows = []
            for item in self._queue:
                if self.is_barrier(item) or item.stopped:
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

        return assemble(rows, consume=consume)
