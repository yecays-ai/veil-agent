"""Publish messages and cards, track per-turn delivery state, and own the message-processing ledger."""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
import json
import re
import signal
from threading import Condition, RLock, current_thread, main_thread
from typing import Any
import uuid

from veil.brain.recent_experiences import record_experience
from veil.chat import interactions as chat_interactions, stickers as sticker_module
from veil.core.agent_types import (
    BudgetExceeded, ChatOutput, EmptyReplyError, RequestFailed, SavedBubble, UserError,
    external_chat_source, identity_fields, identity_text, now, semantic_role, user_name,
)
from veil.core.facts import decode_tool_arguments
from veil.life import wallet
from veil.life.virtual_cards import (
    MESSAGE_ID_RE, VirtualCardError, build_card, can_apply, card_context, card_text,
    client_action_id as normalize_client, event_payload, event_text, next_status,
)

PROCESSING_STATES = frozenset({'pending', 'replied', 'reply_later', 'silent', 'failed'})
_STICKER_RE = re.compile(r'^\[(?:表情包：|贴纸 )[^\]]+\]$')
_HEART_RE = re.compile(
    r'<heart\b(?:(?P<clear>\s*/>(?:[^<]*?</heart\s*>)?)|(?:(?P<opening>\s*>)|[^>]*>)'
    r'(?P<body>.*?)(?:(?P<end></heart\s*>)|\Z)|[^>]*\Z)|</heart\s*>', re.I | re.S)


def split_bubbles(text):
    """Split replies at authored line breaks, keeping fenced code and consecutive quotes together."""
    if not isinstance(text, str):
        return [text]
    bubbles, block, fence = [], [], None
    flush = lambda: (bubbles.append('\n'.join(block)), block.clear()) if block else None
    for raw in text.splitlines():
        line = raw.rstrip()
        s = line.strip()
        if fence is not None:
            block.append(line)
            if s.startswith(fence):
                flush()
                fence = None
        elif s.startswith(('```', '~~~')):
            flush()
            fence, block = s[:3], [line]
        elif s.startswith('>'):
            block.append(s)
        else:
            flush()
            if s:
                bubbles.append(s)
    flush()
    return bubbles if len(bubbles) >= 2 else [text]


def _pop_card(args):
    kind = 'transfer' if 'transfer' in args else 'gift'
    return build_card(kind, args.pop(kind), 'assistant')


def bubble_effect(args, tools):
    body = args.copy()
    if 'text' in body:
        body['text'] = separate_heart(None, body['text'])
    body.pop('done', None)
    if body.get('voice') is False:
        del body['voice']
    try:
        card = _pop_card(body) if 'transfer' in body or 'gift' in body else None
    except VirtualCardError:
        return args
    sticker = body.pop('sticker', None)
    parts = _bubble_parts(body, tools)
    if len(parts) > 1:
        body['text'] = parts
    if card:
        body[card['type']] = card
    if sticker is not None:
        body['sticker'] = sticker
    return body


def _bubble_parts(args, tools):
    if (tools or {}).get('split_bubbles', True) and not args.get('voice') and args.keys() <= {'text', 'done', 'voice'}:
        return split_bubbles(args.get('text'))
    return []


def _filter_delivered_restatement(content, sent_messages):
    if not isinstance(content, str) or not (stripped := content.strip()):
        return ''
    delivered = {s.strip() for s in sent_messages if isinstance(s, str) and s.strip() and not _STICKER_RE.fullmatch(s.strip())}
    if stripped in delivered:
        return ''
    parts = [p.strip() for p in re.split(r'\r?\n\s*\r?\n+', stripped) if p.strip()]
    return '' if parts and all(p in delivered for p in parts) else content


def join_reply_continuation(previous, continuation):
    if not previous or not continuation:
        return previous + continuation
    for k in range(min(len(previous), len(continuation)), 0, -1):
        if previous.endswith(continuation[:k]):
            return previous + continuation[k:]
    return previous + continuation


@dataclass
class TurnState:
    """Per-turn temporary state and delivery outcome; created fresh on every send()."""
    autonomy: bool = False
    force_reply: bool = False
    reply_later_batch: Any = None
    regeneration_parent_message_id: Any = None
    regeneration_replaced_ids: frozenset = frozenset()
    input_message_ids: tuple = ()
    processing_batch: str | None = None
    reply_route: Any = None
    reply_origin: Any = None
    persisted: bool = False
    reply_displayed: bool = False
    delivery_rejected: bool = False
    autonomy_reply_delivered: bool = False
    turn_done: bool = False
    message_turn_done: bool = False
    reply_later_called: bool = False
    silent_chosen: bool = False
    sent_messages: list = field(default_factory=list)
    sent_message_ids: list = field(default_factory=list)
    reply_bubbles: list = field(default_factory=list)
    reply_message_id: Any = None
    interaction_reply_ids: set = field(default_factory=set)
    heart_enabled: bool = False
    heart_repeated: bool = False
    projected_heart: Any = None
    thought_sources: Any = None
    heart_note: Any = None
    heart_note_time: Any = None
    delivered_heart: Any = None
    recall_request_id: str = ''
    memory_refs: list = field(default_factory=list)
    memory_kinds: dict = field(default_factory=dict)
    captures: dict = field(default_factory=dict)
    actual_model: Any = None
    next_reservation: str | None = None
    transient_image_rejected: bool = False
    tool_summaries: list = field(default_factory=list)
    queued_message_ids: list = field(default_factory=list)
    tool_stop_reason: str = ''
    autonomy_interrupted: bool = False
    autonomy_step_limited: bool = False
    autonomy_cost_limited: bool = False
    autonomy_budget_limited: bool = False
    autonomy_budget_reason: str = ''
    trace_request_id: Any = None
    execution_task_id: str = ''
    trace_started: Any = None
    steered_message_ids: tuple = ()
    steered_sent_count: int = 0

    @property
    def has_private_update(self):
        return self.heart_note is not None or self.heart_repeated

    @property
    def delivered(self):
        return bool(self.sent_messages or (self.autonomy and self.autonomy_reply_delivered))

    def heart_fields(self):
        if self.heart_note is None or self.delivered_heart == self.heart_note:
            return {}
        return {'heart_note': self.heart_note, 'heart_note_time': self.heart_note_time}

    def memory_ref_fields(self):
        refs = list(self.memory_refs or [])
        labelled = {k: self.memory_kinds[k] for k in refs if isinstance(self.memory_kinds.get(k), str)}
        return {'memory_refs': refs, **({'memory_ref_kinds': labelled} if labelled else {})}

    def _matches(self, request_id):
        return not (request_id and self.recall_request_id and request_id != self.recall_request_id)

    def record_memory_receipt(self, request_id, received):
        if not request_id or not self._matches(request_id) or not isinstance(received, dict):
            return False
        self.memory_refs, self.memory_kinds = list(received), dict(received)
        return True

    def record_stop_reason(self, request_id, reason):
        if not self._matches(request_id):
            return False
        self.tool_stop_reason = str(reason or '')
        return True

    @property
    def sent_since_input(self):
        return len(self.sent_messages) > self.steered_sent_count

    def answered(self, ids):
        return self.sent_since_input or bool(self.interaction_reply_ids.intersection(ids))

    def resolve_outcome(self, *, stopped=False, require_delivery=False):
        message_ids = self.input_message_ids
        delivered = self.answered(message_ids)
        if self.delivery_rejected and not delivered and not self.reply_later_called:
            return 'failed', None, '消息被对方拒收。'
        state = ('replied' if delivered else 'reply_later' if self.reply_later_called
                 else 'silent' if self.silent_chosen or not require_delivery else 'failed')
        read = state == 'replied' or (state == 'silent' and self.silent_chosen and not stopped)
        return state, (message_ids[-1] if read and message_ids else None), ('定时回复没有生成消息。' if state == 'failed' else '')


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
    turn: Any = None
    stopped: bool = False

    @property
    def is_glance(self):
        return self.glance_steps is not None


def _bg_attr(chat, attr, autonomy):
    is_bg = chat.turn.autonomy if autonomy is None else bool(autonomy)
    bg = getattr(chat, 'bg', None)
    return getattr(bg, attr) if is_bg and bg is not None and getattr(bg, attr, None) is not None else getattr(chat, attr)


def turn_output(chat, autonomy=None):
    return _bg_attr(chat, 'output', autonomy)


def turn_approval(chat, autonomy=None):
    return _bg_attr(chat, 'approval', autonomy)


@contextmanager
def saving():
    if current_thread() is not main_thread():
        yield
        return
    interrupted = []
    prev = signal.signal(signal.SIGINT, lambda *_: interrupted.append(True))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, prev)
    if interrupted:
        raise KeyboardInterrupt


@contextmanager
def background_turn(chat, run_id, *, background_state=None, message_lock=None, composing_active=None,
                    should_yield=None, approval=None, on_message=None, output=None, glance_steps=None, run_budget=None):
    prev, muted = chat.bg, (lambda *_: None) if output is None and approval is not None else output
    pick = lambda v, k: v if v is not None else getattr(prev, k, None)
    bg = BackgroundContext(
        run_id=run_id, on_message=chat.output if on_message is None else on_message, output=pick(muted, 'output'),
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


def record_processing(chat, batch_id, state, *, message_ids=None, request_id=None, reason='', read_message_id=None, receipt_message_id=None):
    if state not in PROCESSING_STATES:
        raise ValueError(f'invalid processing state: {state!r}')
    record = {'batch_id': batch_id, 'state': state, 'at': now(),
              **({'message_ids': list(message_ids)} if message_ids is not None else {}),
              **({'request_id': request_id} if request_id is not None else {}),
              **({'reason': str(reason)[:500]} if reason else {}),
              **({'read_message_id': read_message_id} if read_message_id else {})}
    chat.store.append(f'{chat.cfg.id}/{chat_interactions.PROCESSING_LOG}', record)
    if state == 'pending' and receipt_message_id:
        publish_message_receipt(chat, 'message_processing', receipt_message_id)
    elif read_message_id:
        publish_message_receipt(chat, 'message_read', read_message_id)
    return record


def finish_processing(chat, *, failure='', request_id=None):
    turn = chat.turn
    if not turn.processing_batch:
        return
    stopped = chat.user_stop.is_set()
    state, read_id, reason = turn.resolve_outcome(stopped=stopped, require_delivery=bool(failure) or stopped)
    record_processing(chat, turn.processing_batch, state, request_id=request_id, read_message_id=read_id,
                      reason=(failure or ('已停止，未发送新回复。' if stopped else reason)) if state == 'failed' else '')


def extend_processing(chat, added):
    turn = chat.turn
    # The model keeps the full conversation. A previous bubble only settles inputs already seen.
    if turn.answered(turn.input_message_ids):
        finish_processing(chat)
        turn.processing_batch, turn.input_message_ids = None, ()
        turn.regeneration_parent_message_id = None
    turn.delivery_rejected = False
    turn.steered_sent_count = len(turn.sent_messages)
    turn.input_message_ids += added
    turn.processing_batch = turn.processing_batch or added[0]
    record_processing(chat, turn.processing_batch, 'pending', message_ids=turn.input_message_ids,
                      request_id=turn.recall_request_id, receipt_message_id=added[-1])


def publish_message_receipt(chat, kind, message_id):
    if (sink := getattr(chat, 'message_receipt_output', None)) is not None:
        sink(ChatOutput('', message_id=message_id, receipt=kind))


def manage_thought(chat, arguments):
    if chat.turn.thought_sources is None:
        chat.turn.thought_sources = chat_interactions.private_note_sources(chat)
    return chat.thoughts.invoke(arguments, sources=chat.turn.thought_sources)


def separate_heart(turn, text):
    if not isinstance(text, str) or ('<heart' not in text.lower() and '</heart' not in text.lower()):
        return text
    updates, nested_at = [], None

    def extract(m):
        nonlocal nested_at
        body = (m['body'] or '').strip()
        if '<heart' in body.lower():
            nested_at = m.start()
        updates.append('' if m['clear'] else (body if m['opening'] and m['end'] and body else None))
        return ''

    public = _HEART_RE.sub(extract, text).strip()
    if nested_at is not None:
        return _HEART_RE.sub('', text[:nested_at]).strip()
    if turn is not None and turn.heart_enabled and len(updates) == 1 and updates[0] is not None and updates[0] != turn.heart_note:
        if updates[0] and updates[0] == turn.projected_heart and turn.heart_note is None:
            turn.heart_repeated = True
            return public
        turn.heart_note, turn.heart_note_time = updates[0], now()
    return public


def _quote_target(chat, ref):
    if not isinstance(ref, str):
        return None
    mid = ref.removeprefix('chat:')
    return next((r for r in chat_interactions.chat_rows(chat) if r.get('message_id') == mid and r.get('role') == 'user' and not r.get('recalled') and not r.get('delivery_rejected')), None)


def latest_reply_group(rows, pending_ids=()):
    # A single request can answer another group after an interruption.
    for latest in reversed(rows):
        if chat_interactions.replaceable_reply(latest):
            break
        if (latest.get('role') == 'user' and latest.get('message_id') not in pending_ids
                and not latest.get('recalled') and not latest.get('virtual_card') and not latest.get('virtual_card_event')):
            return []
    else:
        return []
    if not latest.get('request_id') or latest.get('autonomy_run_id'):
        return []
    return [r for r in rows if r.get('request_id') == latest['request_id'] and chat_interactions.replaceable_reply(r)
            and (r.get('input_message_ids') or []) == (latest.get('input_message_ids') or [])]


def prepare_regeneration(chat, message_id, *, batch_id=None):
    rows = chat_interactions.chat_rows(chat)[chat.session_start:]
    if message_id not in {r.get('message_id') for r in chat.history_events}:
        raise UserError('这条消息不在当前对话中，请重新打开菜单后再试。')
    selected = next((r for r in rows if r.get('message_id') == message_id), None)
    rid = selected and selected.get('request_id')
    if not isinstance(rid, str) or not rid or not chat_interactions.replaceable_reply(selected):
        raise UserError(identity_text('这条 {character_name} 回复无法重新生成。', chat.cfg))
    if selected.get('autonomy_run_id'):
        raise UserError(identity_text('{character_name} 自己主动发的消息无法重新生成。', chat.cfg))
    # A supplement received while regenerating already belongs to the deferred answer.
    batch = reply_input_batch(chat, None, batch_id=batch_id) if batch_id else None
    replies = latest_reply_group(rows, batch['message_ids'] if batch else ())
    if selected not in replies:
        raise UserError(identity_text('只能重新生成最近一轮 {character_name} 回复。', chat.cfg))

    users = [r for r in rows if r.get('role') == 'user' and not r.get('recalled') and not r.get('delivery_rejected')]
    # A retry can take supplements under a new request ID. Its first input still owns the original effects.
    input_ids = batch['message_ids'] if batch else selected.get('input_message_ids') or []
    parent_id = input_ids[0] if input_ids else selected.get('regeneration_parent_message_id')
    # Older replies identify the original batch by its request and the regenerated version by its parent.
    parent = next((r for r in users if r['message_id'] == parent_id), None)
    if parent_id and not parent:
        raise UserError('这轮回复对应的用户消息已删除，无法重新生成。')
    requests = set() if input_ids else {rid, parent.get('request_id') if parent else None} - {None}
    inputs = [dict(r, persisted=True) for r in users if r['message_id'] in input_ids
              or r['message_id'] == parent_id or r.get('request_id') in requests]
    if not inputs:
        raise UserError('找不到这轮回复对应的用户消息。')
    parent_id = parent_id or inputs[0]['message_id']
    if not any(r.get('message_id') == parent_id for r in chat.model_history_events):
        raise UserError('找不到这轮回复对应的上下文。')
    return dict(text='\n'.join(r['content'] for r in inputs), persist_user=False, user_events=inputs,
                regeneration_parent_message_id=parent_id, replaced_replies=replies, retry_batch=batch)


def publish_own_recall(chat, row):
    if callable(cb := getattr(chat, 'message_recalled', None)):
        cb(row)


def _discard_prepared_message(chat, event):
    if event.get('media'):
        chat.voice.discard(event['media'])
    if event.get('attachments') and callable(chat.attachment_discarder):
        chat.attachment_discarder(event['attachments'][0])


def _reply_event(chat, content, request_id, *, mid=None, extra=None):
    parent = chat.turn.regeneration_parent_message_id
    return {'role': 'assistant', 'content': content, 'request_id': request_id, 'origin': 'reply', 'message_id': mid or uuid.uuid4().hex,
            **chat.turn.memory_ref_fields(), **({'regeneration_parent_message_id': parent} if parent else {}),
            **({'input_message_ids': list(ids)} if (ids := chat.turn.steered_message_ids or chat.turn.input_message_ids) else {}), **(extra or {})}


def append_reply(chat, event):
    channel = chat.reply_channel()
    if channel:
        channel.deliver_reply(event, chat.turn.reply_origin)
    else:
        _append_local_reply(chat, event)
    turn = chat.turn
    if event.get('delivery_rejected'):
        turn.delivery_rejected = True
    else:
        if 'heart_note' in event:
            turn.delivered_heart = event['heart_note']
        turn.sent_messages.append(event['content'])
        turn.sent_message_ids.append(event['message_id'])
    return bool(channel)


def _append_local_reply(chat, event):
    event.setdefault('time', now())
    with chat.store.mutex:
        if not event.get('print_receipt') and not external_chat_source(event.get('source')) and chat_interactions.relationship_state(chat)['user']['blocked']:
            event['delivery_rejected'] = 'blocked'
        replaced = chat.turn.regeneration_replaced_ids
        if not replaced or not event.get('regeneration_parent_message_id') or not chat_interactions.replaceable_reply(event):
            chat.store.append(chat.path, event)
            return
        rows = chat_interactions.chat_rows(chat)
        indexes = [i for i, row in enumerate(rows) if row['message_id'] in replaced]
        if len(indexes) != len(replaced):
            raise UserError('原回复已变化，无法重新生成。')
        # The new bubble is also the durable receipt if the separate memory write fails.
        event['replaced_message_ids'] = sorted(replaced)
        try:
            chat.store.remove_records(chat.path, indexes, append=event)
        except OSError as exc:
            raise UserError('重新生成的回复未能保存，请检查本机存储。') from exc
        chat.turn.regeneration_replaced_ids = frozenset()
    chat_interactions.retire_changed_sources(chat, replaced=replaced)
    if callable(removed := getattr(chat, 'message_removed', None)):
        removed([rows[i] for i in indexes])


def _reply_save_failure(turn, exc):
    partial = turn.sent_since_input
    if isinstance(exc, UserError):
        return ('只保存了部分回复。' if partial else '') + str(exc)
    return ('只保存了部分回复。' if partial else '回复未能保存。') + '请检查本机存储。'


def _save_prepared_message(chat, event, output, *, track=True):
    with saving():
        projected = False
        try:
            if track:
                projected = append_reply(chat, event)
            else:
                _append_local_reply(chat, event)
        except BaseException as exc:
            if not external_chat_source(event.get('source')):
                _discard_prepared_message(chat, event)
            if track and not chat.turn.autonomy and isinstance(exc, (OSError, UserError)):
                raise RequestFailed(_reply_save_failure(chat.turn, exc)) from exc
            raise
        if 'autonomy_run_id' in event or 'virtual_card' in event:
            chat.history, chat.rounds = chat.recent()
        if not projected:
            output(SavedBubble(chat.cfg.name, event))


def note_context_read_failure(chat, label, exc):
    failures = chat.__dict__.setdefault('_context_read_failures', {})
    if exc is None:
        failures.pop(label, None)
    elif failures.get(label) != str(exc):
        failures[label] = str(exc)
        turn_output(chat)(ChatOutput(f'{label}读不出来，这一轮先不带这部分信息：{exc}', is_error=True))
    return ''


def cancel_autonomy_messages(chat):
    if not (pending := getattr(chat, '_held_autonomy_messages', None)):
        return False
    events = tuple(pending.values())
    pending.clear()
    for event, _ in events:
        _discard_prepared_message(chat, event)
    return True


def autonomy_delivery_lock(chat):
    return chat.__dict__.setdefault('_autonomy_delivery_lock', RLock())


@contextmanager
def autonomy_delivery_receipt(chat, cond):
    try:
        yield
    finally:
        with cond:
            chat._autonomy_delivery_committing = None
            cond.notify_all()


def pop_held_autonomy_message(chat):
    pending = getattr(chat, '_held_autonomy_messages', None)
    return pending.pop(next(iter(pending))) if pending else None


def deliver_held_autonomy_message(chat, event, output):
    try:
        _save_prepared_message(chat, event, output, track=False)
    except (OSError, UserError):
        turn_output(chat)(ChatOutput('一条自主消息未能确认送达，请在聊天记录里核对。', request_id=event['request_id'], is_error=True))


def flush_autonomy_messages(chat, cond=None, can_deliver=None):
    with autonomy_delivery_lock(chat):
        while True:
            with cond if cond is not None else nullcontext():
                if (can_deliver is not None and not can_deliver()) or (item := pop_held_autonomy_message(chat)) is None:
                    return
                if cond is not None:
                    chat._autonomy_delivery_committing = object()
            with autonomy_delivery_receipt(chat, cond) if cond is not None else nullcontext():
                deliver_held_autonomy_message(chat, *item)


def _incoming_rows(rows):
    unique, seen = [], set()
    for row in rows:
        mid = row.get('message_id')
        if not mid or mid not in seen:
            if mid:
                seen.add(mid)
            unique.append(row)
    return unique


def incoming_times(chat, message_id, events):
    from veil.life.life_state import _time

    stamp = chat.budget.clock()
    if chat.turn.autonomy:
        return {}, stamp
    parent = chat.turn.regeneration_parent_message_id
    ids = {message_id, parent} | {row.get('message_id') for row in events or () if isinstance(row, dict)}
    ids.discard(None)
    ids.discard('')
    if not ids:
        return {}, stamp
    received = {r['message_id']: r['time'] for r in chat.history_events
                if r.get('message_id') in ids and _time(r.get('time'))}
    original = received.get(parent)
    received.update((mid, t) for mid, t in _submission_times(chat, ids) if _time(t))
    return received, original or min(received.values(), key=_time, default=stamp)


def _submission_times(chat, ids):
    for row in chat.store.read_incremental(f'{chat.cfg.id}/incoming-submissions.jsonl'):
        if isinstance(row, dict) and row.get('state') == 'received' and (mid := row.get('message_id')) in ids:
            yield mid, row.get('time')


def commit_input(chat, context, request_id, received, stamp, persist_user, on_input_committed):
    turn = chat.turn
    turn.reply_origin = turn.reply_origin or request_id
    turn.input_message_ids = ids = context.mids
    if not turn.autonomy and persist_user:
        with saving():
            turn.processing_batch = ids[0] if ids else uuid.uuid4().hex
            _save_incoming_chat_rows(chat, context.rows, request_id, received, chat.history_events, stamp)
            record_processing(chat, turn.processing_batch, 'pending', message_ids=ids, request_id=request_id)
            turn.persisted = True
    turn.recall_request_id = context.bind_recall_request(request_id)
    if turn.persisted:
        if callable(on_input_committed):
            on_input_committed(True)
        if ids:
            publish_message_receipt(chat, 'message_processing', ids[-1])


def _save_incoming_chat_rows(chat, rows, request_id, received, history, stamp=None):
    in_history = {r.get('message_id') for r in history}
    for row in rows:
        mid = row.get('message_id') or uuid.uuid4().hex
        if mid in in_history:
            continue
        chat.store.append(chat.path, {
            'role': 'user', 'content': row['content'], 'request_id': request_id, 'message_id': mid, 'source': row.get('source'),
            **({'time': t} if (t := received.get(mid) or stamp) else {}),
            **({'reply_to': row['reply_to']} if row.get('reply_to') else {}),
            **({'media': chat._compact_media(row['media'])} if isinstance(row.get('media'), dict) else {}),
        })
        in_history.add(mid)
    if tracked := [m for r in rows if (m := r.get('message_id')) and m in received]:
        chat.mark_incoming_processing(tracked)
        chat.commit_incoming(tracked)


def _steer_events(item):
    return _incoming_rows(getattr(item, 'user_events', None) or [{
        'content': str(item), 'message_id': getattr(item, 'message_id', None),
        'media': getattr(item, 'media', None), 'source': getattr(item, 'source', None)}])


def commit_steer(chat, item, request_id):
    events = _steer_events(item)
    with saving():
        received = dict(_submission_times(chat, {e.get('message_id') for e in events}))
        _save_incoming_chat_rows(chat, events, request_id, received, chat.store.read_incremental(chat.path))
    if callable(complete := getattr(item, 'complete', None)):
        complete(True)
    if chat.turn.autonomy and chat.bg and not chat.bg.is_glance:
        ids = tuple(row['message_id'] for row in events if row.get('message_id'))
        if ids:
            chat.turn.steered_message_ids = ids
            chat.turn.steered_sent_count = len(chat.turn.sent_messages)
            record_processing(chat, ids[-1], 'pending', message_ids=ids, request_id=request_id, read_message_id=ids[-1])


def finish_steer(chat, request_id, *, failed=False):
    turn = chat.turn
    if not (ids := turn.steered_message_ids):
        return
    replied = turn.answered(ids)
    state = ('replied' if replied else 'reply_later' if turn.reply_later_called
             else 'failed' if failed else 'silent')
    record_processing(chat, ids[-1], state, request_id=request_id)
    turn.steered_message_ids = ()


def accept_steer(chat, item, request_id, *, defer=False):
    events = _steer_events(item)
    if events:
        chat.set_reply_route(chat.reply_route_for_user(events[-1]))
    if not defer:
        commit_steer(chat, item, request_id)
    elif chat.bg and not chat.bg.is_glance:
        if ids := [row['message_id'] for row in events if row.get('message_id')]:
            publish_message_receipt(chat, 'message_processing', ids[-1])
    ctx = chat._user_content(str(item), getattr(item, 'media', None), events)
    if extra := getattr(item, 'runtime_context', None):
        ctx = [*ctx, {'type': 'text', 'text': extra}] if isinstance(ctx, list) else f'{ctx}\n\n{extra}'
    return {'role': 'user', 'content': ctx}


def _commit_private_note(chat, request_id, autonomy, message_ids):
    if not (fields := chat.turn.heart_fields()):
        return
    note = {'time': fields['heart_note_time'], 'heart_note': fields['heart_note']}
    try:
        if autonomy:
            record_experience(chat.store, chat.cfg, {'kind': 'heart', 'id': 'heart', **note})
        if not autonomy or note['heart_note']:
            for row, _ in reversed(tuple(getattr(chat, '_held_autonomy_messages', {}).values())):
                if row.get('request_id') == request_id and chat_interactions.is_private_note_reply(chat, row):
                    row['heart_followup'] = note
                    break
            else:
                chat_interactions.attach_private_note(chat, request_id, message_ids, note)
        chat.turn.delivered_heart = chat.turn.heart_note
    except (OSError, UserError) as exc:
        if autonomy or not chat.turn.delivered:
            raise RequestFailed('Private note could not be saved.') from exc
        turn_output(chat, autonomy)(ChatOutput('这次心笺未能保存，聊天回复已保留。', is_error=True))


def _publish_send_reply(chat, reply, request_id, autonomy, opening_turn):
    turn = chat.turn
    message_ids = turn.input_message_ids
    with saving():
        if not isinstance(reply, str):
            raise EmptyReplyError('接口没有返回文字回复；本次保留预留费用。')
        reply = separate_heart(turn, reply)
        if not reply.strip() and not turn.delivery_rejected and not (autonomy and turn.has_private_update) and not (
                autonomy and chat.tool_mode and (turn.tool_summaries or turn.tool_stop_reason or turn.autonomy_step_limited)):
            if (autonomy or not chat.tool_mode or turn.force_reply
                    or not (turn.sent_messages or turn.silent_chosen or turn.reply_later_called or turn.interaction_reply_ids or turn.tool_stop_reason
                            or (turn.reply_displayed and turn.reply_message_id))):
                raise EmptyReplyError('接口没有返回文字回复；本次保留预留费用。')
            turn.reply_displayed, reply = True, ''
        if autonomy and reply.strip():
            turn.autonomy_reply_delivered = True
        if not autonomy and not turn.reply_displayed:
            parts = ([p for p in split_bubbles(reply) if isinstance(p, str) and p.strip()] or [reply]
                     if (chat.cfg.tools or {}).get('split_bubbles', True) else [reply])
            for idx, part in enumerate(parts):
                event = _reply_event(chat, part, request_id, extra=turn.heart_fields() if idx == len(parts) - 1 else None)
                try:
                    append_reply(chat, event)
                except (OSError, UserError) as exc:
                    if not turn.reply_bubbles and not turn.sent_since_input:
                        raise
                    emit_reply_bubbles(chat, turn_output(chat))
                    _commit_private_note(chat, request_id, False, message_ids)
                    reason = _reply_save_failure(turn, exc)
                    _refresh_history(chat)
                    finish_processing(chat, failure=reason)
                    raise RequestFailed(reason) from exc
                turn.reply_message_id = event['message_id']
                turn.reply_bubbles.append(event)
        if turn.has_private_update and not turn.autonomy_interrupted and not chat.user_stop.is_set():
            _commit_private_note(chat, request_id, autonomy, message_ids)
    if opening_turn:
        chat.opening_pending = False
    if not autonomy:
        chat.history, chat.rounds = chat.recent()
        finish_processing(chat)
    return reply


def emit_reply_bubbles(chat, output):
    if not chat.turn.reply_displayed and not external_chat_source(getattr(chat, 'reply_source', None)):
        for event in chat.turn.reply_bubbles:
            output(SavedBubble(chat.cfg.name, event))
        chat.turn.reply_displayed = True


def _refresh_history(chat):
    try:
        chat.history, chat.rounds = chat.recent()
    except UserError:
        pass


def create_virtual_card(chat, sender, kind, fields, client_action_id=None):
    card, cid = build_card(kind, fields, sender), normalize_client(client_action_id)
    if cid and (existing := next((r for r in reversed(chat.store.read_incremental(chat.path))
                                  if r.get('client_action_id') == cid and isinstance(r.get('virtual_card'), dict)), None)):
        if any(identity_fields(existing['virtual_card']).get(k) != v for k, v in card.items() if k not in ('status', 'wallet_linked')):
            raise VirtualCardError('这次重试的卡片内容变了，请重新发送。', 'This retry has different card content.')
        return existing, False
    wallet.check_transfer(chat, card)
    mid, is_char = uuid.uuid4().hex, semantic_role(sender) == 'character'
    row = {'role': 'assistant' if is_char else 'user', 'content': card_text(card, mid, user_name(chat.cfg), chat.cfg.name),
           'message_id': mid, 'origin': 'reply' if is_char else 'card', 'virtual_card': card, **({'client_action_id': cid} if cid else {})}
    with chat.store.mutex:
        if chat_interactions.relationship_state(chat)['user' if is_char else 'character']['blocked']:
            row['delivery_rejected'] = 'blocked'
        chat.store.append(chat.path, row)
    _refresh_history(chat)
    return row, True


def act_on_virtual_card(chat, actor, message_id, action):
    if not isinstance(message_id, str) or not MESSAGE_ID_RE.fullmatch(message_id):
        raise VirtualCardError('无效的消息。', 'The message id is invalid.')
    if not isinstance(action, str):
        raise VirtualCardError('这个操作无效。', 'This card action is invalid.')
    with chat.store.mutex:
        index, row = chat_interactions.message_record(chat, message_id, archive=True)
        if not isinstance(card := row.get('virtual_card'), dict) or card.get('type') not in ('transfer', 'gift'):
            raise VirtualCardError('找不到这张虚拟卡片。', 'That virtual card was not found.')
        if row.get('delivery_rejected'):
            raise VirtualCardError('该消息被拒收，不能领取卡片。', 'This card was rejected and cannot be received.')
        if not can_apply(card, actor, action):
            if semantic_role(card.get('sender')) == semantic_role(actor) and semantic_role(card.get('recipient')) != semantic_role(actor):
                raise VirtualCardError('这张卡片要等对方处理。', 'This card is addressed to the other person.')
            raise VirtualCardError('现在不能这样处理这张卡片。', 'This card can no longer be changed that way.')
        if card.get('wallet_linked'):
            # The stable receipt ID makes a retry after a failed chat write idempotent.
            wallet.settle_transfer(chat, identity_fields(card), message_id, action)
        updated = {**identity_fields(card), 'status': next_status(card, action)}
        content, is_char = card_text(updated, message_id, user_name(chat.cfg), chat.cfg.name), semantic_role(actor) == 'character'
        event = {'role': 'assistant' if is_char else 'user', 'message_id': uuid.uuid4().hex, 'time': now(),
                 'content': event_text(updated, message_id, action, actor, user_name(chat.cfg), chat.cfg.name),
                 'origin': 'reply' if is_char else 'card', 'virtual_card_event': event_payload(updated, message_id, action, actor)}
        try:
            chat.store.update_record(chat.path, index, {'virtual_card': updated, 'content': content}, append=event)
        except (OSError, UserError) as exc:
            if card.get('wallet_linked') and action == 'receive':
                raise UserError('转账已入账，卡片状态未同步。可再次接收原卡片补齐回执，不会重复入账。') from exc
            raise
    _refresh_history(chat)
    return updated, event, content


def card_action(chat, arguments):
    try:
        args = decode_tool_arguments(arguments)
    except (ValueError, TypeError):
        args = None
    if not isinstance(args, dict) or set(args) != {'message_id', 'action'} or not all(isinstance(args.get(k), str) for k in ('message_id', 'action')):
        return 'card_action needs a message_id and an action. Nothing was changed.', '被拒绝', 'card_action'
    try:
        with saving():
            updated, event, content = act_on_virtual_card(chat, 'assistant', args['message_id'], args['action'])
    except VirtualCardError as exc:
        return f'{exc.en} Nothing was changed.', '被拒绝', 'card_action'
    except UserError as exc:
        return str(exc), '被拒绝', 'card_action'
    if callable(cb := getattr(chat, 'virtual_card_changed', None)):
        cb(args['message_id'], updated, content)
    ((chat.bg.on_message if chat.turn.autonomy and chat.bg else None) or chat.output)(SavedBubble(chat.cfg.name, event))
    return (
        f'Updated the virtual card {args["message_id"]} with {args["action"]}. '
        f'Result message_id={event["message_id"]}. No real money or property moved.'
    ), '成功', 'card_action'


def virtual_card_context(chat):
    return card_context(chat.history_events, chat.cfg.name, user_name(chat.cfg))


def _prepare_attachment(chat, args, capture_payload):
    if 'file' in args:
        try:
            snap = chat.attachment_reader(args['file'])
        except (OSError, ValueError, UserError):
            msg = ('The Lab file was rejected or could not be copied safely; nothing was sent. '
                   'Use an ordinary supported file inside your own Lab, no larger than 5 MB.')
            return None, (msg, '被拒绝', 'bubble_up')
    elif capture_payload is not None:
        try:
            from veil.chat.attachment_utils import inspect_attachment
            meta = inspect_attachment(capture_payload.filename, capture_payload.data)
            snap = {**{k: meta[k] for k in ('name', 'mime', 'view', 'size')}, 'data': capture_payload.data}
        except ValueError:
            return None, ('The captured image could not be validated; nothing was sent.', '被拒绝', 'bubble_up')
    else:
        return None, None
    try:
        saved = chat.attachment_saver(snap)
    except (OSError, ValueError, UserError):
        return None, ('The attachment was rejected or could not be saved safely; nothing was sent.', '被拒绝', 'bubble_up')
    if not isinstance(saved, dict):
        kind = 'captured image' if capture_payload is not None else 'Lab file'
        return None, (f'The {kind} could not be saved as an attachment; nothing was sent.', '出错', 'bubble_up')
    return saved, None


def _validate_bubble(turn, args, allowed):
    if unknown := sorted(set(args) - allowed):
        raise ValueError(f'bubble_up requires non-empty text (or supported attachments); unknown field(s): {", ".join(unknown)}.')
    if 'file' in args and 'capture_ref' in args:
        raise ValueError('Use either file or capture_ref in one bubble_up call, not both.')
    for flag, msg in (('done', 'bubble_up done must be a boolean (true or false).'), ('voice', 'bubble_up voice must be a boolean.')):
        if flag in args and type(args[flag]) is not bool:
            raise ValueError(msg)
    capture_payload = None
    if 'capture_ref' in args:
        if not isinstance(ref := args['capture_ref'], str) or not ref.strip() or len(ref) > 80:
            raise ValueError('bubble_up capture_ref must be the token returned by a browsing tool.')
        if (capture_payload := turn.captures.get(ref.strip())) is None:
            raise ValueError('This capture_ref is invalid, expired, or not from the current turn; nothing was sent.')
        if args.get('voice') is True:
            raise ValueError('A captured image cannot be sent as a voice message; nothing was sent.')
        if 'text' in args and not isinstance(args['text'], str):
            raise ValueError('bubble_up text must be a string.')
    elif not isinstance(args.get('text'), str) or not args['text'].strip():
        raise ValueError('bubble_up requires non-empty text (or sticker/capture_ref).')
    if 'file' in args and (not isinstance(args['file'], str) or not args['file'].strip() or len(args['file']) > 240):
        raise ValueError('bubble_up file must be one Lab-relative path.')
    return capture_payload


def send_message(chat, arguments, request_id, tool_call_id=None):
    def reject(message):
        return message, '被拒绝', 'bubble_up'

    try:
        args = arguments.copy() if isinstance(arguments, dict) else json.loads(arguments)
    except (ValueError, TypeError):
        args = None
    if not isinstance(args, dict):
        return reject('bubble_up requires non-empty text inside a JSON object.')
    if isinstance(args.get('text'), str):
        args['text'] = separate_heart(chat.turn, args['text'])
    allowed = {'text', 'done', 'reply_to'} | ({'voice'} if chat.voice is not None else set()) | (
        ({'capture_ref'} | ({'file'} if callable(chat.attachment_reader) else set())) if callable(chat.attachment_saver) else set())
    quote = _quote_target(chat, args['reply_to']) if 'reply_to' in args else None
    if 'reply_to' in args and quote is None:
        return reject('That user message is no longer available to quote; nothing was sent.')
    card = prefix = None
    if 'transfer' in args or 'gift' in args:
        if 'transfer' in args and 'gift' in args:
            return reject('Send a transfer or a gift, not both in one call. Nothing was sent.')
        if args.get('voice') is True or 'file' in args or 'sticker' in args:
            return reject('A virtual card cannot include voice, a file, or a sticker. Nothing was sent.')
        try:
            card = _pop_card(args)
        except VirtualCardError as exc:
            return reject(f'{exc.en} Nothing was sent.')
        if not isinstance(args.get('text'), str) or not args['text'].strip():
            if set(args) - {'done'} or type(args.get('done', False)) is not bool:
                return reject('A virtual card is its own message. Nothing was sent.')
            return _deliver_message(chat, args, request_id, tool_call_id, None, card=card)
        allowed.discard('reply_to')
        prefix = {}
    elif 'sticker' in args and chat.sticker_library is not None:
        if args.get('voice') is True:
            return reject('A sticker cannot be sent as a voice message; nothing was sent.')
        ref = args.pop('sticker')
        pack, _, name = ref.partition('/') if isinstance(ref, str) else ('', '', '')
        if not (found := chat.sticker_library.find(pack, name) if name else None):
            hint = sticker_module.not_found_hint(chat.sticker_library, pack, name or None)
            return reject(
                f'No sticker "{str(ref)[:80]}"; nothing was sent. {hint} '
                'Use the stickers tool to list a pack, and copy "pack/name" exactly.'
            )
        marker = sticker_module.marker(found['pack'], found['name'])
        if (isinstance(args.get('text'), str) and args['text'].strip()) or 'capture_ref' in args or 'file' in args:
            prefix = {'text': marker}
            args.setdefault('text', '')
        else:
            args['text'] = marker
    try:
        capture_payload = _validate_bubble(chat.turn, args, allowed)
    except ValueError as exc:
        return reject(str(exc))
    saved = False
    if prefix is not None:
        first = _deliver_message(chat, prefix, request_id, tool_call_id, None, card=card, include_heart=False)
        if first[1] not in ('成功', '已存在', '已暂缓'):
            return first
        saved = first[1] != '已存在'
        if tool_call_id:
            tool_call_id = f'{tool_call_id}:text'
    parts = _bubble_parts(args, chat.cfg.tools)
    gate = autonomy_delivery_lock(chat) if len(parts) > 1 and chat.turn.autonomy and chat.bg else None
    with (gate if gate is not None else nullcontext()):
        try:
            if len(parts) <= 1:
                if prefix is not None and quote and not _quote_target(chat, args['reply_to']):
                    return reject('That user message is no longer available to quote; nothing was sent.')
                return _deliver_message(chat, args, request_id, tool_call_id, capture_payload, reply_to=quote['message_id'] if quote else None)
            for idx, part in enumerate(parts):
                last = idx == len(parts) - 1
                piece = {'text': part, **({'done': args['done']} if last and 'done' in args else {})}
                outcome = _deliver_message(chat, piece, request_id, f'{tool_call_id}:{idx}' if tool_call_id else tool_call_id, None, include_heart=last)
                saved |= outcome[1] in ('成功', '已暂缓')
                if outcome[1] not in ('成功', '已存在', '已暂缓') or chat.turn.turn_done:
                    break
            return outcome
        finally:
            if saved:
                _commit_private_note(chat, request_id, chat.turn.autonomy, ())


def _delivery_heart(chat):
    fields = chat.turn.heart_fields()
    if fields and chat.turn.autonomy:
        record_experience(chat.store, chat.cfg, {
            'kind': 'heart', 'id': 'heart', 'time': fields['heart_note_time'], 'heart_note': fields['heart_note'],
        })
        chat.turn.delivered_heart = fields['heart_note']
        if not fields['heart_note']:
            return {}
    return fields


def _reply_voice(chat, text, attachment):
    from veil.chat.voice_output import VoiceError

    try:
        return chat.voice.synthesize(text), None
    except BudgetExceeded as exc:
        return None, str(exc)
    except VoiceError as exc:
        return None, exc.user_message
    except Exception:
        if attachment and callable(chat.attachment_discarder):
            chat.attachment_discarder(attachment)
        raise


def _deliver_message(chat, args, request_id, tool_call_id, capture_payload, *, print_receipt=None, reply_to=None, card=None, include_heart=True):
    text, autonomy = args.get('text', ''), chat.turn.autonomy
    if not print_receipt and chat.wait_for_composer and not chat.wait_for_composer():
        return 'This turn was stopped; no message was sent.', '被拒绝', 'bubble_up'
    bg = chat.bg if autonomy else None
    input_gate = bg.message_lock if bg and bg.message_lock is not None else nullcontext()
    with (autonomy_delivery_lock(chat) if autonomy else nullcontext()):
        with input_gate:
            if not print_receipt and bg and bg.should_yield and bg.should_yield():
                chat.turn.autonomy_interrupted = True
                return 'Autonomous activity yielded before sending this message; nothing was sent.', '被拒绝', 'bubble_up'
            run_id = bg.run_id if bg else None
            if autonomy and (not isinstance(run_id, str) or not run_id or not isinstance(tool_call_id, str) or not tool_call_id):
                return 'The current autonomous wake or tool-call identifier is missing; nothing was sent.', '被拒绝', 'bubble_up'
            pending, key = getattr(chat, '_held_autonomy_messages', None), (run_id, request_id, tool_call_id)
            queued = ('Message queued in memory; not saved or delivered yet.', '已暂缓', 'bubble_up')
            if autonomy and pending and key in pending:
                return queued
        if autonomy and any(
            (r.get('autonomy_run_id'), r.get('request_id'), r.get('autonomy_tool_call_id')) == key
            for r in chat.store.read_incremental(chat.path)
        ):
            chat.history, chat.rounds = chat.recent()
            return 'This message was already saved and will not be sent again.', '已存在', 'bubble_up'
        try:
            wallet.check_transfer(chat, card)
        except UserError as exc:
            return str(exc), '被拒绝', 'bubble_up'
        voice_requested = args.get('voice') is True
        if voice_requested and not autonomy and external_chat_source(getattr(chat, 'reply_source', None)):
            return f'{chat.reply_source.upper()} voice is unavailable. Use text or an image.', '被拒绝', 'bubble_up'
        attachment, att_err = _prepare_attachment(chat, args, capture_payload)
        if att_err is not None:
            return att_err
        media, voice_failure = _reply_voice(chat, text, attachment) if voice_requested else (None, None)
        mid = uuid.uuid4().hex
        content = (
            card_text(card, mid, user_name(chat.cfg), chat.cfg.name) if card is not None
            else (f'语音生成失败：{voice_failure}\n{text}' if voice_failure else text)
        )
        extra = {k: v for k, v in (
            ('virtual_card', card), ('media', media), ('attachments', [attachment] if attachment else None), ('reply_to', reply_to),
            ('capture_source', {'source': capture_payload.source, 'summary': capture_payload.summary} if capture_payload else None),
        ) if v}
        if autonomy:
            from veil.tools.tool_groups import origin_note
            extra.update(autonomy_run_id=run_id, autonomy_tool_call_id=tool_call_id)
            if note := origin_note(chat.turn.tool_summaries):
                extra['autonomy_origin'] = note
        if print_receipt:
            extra.update(print_receipt=True, print_proof_id=print_receipt)
        elif include_heart:
            extra.update(_delivery_heart(chat))
        event, output = _reply_event(chat, content, request_id, mid=mid, extra=extra), (bg.on_message if bg else None) or chat.output
        if not autonomy and not print_receipt and chat.user_stop.is_set():
            _discard_prepared_message(chat, event)
            return 'This turn was stopped; no message was sent.', '被拒绝', 'bubble_up'
        cond = input_gate if isinstance(input_gate, Condition) else None
        if autonomy:
            with input_gate:
                if not print_receipt:
                    if bg and bg.should_yield and bg.should_yield():
                        chat.turn.autonomy_interrupted = True
                        _discard_prepared_message(chat, event)
                        return 'Autonomous activity yielded before sending this message; nothing was sent.', '被拒绝', 'bubble_up'
                    pending = getattr(chat, '_held_autonomy_messages', None)
                    if pending or (bg and callable(bg.composing_active) and bg.composing_active()):
                        chat._held_autonomy_messages = pending = {} if pending is None else pending
                        pending[key] = event, output
                        chat.turn.queued_message_ids.append(mid)
                        return queued
                if cond is not None:
                    chat._autonomy_delivery_committing = object()
        with (autonomy_delivery_receipt(chat, cond) if cond is not None else nullcontext()):
            _save_prepared_message(chat, event, output)
    if event.get('delivery_rejected'):
        if args.get('done') is True:
            chat.turn.turn_done = chat.turn.message_turn_done = chat.turn.reply_displayed = True
            chat.turn.reply_message_id = mid
        return 'Message recorded but rejected: the recipient has blocked you.', '被拒绝', 'bubble_up'
    if voice_failure:
        return f'Voice generation failed: {voice_failure} The message was sent as text instead.', '成功', 'bubble_up（语音失败，已发文字）'
    result = (identity_text(
        f'Sent a virtual {card["type"]} to {{user_name}}. '
        'It is an in-chat gesture, not real money or property.', chat.cfg)
              if card is not None else 'Sent as a voice message.' if media else 'Sent.')
    if args.get('done') is True and (not autonomy or (bg and bg.is_glance)):
        chat.turn.turn_done = chat.turn.message_turn_done = True
        result += ' Your turn ends here.'
    return result, '成功', 'bubble_up'


# ── Processing ledger readers ──

def processing_batches(chat, records=None):
    latest = {}
    for row in chat_interactions.processing_records(chat, records):
        if batch := row.get('batch_id'):
            latest.setdefault(batch, {}).update(row)
    return latest


def reply_input_batch(chat, request_id, records=None, *, batch_id=None):
    users = {r['message_id']: r.get('request_id') for r in chat.history_events
             if r.get('role') == 'user' and not r.get('recalled') and not r.get('delivery_rejected')}
    latest = processing_batches(chat, records)
    if batch_id in latest:
        latest = {batch_id: latest[batch_id]}
    for batch, row in reversed(latest.items()):
        # An explicit reminder can follow a first bubble. A general retry cannot reopen that answer.
        if batch.startswith('reply_later:') or (row['state'] == 'replied' and batch != batch_id):
            continue
        mids = [mid for mid in row.get('message_ids') or [batch] if mid in users]
        if not mids and not row.get('message_ids') and row.get('request_id'):
            mids = [mid for mid, rid in users.items() if rid == row['request_id']]
        if mids and (batch == batch_id or request_id == (users[mids[-1]] or row.get('request_id') or batch)):
            return {**row, 'message_ids': mids, 'request_id': users[mids[0]] or request_id}
    return None


def latest_read_message_id(chat, records=None):
    read = set()
    for row in processing_batches(chat, records).values():
        if mid := row.get('read_message_id'):
            read.add(mid)
            ids = row.get('message_ids') or []
            if mid in ids:
                read.update(ids[:ids.index(mid)])
    return next((r['message_id'] for r in reversed(chat.history_events) if r.get('message_id') in read
                 and r.get('role') == 'user' and not r.get('recalled') and not r.get('delivery_rejected')), None)


def unresolved_chat_notice(chat, records=None):
    latest = next((r for r in reversed(chat.history_events) if r.get('role') == 'user'), None)
    if not latest or latest.get('recalled'):
        return None
    rid = latest.get('request_id') or latest['message_id']
    row = reply_input_batch(chat, rid, records)
    if not row or row['state'] not in ('failed', 'pending'):
        return None
    if row['state'] == 'failed':
        return rid, row.get('reason') or '上一轮未完成回复。'
    has_reply = any(chat_interactions.answers(m, latest) for m in chat.history_events)
    if has_reply:
        return rid, '上一轮生成时服务中断，已发出的消息保留。'
    return rid, '上一轮回复在生成中被中断，没有完成。'


def latest_reply_message_id(chat):
    return next(
        (r.get('message_id') for r in reversed(chat.history_events)
         if r.get('role') == 'assistant' and r.get('origin') == 'reply' and not r.get('recalled')),
        None,
    )
