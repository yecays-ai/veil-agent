"""Publish messages and cards, track per-turn delivery state, and own reply-later/processing logs."""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import json
import re
import signal
from threading import current_thread, main_thread
from typing import Any
import uuid

from veil.brain.recent_experiences import record_experience
from veil.chat import interactions as chat_interactions, stickers as sticker_module
from veil.chat.bubble_split import split_bubbles
from veil.core.agent_types import (
    BudgetExceeded, ChatOutput, EmptyReplyError, RequestFailed, SavedBubble, TooLong, UserError,
    external_chat_source, identity_fields, identity_text, now, semantic_role, user_name,
)
from veil.core.facts import decode_tool_arguments
from veil.life.virtual_cards import (
    MESSAGE_ID_RE, VirtualCardError, build_card, can_apply, card_context, card_text,
    client_action_id as normalize_client, event_payload, event_text, next_status,
)

PROCESSING_LOG = 'message-processing.jsonl'
PROCESSING_STATES = frozenset({'pending', 'replied', 'reply_later', 'silent', 'failed'})


@dataclass
class TurnState:
    """Per-turn temporary state and delivery outcome; created fresh on every send()."""
    autonomy: bool = False
    force_reply: bool = False
    reply_later_batch: Any = None
    regeneration_parent_message_id: Any = None
    regeneration_replaced_ids: Any = frozenset()
    regeneration_release_refs: list = field(default_factory=list)
    reply_route: Any = None
    reply_origin: Any = None
    persisted: bool = False
    reply_displayed: bool = False
    reply_row_saved: bool = False
    autonomy_reply_delivered: bool = False
    turn_done: bool = False
    message_turn_done: bool = False
    reply_later_called: bool = False
    silent_chosen: bool = False
    sent_messages: list = field(default_factory=list)
    sent_message_ids: list = field(default_factory=list)
    reply_bubbles: list = field(default_factory=list)
    reply_message_id: Any = None
    reply_request_id: Any = None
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
    transient_image_rejected: bool = False
    tool_summaries: list = field(default_factory=list)
    tool_stop_reason: str = ''
    autonomy_interrupted: bool = False
    autonomy_step_limited: bool = False
    autonomy_cost_limited: bool = False
    autonomy_budget_limited: bool = False
    autonomy_budget_reason: str = ''
    trace_request_id: Any = None
    trace_started: Any = None

    @property
    def has_private_update(self):
        return self.heart_note is not None or self.heart_repeated

    @property
    def delivered(self):
        return bool(self.sent_messages or self.reply_row_saved or (self.autonomy and self.autonomy_reply_delivered))

    def heart_fields(self):
        if self.heart_note is None or self.delivered_heart == self.heart_note:
            return {}
        return {'heart_note': self.heart_note, 'heart_note_time': self.heart_note_time}

    def memory_ref_fields(self):
        refs = list(self.memory_refs or [])
        labelled = {k: self.memory_kinds[k] for k in refs if isinstance(self.memory_kinds.get(k), str)}
        return {'memory_refs': refs, **({'memory_ref_kinds': labelled} if labelled else {})}

    def record_memory_receipt(self, request_id, received):
        """Accept a recall receipt only for this turn's request_id and snapshot copies of its collections."""
        if not request_id or (self.recall_request_id and request_id != self.recall_request_id):
            return False
        if not isinstance(received, dict):
            return False
        self.memory_refs = list(received)
        self.memory_kinds = dict(received)
        return True

    def record_stop_reason(self, request_id, reason):
        if request_id and self.recall_request_id and request_id != self.recall_request_id:
            return False
        self.tool_stop_reason = str(reason or '')
        return True

    def record_heart_note(self, note, stamp, *, request_id=None):
        if request_id and self.recall_request_id and request_id != self.recall_request_id:
            return False
        self.heart_note, self.heart_note_time = note, stamp
        return True

    def resolve_outcome(self, reply, *, message_ids=(), stopped=False, require_delivery=False):
        """Single source of truth for terminal turn state across ordinary chat and reply_later."""
        delivered = bool(self.sent_messages or self.interaction_reply_ids.intersection(message_ids)
                         or (isinstance(reply, str) and reply.strip()))
        state = ('replied' if delivered else 'reply_later' if self.reply_later_called
                 else 'silent' if self.silent_chosen or not require_delivery else 'failed')
        read = state == 'replied' or (state == 'silent' and self.silent_chosen and not stopped)
        return state, (message_ids[-1] if read and message_ids else None), ('定时回复没有生成消息。' if state == 'failed' else '')


@dataclass
class BackgroundContext:
    """Explicit delivery, yield, approval and budget policy for one background turn."""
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

    @property
    def is_glance(self):
        return self.glance_steps is not None


def turn_output(chat, autonomy=None):
    """Resolve the active turn's routine output sink without ever mutating foreground chat.output."""
    is_bg = chat.turn.autonomy if autonomy is None else bool(autonomy)
    bg = getattr(chat, 'bg', None)
    if is_bg and bg is not None and bg.output is not None:
        return bg.output
    return chat.output


def turn_approval(chat, autonomy=None):
    """Resolve the active turn's approval policy without ever mutating foreground chat.approval."""
    is_bg = chat.turn.autonomy if autonomy is None else bool(autonomy)
    bg = getattr(chat, 'bg', None)
    if is_bg and bg is not None and bg.approval is not None:
        return bg.approval
    return chat.approval


@contextmanager
def saving():
    if current_thread() is not main_thread():
        yield
        return
    interrupted = []
    previous = signal.signal(signal.SIGINT, lambda *_: interrupted.append(True))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
    if interrupted:
        raise KeyboardInterrupt


@contextmanager
def background_turn(chat, run_id, *, background_state=None, message_lock=None,
                    composing_active=None, should_yield=None, approval=None,
                    on_message=None, output=None, glance_steps=None, run_budget=None):
    """Bind per-turn background policy without mutating foreground chat.output or chat.approval."""
    prev_bg = chat.bg
    muted = (lambda *_: None) if output is None and approval is not None else output
    bg = BackgroundContext(
        run_id=run_id,
        on_message=chat.output if on_message is None else on_message,
        output=muted if muted is not None else getattr(prev_bg, 'output', None),
        approval=approval if approval is not None else getattr(prev_bg, 'approval', None),
        message_lock=message_lock if message_lock is not None else getattr(prev_bg, 'message_lock', None),
        composing_active=composing_active if composing_active is not None else getattr(prev_bg, 'composing_active', None),
        should_yield=should_yield if should_yield is not None else getattr(prev_bg, 'should_yield', None),
        glance_steps=glance_steps,
        run_budget=run_budget,
    )
    chat.bg = bg
    scope = background_state.scope() if background_state is not None else nullcontext()
    try:
        with scope:
            yield bg
    finally:
        chat.bg = prev_bg


def record_processing(chat, batch_id, state, *, message_ids=None, request_id=None,
                      reason='', read_message_id=None, receipt_message_id=None):
    """Single writer for message-processing.jsonl and its live UI receipts."""
    if state not in PROCESSING_STATES:
        raise ValueError(f'invalid processing state: {state!r}')
    record = {'batch_id': batch_id, 'state': state, 'at': now(),
              **({'message_ids': list(message_ids)} if message_ids is not None else {}),
              **({'request_id': request_id} if request_id is not None else {}),
              **({'reason': str(reason)[:500]} if reason else {}),
              **({'read_message_id': read_message_id} if read_message_id else {})}
    chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', record)
    if state == 'pending' and receipt_message_id:
        publish_message_receipt(chat, 'message_processing', receipt_message_id)
    elif read_message_id:
        publish_message_receipt(chat, 'message_read', read_message_id)
    return record


def publish_message_receipt(chat, kind, message_id):
    if (sink := getattr(chat, 'message_receipt_output', None)) is not None:
        sink(ChatOutput('', message_id=message_id, receipt=kind))


def memory_ref_fields(chat_or_turn):
    turn = chat_or_turn if isinstance(chat_or_turn, TurnState) else getattr(chat_or_turn, 'turn', None)
    if isinstance(turn, TurnState):
        return turn.memory_ref_fields()
    return {'memory_refs': []}


def manage_thought(chat, arguments):
    if chat.turn.thought_sources is None:
        chat.turn.thought_sources = chat_interactions.private_note_sources(chat)
    return chat.thoughts.invoke(arguments, sources=chat.turn.thought_sources)


def separate_heart(turn, text):
    """Strip private <heart> output before splitting, speech or delivery."""
    if not isinstance(text, str) or ('<heart' not in text.lower() and '</heart' not in text.lower()):
        return text
    updates, nested_at = [], None

    def extract(match):
        nonlocal nested_at
        body = (match['body'] or '').strip()
        if '<heart' in body.lower():
            nested_at = match.start()
        updates.append('' if match['clear'] else (body if match['opening'] and match['end'] and body else None))
        return ''

    pattern = re.compile(
        r'<heart\b(?:(?P<clear>\s*/>(?:[^<]*?</heart\s*>)?)|(?:(?P<opening>\s*>)|[^>]*>)'
        r'(?P<body>.*?)(?:(?P<end></heart\s*>)|\Z)|[^>]*\Z)|</heart\s*>', re.I | re.S)
    public = pattern.sub(extract, text).strip()
    if nested_at is not None:
        return pattern.sub('', text[:nested_at]).strip()
    if turn.heart_enabled and len(updates) == 1 and updates[0] is not None and updates[0] != turn.heart_note:
        if updates[0] and updates[0] == turn.projected_heart and turn.heart_note is None:
            turn.heart_repeated = True
            return public
        turn.heart_note, turn.heart_note_time = updates[0], now()
    return public


def _quote_target(chat, reference):
    if not isinstance(reference, str):
        return None
    mid = reference.removeprefix('chat:')
    return next((r for r in chat_interactions.chat_rows(chat)
                 if r.get('message_id') == mid and r.get('role') == 'user' and not r.get('recalled')), None)


def regeneration_has_reply(chat):
    return any(chat_interactions.replaceable_reply(r) and r.get('request_id') == chat.turn.recall_request_id
               for r in chat_interactions.chat_rows(chat))


def prepare_regeneration(chat, message_id):
    rows = chat_interactions.chat_rows(chat)
    if message_id not in {r.get('message_id') for r in chat.history_events}:
        raise UserError('这条消息不在当前对话中，请重新打开菜单后再试。')
    selected = next((r for r in rows if r.get('message_id') == message_id), None)
    if selected is None:
        raise UserError('找不到这条消息，请重新打开菜单后再试。')
    request_id = selected.get('request_id')
    if not chat_interactions.replaceable_reply(selected) or not isinstance(request_id, str):
        raise UserError(identity_text('这条 {character_name} 回复无法重新生成。', chat.cfg))
    turn_indexes = [i for i, r in enumerate(rows) if chat_interactions.replaceable_reply(r) and r.get('request_id') == request_id]
    if not turn_indexes or any((r.get('role') == 'user' or chat_interactions.replaceable_reply(r))
                               and i > max(turn_indexes) and r.get('request_id') != request_id for i, r in enumerate(rows)):
        raise UserError(identity_text('只能重新生成最近一轮 {character_name} 回复。', chat.cfg))
    first, parent_id = min(turn_indexes), selected.get('regeneration_parent_message_id')
    if parent_id is not None:
        user_index = next((i for i, r in enumerate(rows[:first]) if r.get('role') == 'user' and r.get('message_id') == parent_id), None)
        if user_index is None:
            raise UserError('这轮回复对应的用户消息已删除，无法重新生成。')
    else:
        user_index = next((i for i in range(first - 1, -1, -1) if rows[i].get('role') == 'user' and rows[i].get('request_id') == request_id), None)
        if user_index is None and any(rows[i].get('autonomy_run_id') for i in turn_indexes):
            raise UserError(identity_text('{character_name} 自己主动发的消息无法重新生成。', chat.cfg))
        if user_index is None:
            user_index = next((i for i in range(first - 1, -1, -1) if rows[i].get('role') == 'user'), None)
    if user_index is None:
        raise UserError('找不到这轮回复对应的用户消息。')
    user = dict(rows[user_index])
    user['user_events'] = [dict(r) for r in rows if r.get('role') == 'user'
                           and (r.get('message_id') == user['message_id'] or (user.get('request_id') and r.get('request_id') == user['request_id']))]
    user['content'] = '\n'.join(r['content'] for r in user['user_events'])
    removed = [rows[i]['message_id'] for i in turn_indexes]
    chat.turn.regeneration_replaced_ids = frozenset(removed)
    chat.turn.regeneration_release_refs = [ref for i in turn_indexes for ref in (rows[i].get('memory_refs') or []) if isinstance(ref, str)]
    expression_ids = {r['message_id'] for r in user['user_events']}
    if not any(r.get('message_id') in expression_ids for r in chat.model_history_events):
        raise UserError('找不到这轮回复对应的上下文。')
    omitted = expression_ids | chat.turn.regeneration_replaced_ids
    kept = [(r, m) for r, m in zip(chat.model_history_events, chat.history) if r.get('message_id') not in omitted]
    chat.model_history_events, chat.history = [r for r, _ in kept], [m for _, m in kept]
    return user, removed


def finish_regeneration(chat, message_ids):
    rows, selected = chat_interactions.chat_rows(chat), set(message_ids)
    indexes = [i for i, r in enumerate(rows) if r['message_id'] in selected]
    if len(indexes) != len(selected):
        raise UserError('重新生成的旧回复记录已变化；新回复已保存，旧回复仍保留。')
    chat.store.remove_records(chat.path, indexes)
    chat.history, chat.rounds = chat.recent()
    by_id = {r['message_id']: r for r in rows if r['message_id'] in selected}
    return [by_id[mid] for mid in message_ids]


def publish_own_recall(chat, row):
    if callable(cb := getattr(chat, 'message_recalled', None)):
        cb(row)


def _discard_prepared_message(chat, event):
    if event.get('media'):
        chat.voice.discard(event['media'])
    if event.get('attachments') and callable(chat.attachment_discarder):
        chat.attachment_discarder(event['attachments'][0])


def append_reply(chat, event):
    if channel := chat.reply_channel():
        channel.deliver_reply(event, chat.turn.reply_origin)
        return True
    event.setdefault('time', now())
    chat.store.append(chat.path, event)
    return False


def _save_prepared_message(chat, event, output, *, track=True):
    with saving():
        projected = False
        try:
            if track:
                projected = append_reply(chat, event)
            else:
                event.setdefault('time', now())
                chat.store.append(chat.path, event)
        except BaseException:
            if not external_chat_source(event.get('source')):
                _discard_prepared_message(chat, event)
            raise
        if track:
            if 'heart_note' in event:
                chat.turn.delivered_heart = event['heart_note']
            chat.turn.sent_messages.append(event['content'])
            chat.turn.sent_message_ids.append(event['message_id'])
        if 'autonomy_run_id' in event or 'virtual_card' in event:
            chat.history, chat.rounds = chat.recent()
        if not projected:
            output(SavedBubble(chat.cfg.name, event))


def note_context_read_failure(chat, label, exc):
    """Tell the user once when saved context cannot be read; chat continues."""
    failures = chat.__dict__.setdefault('_context_read_failures', {})
    if exc is None:
        failures.pop(label, None)
    elif failures.get(label) != str(exc):
        failures[label] = str(exc)
        turn_output(chat)(ChatOutput(f'{label}读不出来，这一轮先不带这部分信息：{exc}', is_error=True))
    return ''


def cancel_autonomy_messages(chat):
    pending = getattr(chat, '_held_autonomy_messages', None)
    if not pending:
        return False
    events = tuple(pending.values())
    pending.clear()
    for event, _ in events:
        _discard_prepared_message(chat, event)
    return True


def flush_autonomy_messages(chat):
    pending = getattr(chat, '_held_autonomy_messages', None)
    while pending:
        event, output = pending.pop(next(iter(pending)))
        try:
            _save_prepared_message(chat, event, output, track=False)
        except (OSError, UserError):
            turn_output(chat)(ChatOutput('一条自主消息未能确认送达，请在聊天记录里核对。',
                                         request_id=event['request_id'], is_error=True))


@dataclass(frozen=True)
class SubmissionOutcome:
    committed: bool
    media: Any = None
    remove_preview: bool = False


def settle_submission(chat, request_id, committed, media, source, *, finish_voice, mark_unsent):
    voice = isinstance(media, dict) and media.get('kind') == 'voice'
    preview = isinstance(media, dict) and not voice and not external_chat_source(source)
    # A local photo can already be durable when its completion receipt fails.
    if preview and not committed and chat is not None:
        committed = any(row.get('message_id') == request_id and row.get('role') == 'user'
                        for row in reversed(chat.store.read_incremental(chat.path)))
    if committed:
        return SubmissionOutcome(True, finish_voice(media) if voice else media)
    mark_unsent(media)
    if chat is not None and request_id:
        chat.fail_incoming([request_id], reason='submission_uncommitted')
    return SubmissionOutcome(False, remove_preview=preview)


def _incoming_rows(rows):
    unique, seen = [], set()
    for row in rows:
        mid = row.get('message_id')
        if mid and mid in seen:
            continue
        if mid:
            seen.add(mid)
        unique.append(row)
    return unique


def _save_incoming_chat_rows(chat, rows, request_id, received, history, stamp=None):
    in_history = {r.get('message_id') for r in history}
    for row in rows:
        mid = row.get('message_id') or uuid.uuid4().hex
        if mid in in_history:
            continue
        event = {'role': 'user', 'content': row['content'], 'request_id': request_id, 'message_id': mid, 'source': row.get('source'),
                 **({'time': t} if (t := received.get(mid) or stamp) else {}),
                 **({'media': chat._compact_media(row['media'])} if isinstance(row.get('media'), dict) else {})}
        chat.store.append(chat.path, event)
        in_history.add(mid)
    ids = [r.get('message_id') for r in rows]
    chat.mark_incoming_processing(ids)
    chat.commit_incoming(ids)


def _steer_events(item):
    return _incoming_rows(getattr(item, 'user_events', None) or [
        {'content': str(item), 'message_id': getattr(item, 'message_id', None),
         'media': getattr(item, 'media', None), 'source': getattr(item, 'source', None)}])


def commit_steer(chat, item, request_id):
    with saving():
        received = {r.get('message_id'): r.get('time')
                    for r in chat.store.read_incremental(f'{chat.cfg.id}/incoming-submissions.jsonl')
                    if r.get('state') == 'received'}
        _save_incoming_chat_rows(chat, _steer_events(item), request_id, received, chat.store.read(chat.path))
    if callable(complete := getattr(item, 'complete', None)):
        complete(True)


def accept_steer(chat, item, request_id, *, defer=False):
    events = _steer_events(item)
    if events:
        chat.set_reply_route(chat.reply_route_for_user(events[-1]))
    if not defer:
        commit_steer(chat, item, request_id)
    context = chat._user_content(str(item), getattr(item, 'media', None), events)
    if extra := getattr(item, 'runtime_context', None):
        context = [*context, {'type': 'text', 'text': extra}] if isinstance(context, list) else f'{context}\n\n{extra}'
    return {'role': 'user', 'content': context}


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
        if autonomy or not chat.turn.reply_row_saved:
            raise RequestFailed('Private note could not be saved.') from exc
        turn_output(chat, autonomy)(ChatOutput('这次心笺未能保存，聊天回复已保留。', is_error=True))


def _publish_send_reply(chat, reply, request_id, autonomy, opening_turn, processing_batch, message_ids):
    turn = chat.turn
    with saving():
        if not isinstance(reply, str):
            raise EmptyReplyError('接口没有返回文字回复；本次保留预留费用。')
        reply = separate_heart(chat.turn, reply)
        if not reply.strip() and not (autonomy and turn.has_private_update) and not (
                autonomy and chat.tool_mode and (turn.tool_summaries or turn.tool_stop_reason or turn.autonomy_step_limited)):
            if (autonomy or not chat.tool_mode or turn.force_reply
                    or not (turn.sent_messages or turn.silent_chosen or turn.reply_later_called
                            or turn.interaction_reply_ids or turn.tool_stop_reason)):
                raise EmptyReplyError('接口没有返回文字回复；本次保留预留费用。')
            turn.reply_displayed, reply = True, ''
        if autonomy and reply.strip():
            turn.autonomy_reply_delivered = True
        if not autonomy and not turn.reply_displayed:
            parts = ([p for p in split_bubbles(reply) if isinstance(p, str) and p.strip()] or [reply]
                     if (chat.cfg.tools or {}).get('split_bubbles', True) else [reply])
            turn.reply_request_id, turn.reply_bubbles = request_id, []
            for idx, part in enumerate(parts):
                event = {'role': 'assistant', 'content': part, 'request_id': request_id, 'origin': 'reply',
                         'message_id': uuid.uuid4().hex, **turn.memory_ref_fields(),
                         **(turn.heart_fields() if idx == len(parts) - 1 else {}),
                         **({'regeneration_parent_message_id': turn.regeneration_parent_message_id}
                            if turn.regeneration_parent_message_id else {})}
                try:
                    append_reply(chat, event)
                except (OSError, UserError):
                    if turn.reply_bubbles and turn.heart_fields():
                        turn.reply_row_saved = True
                        _commit_private_note(chat, request_id, False, message_ids)
                    raise
                if 'heart_note' in event:
                    turn.delivered_heart = event['heart_note']
                turn.reply_bubbles.append(event)
            turn.reply_message_id, turn.reply_row_saved = turn.reply_bubbles[-1]['message_id'], True
        if turn.has_private_update and not turn.autonomy_interrupted and not chat.user_stop.is_set():
            _commit_private_note(chat, request_id, autonomy, message_ids)
    if opening_turn:
        chat.opening_pending = False
    if not autonomy:
        chat.history, chat.rounds = chat.recent()
        if processing_batch:
            state, latest_id, _ = turn.resolve_outcome(reply, message_ids=message_ids, stopped=chat.user_stop.is_set())
            record_processing(chat, processing_batch, state, read_message_id=latest_id)
    return reply


def emit_reply_bubbles(chat, output):
    if not chat.turn.reply_displayed and not external_chat_source(getattr(chat, 'reply_source', None)):
        for event in chat.turn.reply_bubbles:
            output(SavedBubble(chat.cfg.name, event))


def _refresh_history(chat):
    try:
        chat.history, chat.rounds = chat.recent()
    except UserError:
        pass


def create_virtual_card(chat, sender, kind, fields, client_action_id=None):
    card = build_card(kind, fields, sender)
    cid = normalize_client(client_action_id)
    if cid and (existing := next((r for r in reversed(chat.store.read(chat.path))
                                  if r.get('client_action_id') == cid and isinstance(r.get('virtual_card'), dict)), None)):
        prior = identity_fields(existing['virtual_card'])
        if any(prior.get(k) != v for k, v in card.items() if k != 'status'):
            raise VirtualCardError('这次重试的卡片内容变了，请重新发送。', 'This retry has different card content.')
        return existing, False
    mid, is_char = uuid.uuid4().hex, semantic_role(sender) == 'character'
    row = {'role': 'assistant' if is_char else 'user', 'content': card_text(card, mid, user_name(chat.cfg), chat.cfg.name),
           'message_id': mid, 'origin': 'reply' if is_char else 'card', 'virtual_card': card,
           **({'client_action_id': cid} if cid else {})}
    chat.store.append(chat.path, row)
    _refresh_history(chat)
    return row, True


def act_on_virtual_card(chat, actor, message_id, action):
    if not isinstance(message_id, str) or not MESSAGE_ID_RE.fullmatch(message_id):
        raise VirtualCardError('无效的消息。', 'The message id is invalid.')
    if not isinstance(action, str):
        raise VirtualCardError('这个操作无效。', 'This card action is invalid.')
    index, row = chat_interactions.message_record(chat, message_id)
    card = row.get('virtual_card')
    if not isinstance(card, dict) or card.get('type') not in ('transfer', 'gift'):
        raise VirtualCardError('找不到这张虚拟卡片。', 'That virtual card was not found.')
    if not can_apply(card, actor, action):
        if semantic_role(card.get('sender')) == semantic_role(actor) and semantic_role(card.get('recipient')) != semantic_role(actor):
            raise VirtualCardError('这张卡片要等对方处理。', 'This card is addressed to the other person.')
        raise VirtualCardError('现在不能这样处理这张卡片。', 'This card can no longer be changed that way.')
    updated = {**identity_fields(card), 'status': next_status(card, action)}
    content = card_text(updated, message_id, user_name(chat.cfg), chat.cfg.name)
    is_char = semantic_role(actor) == 'character'
    event = {'role': 'assistant' if is_char else 'user', 'message_id': uuid.uuid4().hex, 'time': now(),
             'content': event_text(updated, message_id, action, actor, user_name(chat.cfg), chat.cfg.name),
             'origin': 'reply' if is_char else 'card', 'virtual_card_event': event_payload(updated, message_id, action, actor)}
    chat.store.update_record(chat.path, index, {'virtual_card': updated, 'content': content}, append=event)
    _refresh_history(chat)
    return updated, event, content


def card_action(chat, arguments):
    try:
        args = decode_tool_arguments(arguments)
    except (ValueError, TypeError):
        args = None
    if (not isinstance(args, dict) or set(args) != {'message_id', 'action'}
            or not isinstance(args.get('message_id'), str) or not isinstance(args.get('action'), str)):
        return 'card_action needs a message_id and an action. Nothing was changed.', '被拒绝', 'card_action'
    try:
        with saving():
            updated, event, content = act_on_virtual_card(chat, 'assistant', args['message_id'], args['action'])
    except (VirtualCardError, UserError) as exc:
        return f'{getattr(exc, "en", exc)} Nothing was changed.', '被拒绝', 'card_action'
    if callable(cb := getattr(chat, 'virtual_card_changed', None)):
        cb(args['message_id'], updated, content)
    ((chat.bg.on_message if chat.turn.autonomy and chat.bg else None) or chat.output)(SavedBubble(chat.cfg.name, event))
    return (f'Updated the virtual card {args["message_id"]} with {args["action"]}. '
            f'Result message_id={event["message_id"]}. No real money or property moved.', '成功', 'card_action')


def virtual_card_context(chat):
    return card_context(chat.history_events, chat.cfg.name, user_name(chat.cfg))


def _prepare_attachment(chat, args, capture_payload):
    if 'file' in args:
        try:
            snap = chat.attachment_reader(args['file'])
        except (OSError, ValueError, UserError):
            return None, ('The Lab file was rejected or could not be copied safely; nothing was sent. '
                          'Use an ordinary supported file inside your own Lab, no larger than 5 MB.', '被拒绝', 'send_message')
    elif capture_payload is not None:
        try:
            from veil.chat.attachment_utils import inspect_attachment
            meta = inspect_attachment(capture_payload.filename, capture_payload.data)
            snap = {**{k: meta[k] for k in ('name', 'mime', 'view', 'size')}, 'data': capture_payload.data}
        except ValueError:
            return None, ('The captured image could not be validated; nothing was sent.', '被拒绝', 'send_message')
    else:
        return None, None
    try:
        saved = chat.attachment_saver(snap)
    except (OSError, ValueError, UserError):
        return None, ('The attachment was rejected or could not be saved safely; nothing was sent.', '被拒绝', 'send_message')
    if not isinstance(saved, dict):
        label = 'captured image' if capture_payload is not None else 'Lab file'
        return None, (f'The {label} could not be saved as an attachment; nothing was sent.', '出错', 'send_message')
    return saved, None


def send_message(chat, arguments, request_id, tool_call_id=None, split=True):
    reject = lambda msg: (msg, '被拒绝', 'send_message')
    try:
        args = arguments.copy() if isinstance(arguments, dict) else json.loads(arguments)
    except (ValueError, TypeError):
        args = None
    if not isinstance(args, dict):
        return reject('send_message requires non-empty text inside a JSON object.')
    if isinstance(args.get('text'), str):
        args['text'] = separate_heart(chat.turn, args['text'])
    allowed = {'text', 'done', 'reply_to'} | ({'voice'} if chat.voice is not None else set())
    if callable(chat.attachment_saver):
        allowed |= {'capture_ref'} | ({'file'} if callable(chat.attachment_reader) else set())
    quote = _quote_target(chat, args['reply_to']) if 'reply_to' in args else None
    if 'reply_to' in args and quote is None:
        return reject('That user message is no longer available to quote; nothing was sent.')

    card = prefix = None
    if 'transfer' in args or 'gift' in args:
        if 'transfer' in args and 'gift' in args:
            return reject('Send a transfer or a gift, not both in one call. Nothing was sent.')
        if args.get('voice') is True or 'file' in args or 'sticker' in args:
            return reject('A virtual card cannot include voice, a file, or a sticker. Nothing was sent.')
        kind = 'transfer' if 'transfer' in args else 'gift'
        try:
            card = build_card(kind, args.pop(kind), 'assistant')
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
        found = chat.sticker_library.find(pack, name) if name else None
        if not found:
            hint = sticker_module.not_found_hint(chat.sticker_library, pack, name or None)
            return reject(f'No sticker "{str(ref)[:80]}"; nothing was sent. {hint} Use the stickers tool to list a pack, and copy "pack/name" exactly.')
        marker = sticker_module.marker(found['pack'], found['name'])
        if (isinstance(args.get('text'), str) and args['text'].strip()) or 'capture_ref' in args or 'file' in args:
            prefix, _ = {'text': marker}, args.setdefault('text', '')
        else:
            args['text'] = marker

    if unknown := sorted(set(args) - allowed):
        return reject(f'send_message requires non-empty text (or supported attachments); unknown field(s): {", ".join(unknown)}.')
    if 'file' in args and 'capture_ref' in args:
        return reject('Use either file or capture_ref in one send_message call, not both.')
    if 'done' in args and type(args['done']) is not bool:
        return reject('send_message done must be a boolean (true or false).')
    if 'voice' in args and type(args['voice']) is not bool:
        return reject('send_message voice must be a boolean.')
    capture_payload = None
    if 'capture_ref' in args:
        ref = args['capture_ref']
        if not isinstance(ref, str) or not ref.strip() or len(ref) > 80:
            return reject('send_message capture_ref must be the token returned by a browsing tool.')
        if (capture_payload := chat.turn.captures.get(ref.strip())) is None:
            return reject('This capture_ref is invalid, expired, or not from the current turn; nothing was sent.')
        if args.get('voice') is True:
            return reject('A captured image cannot be sent as a voice message; nothing was sent.')
        if 'text' in args and not isinstance(args['text'], str):
            return reject('send_message text must be a string.')
    elif not isinstance(args.get('text'), str) or not args['text'].strip():
        return reject('send_message requires non-empty text (or sticker/capture_ref).')
    if 'file' in args and (not isinstance(args['file'], str) or not args['file'].strip() or len(args['file']) > 240):
        return reject('send_message file must be one Lab-relative path.')

    saved = False
    if prefix is not None:
        first = _deliver_message(chat, prefix, request_id, tool_call_id, None, card=card, include_heart=False)
        if first[1] not in ('成功', '已存在', '已暂缓'):
            return first
        saved, split = first[1] != '已存在', True
        if tool_call_id:
            tool_call_id += ':text'
    parts = (split_bubbles(args['text']) if split and (chat.cfg.tools or {}).get('split_bubbles', True)
             and not args.get('voice') and args.keys() <= {'text', 'done', 'voice'} else [])
    gate = chat.bg.message_lock if len(parts) > 1 and chat.turn.autonomy and chat.bg else None
    with (gate if gate is not None else nullcontext()):
        try:
            if len(parts) <= 1:
                if prefix is not None and quote and not _quote_target(chat, args['reply_to']):
                    return reject('That user message is no longer available to quote; nothing was sent.')
                return _deliver_message(chat, args, request_id, tool_call_id, capture_payload,
                                        reply_to=quote['message_id'] if quote else None)
            for idx, part in enumerate(parts):
                last = idx == len(parts) - 1
                piece = {'text': part, **({'done': args['done']} if last and 'done' in args else {})}
                outcome = _deliver_message(chat, piece, request_id, f'{tool_call_id}:{idx}' if tool_call_id else tool_call_id,
                                           None, include_heart=last)
                saved |= outcome[1] in ('成功', '已暂缓')
                if outcome[1] not in ('成功', '已存在', '已暂缓') or chat.turn.turn_done:
                    break
            return outcome
        finally:
            if saved:
                _commit_private_note(chat, request_id, chat.turn.autonomy, ())


def _deliver_message(chat, args, request_id, tool_call_id, capture_payload, *, print_receipt=None, reply_to=None, card=None, include_heart=True):
    text, autonomy = args.get('text', ''), chat.turn.autonomy
    bg = chat.bg if autonomy else None
    with (bg.message_lock if bg and bg.message_lock is not None else nullcontext()):
        if not print_receipt and bg and bg.should_yield and bg.should_yield():
            chat.turn.autonomy_interrupted = True
            return 'Autonomous activity yielded before sending this message; nothing was sent.', '被拒绝', 'send_message'
        run_id = bg.run_id if bg else None
        if autonomy and (not isinstance(run_id, str) or not run_id or not isinstance(tool_call_id, str) or not tool_call_id):
            return 'The current autonomous wake or tool-call identifier is missing; nothing was sent.', '被拒绝', 'send_message'
        pending, key = getattr(chat, '_held_autonomy_messages', None), (run_id, tool_call_id)
        if autonomy:
            if any(r.get('autonomy_run_id') == run_id and r.get('autonomy_tool_call_id') == tool_call_id for r in chat.store.read(chat.path)):
                chat.history, chat.rounds = chat.recent()
                return 'This message was already saved and will not be sent again.', '已存在', 'send_message'
            queued = ('Message queued in memory; not saved or delivered yet.', '已暂缓', 'send_message')
            if pending and key in pending:
                return queued
        voice_requested = args.get('voice') is True
        if voice_requested and not autonomy and external_chat_source(getattr(chat, 'reply_source', None)):
            return f'{chat.reply_source.upper()} voice is unavailable. Use text or an image.', '被拒绝', 'send_message'
        attachment, att_err = _prepare_attachment(chat, args, capture_payload)
        if att_err is not None:
            return att_err
        media = voice_failure = None
        if voice_requested:
            try:
                media = chat.voice.synthesize(text)
            except BudgetExceeded as exc:
                voice_failure = str(exc)
            except Exception as exc:
                from veil.chat.voice_output import VoiceError
                if not isinstance(exc, VoiceError):
                    if attachment and callable(chat.attachment_discarder):
                        chat.attachment_discarder(attachment)
                    raise
                voice_failure = exc.user_message
        mid = uuid.uuid4().hex
        event = {'role': 'assistant', 'content': f'语音生成失败：{voice_failure}\n{text}' if voice_failure else text,
                 'request_id': request_id, 'origin': 'reply', 'message_id': mid, **memory_ref_fields(chat),
                 **({'regeneration_parent_message_id': p} if isinstance(p := chat.turn.regeneration_parent_message_id, str) and p else {})}
        if card is not None:
            event.update(virtual_card=card, content=card_text(card, mid, user_name(chat.cfg), chat.cfg.name))
        for k, v in (('media', media), ('attachments', [attachment] if attachment else None), ('reply_to', reply_to),
                     ('capture_source', {'source': capture_payload.source, 'summary': capture_payload.summary} if capture_payload else None)):
            if v:
                event[k] = v
        if autonomy:
            event.update(autonomy_run_id=run_id, autonomy_tool_call_id=tool_call_id)
            from veil.tools.tool_groups import origin_note
            from veil.tools.tool_aliases import canonical_tool_name
            if note := origin_note(chat.turn.tool_summaries, lambda name: canonical_tool_name(chat.tool_aliases, name)):
                event['autonomy_origin'] = note
        output = (bg.on_message if bg else None) or chat.output
        if print_receipt:
            event.update(print_receipt=True, print_proof_id=print_receipt)
        elif include_heart and (fields := chat.turn.heart_fields()):
            if autonomy:
                record_experience(chat.store, chat.cfg, {'kind': 'heart', 'id': 'heart', 'time': fields['heart_note_time'], 'heart_note': fields['heart_note']})
                chat.turn.delivered_heart = fields['heart_note']
            if not autonomy or fields['heart_note']:
                event.update(fields)
        if not print_receipt and autonomy and (pending or (bg and callable(bg.composing_active) and bg.composing_active())):
            chat._held_autonomy_messages = pending = {} if pending is None else pending
            pending[key] = event, output
            return queued
        _save_prepared_message(chat, event, output)
    if voice_failure:
        return f'Voice generation failed: {voice_failure} The message was sent as text instead.', '成功', 'send_message（语音失败，已发文字）'
    result = (identity_text(f'Sent a virtual {card["type"]} to {{user_name}}. message_id={mid}. '
                            'It is an in-chat gesture, not real money or property.', chat.cfg)
              if card is not None else 'Sent as a voice message.' if media else 'Sent.')
    if args.get('done') is True and (not autonomy or (bg and bg.is_glance)):
        chat.turn.turn_done = chat.turn.message_turn_done = True
        result += ' Your turn ends here.'
    return result, '成功', 'send_message'


def _read_reply_later(chat):
    path = chat.store.root / chat.cfg.id / 'reply-later.json'
    try:
        saved = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(saved, dict) or any(not isinstance(saved.get(k, []), list) for k in ('pending', 'wake_log')):
            raise ValueError('invalid reply-later ledger')
        return saved
    except FileNotFoundError:
        return {'pending': [], 'wake_log': []}
    except (OSError, ValueError) as exc:
        raise UserError('定时回复记录读不到，原记录未改动。') from exc


def reply_later(chat, arguments):
    try:
        args = decode_tool_arguments(arguments)
    except (ValueError, TypeError):
        args = None
    if chat.turn.force_reply:
        return identity_text('reply_later is unavailable because {user_name} requested an actual reply now.', chat.cfg), '被拒绝', 'reply_later'
    path = f'{chat.cfg.id}/reply-later.json'
    if isinstance(args, dict) and args.get('cancel') is True and set(args) == {'cancel'}:
        try:
            saved = _read_reply_later(chat)
        except UserError as exc:
            return str(exc), '出错', 'reply_later'
        dropped = 0
        for row in saved.get('pending', []):
            if isinstance(row, dict) and row.get('state') == 'pending':
                row['state'], dropped = 'cancelled_by_peter', dropped + 1
        if dropped:
            chat.store.replace(path, saved)
        if chat.turn.reply_later_called:
            chat.turn.reply_later_called = False
            if not chat.turn.message_turn_done and not chat.turn.silent_chosen:
                chat.turn.turn_done = False
        return (f'Cancelled {dropped} pending reply_later reminder(s).' if dropped else 'No reply_later is pending.'), '成功', 'reply_later'
    if (not isinstance(args, dict) or set(args) - {'minutes', 'at', 'note'}
            or not isinstance(args.get('note'), str) or not args['note'].strip() or (('minutes' in args) == ('at' in args))):
        return 'Give exactly one of minutes or at, plus a non-empty note.', '被拒绝', 'reply_later'
    current = datetime.now().astimezone()
    try:
        if 'minutes' in args:
            if type(args['minutes']) is not int or args['minutes'] < 1:
                raise ValueError
            due = current + timedelta(minutes=args['minutes'])
        else:
            due = datetime.fromisoformat(args['at'])
            due = (due.replace(tzinfo=current.tzinfo) if due.tzinfo is None else due).astimezone()
    except (ValueError, TypeError, OverflowError):
        return 'The reply_later time is invalid.', '被拒绝', 'reply_later'
    tcfg = chat.cfg.tools or {}
    max_hours = int(tcfg.get('reply_later_max_hours', 24))
    if due <= current or due > current + timedelta(hours=max_hours):
        return f'reply_later must be in the future and no more than {max_hours} hours away.', '被拒绝', 'reply_later'
    try:
        saved = _read_reply_later(chat)
    except UserError as exc:
        return str(exc), '出错', 'reply_later'
    rows = [x for x in saved.get('pending', []) if isinstance(x, dict)]
    max_pending, max_def = int(tcfg.get('reply_later_max_pending', 3)), int(tcfg.get('reply_later_max_deferrals', 2))
    if sum(x.get('state') == 'pending' for x in rows) >= max_pending:
        return f'At most {max_pending} reply_later reminders may be pending at once.', '被拒绝', 'reply_later'
    batch = chat.turn.reply_later_batch or uuid.uuid4().hex
    if sum(x.get('batch_id') == batch for x in rows) >= max_def:
        return f'The same message batch may be postponed at most {max_def} times.', '被拒绝', 'reply_later'
    rows.append({'id': uuid.uuid4().hex, 'batch_id': batch, 'due': due.isoformat(), 'note': args['note'].strip(),
                 'created_at': current.isoformat(), 'state': 'pending',
                 'reply_route': chat.turn.reply_route or [None], 'reply_origin': chat.turn.reply_origin})
    chat.store.replace(path, {'pending': rows, 'wake_log': saved.get('wake_log', [])})
    chat.turn.reply_later_called = True
    if not chat.turn.autonomy:
        chat.turn.turn_done = True
    return f'Reminder saved for {due.isoformat()}.', '成功', 'reply_later'


def stay_silent(chat):
    if chat.turn.autonomy:
        if chat.turn.reply_later_batch:
            return 'No reply sent. You can continue your autonomous activity.', '成功', 'stay_silent'
        return 'stay_silent needs an incoming chat message.', '被拒绝', 'stay_silent'
    if chat.turn.force_reply:
        return identity_text('{user_name} pressed Request Reply, so this turn needs actual message text.', chat.cfg), '被拒绝', 'stay_silent'
    chat.turn.silent_chosen = chat.turn.turn_done = True
    return 'Staying silent. Your turn ends here.', '成功', 'stay_silent'


def _pending_reply_later(chat, cancel=False):
    try:
        saved = _read_reply_later(chat)
    except UserError:
        return None, None
    pending = [x for x in saved.get('pending', []) if isinstance(x, dict) and x.get('state') == 'pending']
    if not pending:
        return None, None
    if cancel:
        for row in pending:
            row['state'] = 'cancelled_by_request_reply'
        chat.store.replace(f'{chat.cfg.id}/reply-later.json', saved)
    return 'Pending reply_later choices from earlier turns:\n' + '\n'.join(f"- due {r.get('due')}: {r.get('note')}" for r in pending), pending[-1]


def pending_reply_later_context(chat, cancel=False):
    return _pending_reply_later(chat, cancel)[0]


def _chat_processing(chat):
    users = {r['message_id']: r.get('request_id') for r in chat.history_events if r.get('role') == 'user' and not r.get('recalled')}
    latest = {}
    for row in chat.store.read(f'{chat.cfg.id}/{PROCESSING_LOG}'):
        if (batch := row.get('batch_id')) and not batch.startswith('reply_later:'):
            latest[batch] = {**latest.get(batch, {}), **row}
    for batch, row in reversed(latest.items()):
        mid = next((k for k in (row.get('message_ids') or [batch]) if k in users), None)
        rid = row.get('request_id')
        if mid or (rid and rid in users.values()):
            yield {**row, 'request_id': users.get(mid) or rid or batch}


def _failed_chat_batch(chat, request_id):
    return next((r for r in _chat_processing(chat) if request_id and r['request_id'] == request_id and r['state'] in ('failed', 'pending')), None)


def latest_read_message_id(chat):
    read_id = next((r.get('read_message_id') for r in reversed(chat.store.read(f'{chat.cfg.id}/{PROCESSING_LOG}')) if r.get('read_message_id')), None)
    return read_id if read_id and any(r.get('message_id') == read_id for r in chat.history_events) else None


def unresolved_chat_notice(chat):
    latest = next((r for r in reversed(chat.history_events) if r.get('role') == 'user'), None)
    if not latest or latest.get('recalled'):
        return None
    rid = latest.get('request_id') or latest['message_id']
    if not (row := _failed_chat_batch(chat, rid)):
        return None
    if row['state'] == 'failed':
        return rid, row.get('reason') or '上一轮未完成回复。'
    has_reply = any(m.get('role') == 'assistant' and m.get('request_id') == rid for m in chat.history_events)
    return rid, ('上一轮生成时服务中断，已发出的消息保留。' if has_reply else '上一轮回复在生成中被中断，没有完成。')


def reconcile_reply_later(chat):
    try:
        saved = _read_reply_later(chat)
    except UserError:
        return
    rows = [r for r in saved.get('pending', []) if isinstance(r, dict) and r.get('state') == 'claimed']
    if not rows:
        return
    last = {r['batch_id']: r.get('state') for r in chat.store.read(f'{chat.cfg.id}/{PROCESSING_LOG}') if isinstance(r, dict) and r.get('batch_id')}
    stamp = now()
    for row in rows:
        batch = f'reply_later:{row.get("id")}'
        state = last.get(batch)
        if state not in ('replied', 'failed', 'silent', 'reply_later'):
            state = 'failed'
            record_processing(chat, batch, state, request_id=batch, reason='进程中断，未完成投递')
        row.update(state=state, finished_at=stamp)
    chat.store.replace(f'{chat.cfg.id}/reply-later.json', saved)


def resume_input_is_current(chat, task):
    rid = task.get('request_id')
    if not rid:
        return True
    history = chat_interactions.chat_rows(chat)
    rows = {r['message_id']: r for r in history[chat.session_start:] if r.get('role') == 'user' and r.get('request_id') == rid}
    if any(r.get('recalled') for r in rows.values()):
        return False
    processing = chat.store.read(f'{chat.cfg.id}/{PROCESSING_LOG}')
    batch = next((r.get('batch_id') for r in reversed(processing) if r.get('request_id') == rid and r.get('state') == 'failed'), None)
    if not batch:
        return bool(rows) or not any(r.get('request_id') == rid and r.get('role') == 'user' for r in history[:chat.session_start])
    orig = next((r['message_ids'] for r in processing if r.get('batch_id') == batch and r.get('message_ids')), ())
    return bool(rows) and {k for k in orig if k} <= rows.keys()


def resume_problem(chat, task):
    created = datetime.fromisoformat(task['created_at'])
    if any(r['request_id'] == task.get('request_id') and r['state'] == 'replied' and datetime.fromisoformat(r['at']) >= created
           for r in _chat_processing(chat)):
        return 'reply_delivered'
    return None if resume_input_is_current(chat, task) else 'input_removed'


def resume_receipt(chat, task, output, reply=None, *, terminal=None):
    if terminal is None:
        if batch := _failed_chat_batch(chat, task.get('request_id')):
            record_processing(chat, batch['batch_id'], 'replied')
            chat.paused_tasks.cancel_paused_task('reply_delivered', request_id=batch['request_id'])
        emit_reply_bubbles(chat, output)
        return
    prefix = '自动续跑失败' if terminal['status'] == 'exhausted' else '自动续跑已停止'
    reason = str(terminal.get('failure_reason') or terminal.get('cancel_reason') or '').strip()
    output(ChatOutput(prefix + '，这条消息没有完成。' + (f'原因：{reason}' if reason else ''),
                      request_id=terminal.get('request_id') or None, is_error=True))


def claim_due_reply_later(chat):
    saved, current = _read_reply_later(chat), datetime.now().astimezone()
    wakes = [s for s in saved.get('wake_log', []) if isinstance(s, str) and _same_local_day(s, current)]
    daily, controller = int((chat.cfg.tools or {}).get('reply_later_daily_wakes', 20)), chat.autonomy_controller
    for row in saved.get('pending', []):
        if not isinstance(row, dict) or row.get('state') != 'pending':
            continue
        try:
            due = datetime.fromisoformat(row['due']).astimezone()
        except (ValueError, TypeError, KeyError):
            continue
        if controller and controller.quiet_enabled() and (bounds := controller._quiet_bounds(due)):
            due, row['due'] = bounds[1], bounds[1].isoformat()
        if due > current:
            continue
        if len(wakes) >= daily:
            return {'daily_cap': current.date().isoformat()}
        row['state'] = 'claimed'
        saved['wake_log'] = [*wakes, current.isoformat()][-100:]
        chat.store.replace(f'{chat.cfg.id}/reply-later.json', saved)
        batch_id = f'reply_later:{row.get("id")}'
        record_processing(chat, batch_id, 'pending', request_id=batch_id)
        return row
    return None


def _same_local_day(stamp, current):
    try:
        return datetime.fromisoformat(stamp).astimezone().date() == current.date()
    except ValueError:
        return False


def _finish_reply_later(chat, due, state, reason=''):
    batch_id = f'reply_later:{due.get("id")}'
    record_processing(chat, batch_id, state, request_id=batch_id, reason=reason)
    try:
        saved = _read_reply_later(chat)
    except UserError:
        return batch_id
    for row in saved.get('pending', []):
        if isinstance(row, dict) and row.get('id') == due.get('id'):
            row.update(state=state, finished_at=now(), **({'reason': str(reason)[:500]} if reason else {}))
            chat.store.replace(f'{chat.cfg.id}/reply-later.json', saved)
            break
    return batch_id


def latest_reply_message_id(chat):
    return next((r.get('message_id') for r in reversed(chat.history_events)
                 if r.get('role') == 'assistant' and r.get('origin') == 'reply' and not r.get('recalled')), None)


def request_reply(chat, queued, output):
    if 'last_reply' in queued and latest_reply_message_id(chat) != queued['last_reply']:
        return
    try:
        pending_later, deferred = _pending_reply_later(chat, cancel=True)
        current_req = next((r.get('request_id') for r in reversed(chat.history_events) if r.get('role') == 'user' and not r.get('recalled')), None)
        failed = _failed_chat_batch(chat, current_req)
        cp = chat.investigation.read()
        resume = bool(current_req and cp and cp.get('request_id') == current_req and cp.get('status') in ('active', 'interrupted'))
        chat.send(
            identity_text('{user_name} pressed Request Reply.', chat.cfg),
            persist_user=False, force_reply=True, allow_auto_resume=False,
            reply_route=deferred.get('reply_route', [deferred.get('reply_source')]) if deferred else chat.reply_route_for_request(current_req),
            reply_origin=deferred.get('reply_origin') if deferred else current_req,
            retry_of_request_id=failed.get('request_id') if failed else current_req if resume else None,
            extra_context='\n\n'.join(x for x in (
                identity_text('{user_name} pressed Request Reply: she wants an actual reply now.', chat.cfg), pending_later) if x))
        emit_reply_bubbles(chat, output)
        if failed:
            record_processing(chat, failed['batch_id'], 'replied')
            chat.paused_tasks.cancel_paused_task('reply_delivered', request_id=failed['request_id'])
    except (TooLong, RequestFailed, UserError) as exc:
        output(ChatOutput(getattr(exc, 'chat_message', str(exc)), is_error=True))


def interrupted_wake(chat, reply, output, text, event_id):
    if not (chat.user_stop.is_set() and not str(reply or '').strip() and not chat.turn.reply_row_saved):
        return False
    if entry := chat.user_notices.record_timeline(text, kind='interrupted_wake', event_id=event_id):
        (chat.publish_timeline if callable(getattr(chat, 'publish_timeline', None)) else lambda e: output(ChatOutput(e['content'])))(entry)
        chat.history, chat.rounds = chat.recent()
    return True


def reply_later_due(chat, due, output):
    batch_id = due.get('batch_id')
    try:
        later = pending_reply_later_context(chat)
        reply = chat.send(
            'A reply_later reminder became due.', persist_user=False, reply_later_batch=batch_id,
            reply_route=due.get('reply_route', [due.get('reply_source')]), reply_origin=due.get('reply_origin'),
            extra_context=f"Your reply_later reminder is due now. Your note: {due.get('note')}\n" + (later or ''))
        failure = None
    except (TooLong, RequestFailed, UserError) as exc:
        reply, failure = None, exc
    if interrupted_wake(chat, reply, output, '系统通知：定时回复唤醒被用户打断，未发出回复。',
                        f'interrupted:reply:{batch_id}' if batch_id else None):
        _finish_reply_later(chat, due, 'failed', reason='用户叫停')
        return
    if failure:
        rid = _finish_reply_later(chat, due, 'failed', reason=str(failure))
        output(ChatOutput(str(failure), request_id=rid, is_error=True))
    else:
        state, _, reason = chat.turn.resolve_outcome(reply, stopped=chat.user_stop.is_set(), require_delivery=True)
        rid = _finish_reply_later(chat, due, state, reason)
        if reason:
            output(ChatOutput(reason, request_id=rid, is_error=True))
        elif state == 'replied':
            emit_reply_bubbles(chat, output)
