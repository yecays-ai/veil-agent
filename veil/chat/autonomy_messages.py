"""Serialize autonomous bubbles, deferring them while the user is composing."""
from contextlib import contextmanager, nullcontext
from threading import Condition, RLock

from veil.chat.delivery import discard_message, save_message
from veil.chat.message_actions import is_private_note_reply
from veil.chat.turn import turn_output
from veil.core.agent_types import ChatOutput, UserError
from veil.tools.recorded_tools import recorded_tool_name

_YIELDED = 'Autonomous activity yielded before sending this message; nothing was sent.', '被拒绝', 'bubble_up'
_QUEUED = 'Message queued in memory; not saved or delivered yet.', '已暂缓', 'bubble_up'


def origin_note(tool_summaries):
    names = dict.fromkeys(recorded_tool_name(row) for row in tool_summaries if row.get('state') == '成功')
    return ', '.join(n for n in names if n and n not in ('bubble_up', 'expand_capability'))[:240]


class AutonomyOutbox:
    """One ordered queue across turns. The Hub condition protects claim and cancellation."""

    def __init__(self, chat):
        self.chat = chat
        self._pending = {}
        self._lock = RLock()
        self._committing = None

    def cancel(self, cond=None, *, reply_only=False):
        """Hub holds its condition here. Stop must not take the writer lock."""
        writing = self._committing
        if reply_only and writing is None:
            return False
        pending, self._pending = self._pending, {}
        for event, _ in pending.values():
            discard_message(self.chat, event)
        if writing is not None and cond is not None:
            cond.wait_for(lambda: self._committing is not writing)
        return bool(pending or writing)

    def attach_note(self, request_id, note):
        # If a flush already claimed the bubble, let the caller update the durable row.
        with self._lock:
            for row, _ in reversed(self._pending.values()):
                if row.get('request_id') == request_id and is_private_note_reply(self.chat, row):
                    row['heart_followup'] = note
                    return True
        return False

    @contextmanager
    def batch(self, request_id, call_id, messages):
        """Reserve the unsent pieces under one lock before preparing any media."""
        with self._lock:
            yield self._unsent(request_id, call_id, messages)

    def _unsent(self, request_id, call_id, messages):
        chat = self.chat
        bg = chat.bg
        run = getattr(bg, 'run_id', None)
        if not all(isinstance(v, str) and v for v in (run, request_id, call_id)):
            return [], ('The current autonomous wake or tool-call identifier is missing; nothing was sent.',
                        '被拒绝', 'bubble_up')
        saved = {r.get('autonomy_tool_call_id') for r in chat.store.read_incremental(chat.path)
                 if r.get('autonomy_run_id') == run and r.get('request_id') == request_id}
        unsent = []
        waiting = False
        with bg.message_lock or nullcontext():
            if bg.should_yield and bg.should_yield():
                chat.turn.autonomy_interrupted = True
                return [], _YIELDED
            for piece, suffix in messages:
                key = run, request_id, call_id + suffix
                if key in self._pending:
                    waiting = True
                elif key[2] not in saved:
                    unsent.append((piece, key))
        if unsent:
            return unsent, None
        if waiting:
            return [], _QUEUED
        chat.history, chat.rounds = chat.recent()
        return [], ('This message was already saved and will not be sent again.', '已存在', 'bubble_up')

    def submit(self, key, event, queued):
        chat = self.chat
        bg = chat.bg
        event.update(autonomy_run_id=key[0], autonomy_tool_call_id=key[2])
        if note := origin_note(chat.turn.tool_summaries):
            event['autonomy_origin'] = note
        output = bg.on_message or chat.output
        cond = bg.message_lock if isinstance(bg.message_lock, Condition) else None
        with bg.message_lock or nullcontext():
            # Input can arrive while voice or attachments are being prepared.
            if bg.should_yield and bg.should_yield():
                chat.turn.autonomy_interrupted = True
                discard_message(chat, event)
                return _YIELDED
            if self._pending or (bg.composing_active and bg.composing_active()):
                self._pending[key] = event, output
                if queued is not None:
                    queued.append(event['message_id'])
                return _QUEUED
            if cond is not None:
                self._committing = object()
        self._commit(event, output, cond, track=True)

    def _commit(self, event, output, cond, *, track):
        # Accept input during disk I/O, but let Stop wait for this exact write.
        try:
            save_message(self.chat, event, output, track=track)
        finally:
            if cond is not None:
                with cond:
                    self._committing = None
                    cond.notify_all()

    def flush(self, cond=None, can_deliver=None):
        with self._lock:
            while True:
                with cond or nullcontext():
                    if not self._pending or (can_deliver and not can_deliver()):
                        return
                    event, output = self._pending.pop(next(iter(self._pending)))
                    if cond is not None:
                        self._committing = object()
                try:
                    self._commit(event, output, cond, track=False)
                except (OSError, UserError):
                    turn_output(self.chat)(ChatOutput('一条自主消息未能确认送达，请在聊天记录里核对。',
                                                     request_id=event['request_id'], is_error=True))
