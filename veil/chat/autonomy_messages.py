"""Serialize autonomous bubbles, deferring them while the user is composing."""
from contextlib import nullcontext
from threading import Condition, RLock

from veil.chat.delivery import discard_message, save_message
from veil.chat.turn import turn_output
from veil.core.agent_types import ChatOutput, UserError
from veil.tools.tool_groups import origin_note

_YIELDED = 'Autonomous activity yielded before sending this message; nothing was sent.', '被拒绝', 'bubble_up'
_QUEUED = 'Message queued in memory; not saved or delivered yet.', '已暂缓', 'bubble_up'


class AutonomyOutbox:
    """One ordered queue across turns. The Hub condition protects claim and cancellation."""

    def __init__(self, chat):
        self.chat = chat
        self.pending = {}
        self.lock = RLock()
        self.committing = None

    def cancel(self):
        pending, self.pending = self.pending, {}
        for event, _ in pending.values():
            discard_message(self.chat, event)
        return bool(pending)

    def saved_calls(self, request_id):
        run_id = getattr(self.chat.bg, 'run_id', None)
        return {r.get('autonomy_tool_call_id') for r in self.chat.store.read_incremental(self.chat.path)
                if r.get('autonomy_run_id') == run_id and r.get('request_id') == request_id}

    def check(self, key, saved):
        bg = self.chat.bg
        if not bg or not all(isinstance(value, str) and value for value in key):
            return 'The current autonomous wake or tool-call identifier is missing; nothing was sent.', '被拒绝', 'bubble_up'
        with bg.message_lock or nullcontext():
            if bg.should_yield and bg.should_yield():
                self.chat.turn.autonomy_interrupted = True
                return _YIELDED
            if key in self.pending:
                return _QUEUED
        if key[2] in saved:
            self.chat.history, self.chat.rounds = self.chat.recent()
            return 'This message was already saved and will not be sent again.', '已存在', 'bubble_up'

    def save_or_hold(self, key, event):
        chat = self.chat
        bg = chat.bg
        event.update(autonomy_run_id=bg.run_id, autonomy_tool_call_id=key[2])
        if note := origin_note(chat.turn.tool_summaries):
            event['autonomy_origin'] = note
        output = bg.on_message or chat.output
        cond = bg.message_lock if isinstance(bg.message_lock, Condition) else None
        with bg.message_lock or nullcontext():
            # Preparing media may have allowed a user input to arrive.
            if bg.should_yield and bg.should_yield():
                chat.turn.autonomy_interrupted = True
                discard_message(chat, event)
                return _YIELDED
            if self.pending or (bg.composing_active and bg.composing_active()):
                self.pending[key] = event, output
                chat.turn.queued_message_ids.append(event['message_id'])
                return _QUEUED
            if cond is not None:
                self.committing = object()
        self._commit(event, output, cond, track=True)

    def _commit(self, event, output, cond, *, track):
        # Accept input during disk I/O, but let Stop wait for this exact write.
        try:
            save_message(self.chat, event, output, track=track)
        finally:
            if cond is not None:
                with cond:
                    self.committing = None
                    cond.notify_all()

    def flush(self, cond=None, can_deliver=None):
        with self.lock:
            while True:
                with cond or nullcontext():
                    if not self.pending or (can_deliver and not can_deliver()):
                        return
                    event, output = self.pending.pop(next(iter(self.pending)))
                    if cond is not None:
                        self.committing = object()
                try:
                    self._commit(event, output, cond, track=False)
                except (OSError, UserError):
                    turn_output(self.chat)(ChatOutput('一条自主消息未能确认送达，请在聊天记录里核对。',
                                                     request_id=event['request_id'], is_error=True))
