"""One request's state and the background scope that selects its output and approval channels."""
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from typing import Any, Callable, Literal


@dataclass
class TurnState:
    """Per-turn temporary state and delivery outcome; created fresh on every send()."""
    request_id: str = ''
    autonomy: bool = False
    dream: bool = False
    dream_pending: dict = field(default_factory=dict)
    force_reply: bool = False
    followup: dict | None = None
    reply_later_batch: str | None = None
    regeneration_parent_message_id: str | None = None
    regeneration_replaced_ids: frozenset = frozenset()
    input_message_ids: tuple = ()
    processing_batch: str | None = None
    read_message_id: str | None = None
    reply_route: Any = None
    reply_origin: str | None = None
    goal_id: str | None = None
    calendar_ref: str | None = None
    reply_current: Callable[[], bool] | None = None
    persisted: bool = False
    delivery_rejected: bool = False
    ending: Literal["bubble", "silent"] | None = None
    new_followups: dict[str, None] = field(default_factory=dict)  # Saved IDs in the current input.
    renewed_followup_id: str | None = None  # The current due reminder's successor, across supplements.
    sent_before_input: int = 0
    sent_messages: list = field(default_factory=list)
    pending_bubbles: list = field(default_factory=list)
    interaction_reply_ids: set = field(default_factory=set)

    heart_enabled: bool = False
    projected_heart: str | None = None
    thought_sources: Any = None
    created_idea: bool = False
    private_note: dict | None = None
    recorded_heart: str | None = None

    memory_kinds: dict = field(default_factory=dict)
    ledger_seen: dict = field(default_factory=dict)
    life_revisions: dict = field(default_factory=dict)
    captures: dict = field(default_factory=dict)
    actual_model: Any = None
    model_received_input: bool = False
    next_reservation: str | None = None
    transient_image_rejected: bool = False
    omit_chat_decoration: bool = False

    expanded_groups: set = field(default_factory=set)
    tool_summaries: list = field(default_factory=list)
    tool_stop_reason: str = ''
    autonomy_interrupted: bool = False
    autonomy_limit: Literal["cost", "steps"] | None = None
    autonomy_budget_reason: str | None = None
    execution_task_id: str = ''

    @property
    def closing_wake(self):
        return self.autonomy and self.autonomy_limit == 'steps'

    @property
    def turn_done(self):
        return self.ending is not None

    @property
    def steered_message_ids(self):
        return self.input_message_ids if self.autonomy else ()

    @property
    def has_private_update(self):
        return self.created_idea or self.private_note is not None or self.recorded_heart is not None

    @property
    def heart_note(self):
        return self.private_note['heart_note'] if self.private_note else None

    @property
    def delivered(self):
        return bool(self.sent_messages)

    def heart_fields(self):
        if self.private_note is None or self.recorded_heart == self.heart_note:
            return {}
        return {'heart_note': self.heart_note, 'heart_note_time': self.private_note['time']}

    @property
    def memory_refs(self):
        return list(self.memory_kinds)

    def reply_event(self, content, request_id):
        event = {'role': 'assistant', 'content': content, 'request_id': request_id, 'origin': 'reply',
                 'message_id': uuid.uuid4().hex, 'memory_refs': self.memory_refs}
        if self.calendar_ref:
            event['calendar_ref'] = self.calendar_ref
        kinds = {ref: kind for ref, kind in self.memory_kinds.items() if isinstance(kind, str)}
        if kinds:
            event['memory_ref_kinds'] = kinds
        if self.regeneration_parent_message_id:
            event['regeneration_parent_message_id'] = self.regeneration_parent_message_id
        if ids := self.input_message_ids:
            event['input_message_ids'] = list(ids)
        return event

    def _matches(self, request_id):
        return not (request_id and self.request_id and request_id != self.request_id)

    def record_memory_receipt(self, request_id, received):
        if not request_id or not self._matches(request_id) or not isinstance(received, dict):
            return False
        self.memory_kinds = dict(received)
        return True

    @property
    def bubbles_since_input(self):
        return [row['content'] for row in self.sent_messages[self.sent_before_input:] if not row.get('recalled')]

    @property
    def sent_since_input(self):
        return len(self.sent_messages) > self.sent_before_input

    def begin_supplement(self):
        self.new_followups.clear()
        self.sent_before_input = len(self.sent_messages)
        self.delivery_rejected = False
        self.ending = None
        self.interaction_reply_ids.clear()

    @property
    def allows_empty_reply(self):
        if self.autonomy:
            return bool(self.has_private_update or self.delivery_rejected or self.autonomy_interrupted
                        or self.tool_summaries or self.tool_stop_reason or self.autonomy_limit)
        # Reacting to an older message can end this step without marking the new input read.
        return self.sent_since_input or (not self.force_reply and bool(
            self.ending == 'silent' or self.interaction_reply_ids))

    @property
    def answered(self):
        return self.sent_since_input or not self.interaction_reply_ids.isdisjoint(self.input_message_ids)

    def resolve_outcome(self, *, stopped=False, failed=False):
        latest = self.input_message_ids[-1] if self.input_message_ids else None
        if self.answered:
            return 'replied', latest, ''
        if self.ending == 'silent' and self.new_followups:
            return 'reply_later', None, ''
        if self.delivery_rejected:
            return 'failed', None, '消息被对方拒收。'
        if self.ending == 'silent':
            return 'silent', None if stopped else latest, ''
        if self.reply_later_batch and not self.autonomy:
            return 'failed', None, '定时回复没有生成消息。'
        return ('failed' if stopped or failed else 'silent'), None, ''


@dataclass
class BackgroundContext:
    run_id: Any = None
    on_message: Any = None
    output: Any = None
    approval: Any = None
    message_lock: Any = None
    composing_active: Any = None
    should_yield: Any = None
    glance_steps: Any = None
    run_budget: Any = None
    wake_reason: str | list | dict | None = None
    goal_id: str | None = None
    # None outside a write, empty string for a write without an explicit task.
    write_goal: str | None = None
    turn: Any = None
    stopped: bool = False

    @property
    def effective_goal(self):
        return self.write_goal or self.goal_id

    @property
    def wake_source(self):
        return self.wake_reason.get('source') if isinstance(self.wake_reason, dict) else None

    @property
    def is_glance(self):
        return self.glance_steps is not None


def _bg_attr(chat, attr, autonomy):
    is_bg = chat.turn.autonomy if autonomy is None else bool(autonomy)
    if is_bg and (override := getattr(getattr(chat, 'bg', None), attr, None)) is not None:
        return override
    return getattr(chat, attr)


def activity_status(chat):
    activity = chat.bg is not None or chat.activity_enabled()
    glance = chat.glance_enabled() if callable(getattr(chat, 'glance_enabled', None)) else False
    return (f'Autonomous activity: {"enabled" if activity else "paused or unavailable"}. '
            f'Glance: {"enabled" if glance else "paused or unavailable"}.')


def turn_output(chat, autonomy=None):
    return _bg_attr(chat, 'output', autonomy)


def turn_approval(chat, autonomy=None):
    return _bg_attr(chat, 'approval', autonomy)


@contextmanager
def background_turn(chat, run_id, *, background_state=None, message_lock=None, composing_active=None,
                    should_yield=None, approval=None, on_message=None, output=None, glance_steps=None, run_budget=None):
    prev = chat.bg
    if output is None and approval is not None:
        output = lambda *_: None

    def pick(value, name):
        return value if value is not None else getattr(prev, name, None)

    bg = BackgroundContext(
        run_id=run_id, on_message=chat.output if on_message is None else on_message, output=pick(output, 'output'),
        approval=pick(approval, 'approval'), message_lock=pick(message_lock, 'message_lock'),
        composing_active=pick(composing_active, 'composing_active'), should_yield=pick(should_yield, 'should_yield'),
        glance_steps=glance_steps, run_budget=run_budget)
    billing = chat.budget.glancing if bg.is_glance else chat.budget.autonomous
    scope = background_state.scope() if background_state is not None else nullcontext()
    chat.bg = bg
    try:
        with scope, billing(chat.cfg.id, wake_id=run_id):
            yield bg
    finally:
        chat.bg = prev
