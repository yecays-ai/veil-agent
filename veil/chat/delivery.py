"""Commit prepared replies once, then publish them immediately or after the turn."""
from contextlib import suppress

from veil import interaction
from veil.chat import message_actions, processing, reply_text
from veil.chat.turn import turn_output
from veil.core.agent_types import (
    RequestFailed,
    SavedBubble,
    UserError,
    external_chat_source,
    now,
)
from veil.system.ledger_recovery import saving


def discard_message(chat, event):
    if event.get('media'):
        chat.voice.discard(event['media'])
    if event.get('attachments') and callable(chat.attachment_discarder):
        chat.attachment_discarder(event['attachments'][0])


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
            turn.recorded_heart = event['heart_note']
        turn.sent_messages.append(event)
    return bool(channel)


def _append_local_reply(chat, event):
    event.setdefault('time', now())
    with chat.store.mutex:
        # Check at the same commit point for final replies and immediate bubbles.
        if chat.turn.reply_current:
            try:
                if not chat.turn.reply_current():
                    raise UserError('回复依据已变化，未发送旧回复。')
            except (ValueError, TypeError) as exc:
                raise UserError('无法核对回复依据，已停止发送。') from exc
        if not external_chat_source(event.get('source')) and interaction.relationship_state(chat)['user']['blocked']:
            event['delivery_rejected'] = 'blocked'
        replaced = chat.turn.regeneration_replaced_ids
        if not replaced or not event.get('regeneration_parent_message_id') or not processing.replaceable_reply(event):
            chat.store.append(chat.path, event)
            return
        rows = processing.chat_rows(chat)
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
    message_actions.retire_changed_sources(chat, replaced=replaced)
    if callable(removed := getattr(chat, 'message_removed', None)):
        removed([rows[i] for i in indexes])


def save_message(chat, event, output=None, *, track=True):
    with saving():
        try:
            save = append_reply if track else _append_local_reply
            # QQ projection is already a delivery receipt; care recovery reads that same event.
            if event.get('care_refs') and (track or not external_chat_source(event.get('source'))):
                from veil.life.life_care import save_bubble
                projected = save_bubble(chat, event, save)
            else:
                projected = save(chat, event)
        except BaseException as exc:
            if not external_chat_source(event.get('source')):
                discard_message(chat, event)
            if not track or chat.turn.autonomy or not isinstance(exc, (OSError, UserError)):
                raise
            detail = str(exc) if isinstance(exc, UserError) else '请检查本机存储。'
            if chat.turn.sent_since_input or chat.turn.pending_bubbles:
                raise RequestFailed('只保存了部分回复。' + detail) from exc
            raise RequestFailed('回复未能保存。' + detail) from exc
        else:
            if 'autonomy_run_id' in event or 'virtual_card' in event:
                chat.history, chat.rounds = chat.recent()
            if projected:
                return
            if output is None:
                chat.turn.pending_bubbles.append(event)
            else:
                output(SavedBubble(chat.cfg.name, event))


def publish_reply(chat, reply, opening_turn):
    turn = chat.turn
    with saving():
        if not turn.autonomy:
            sent = turn.bubbles_since_input
            parts = reply_text.split_bubbles(reply, chat.cfg.tools, sent=sent)
            if parts:
                if not _save_text(chat, parts):
                    reply = '\n'.join(turn.bubbles_since_input)
            elif sent:
                reply = sent[-1]
        if turn.has_private_update and not turn.autonomy_interrupted and not chat.user_stop.is_set():
            reply_text.commit_private_note(chat, turn.request_id, turn.input_message_ids)
    if opening_turn:
        chat.opening_pending = False
    if not turn.autonomy:
        chat.history, chat.rounds = chat.recent()
        processing.finish_processing(chat)
    return reply


def _save_text(chat, parts):
    turn = chat.turn
    try:
        for index, part in enumerate(parts):
            if chat.user_stop.is_set():
                return False
            event = turn.reply_event(part, turn.request_id)
            if index == len(parts) - 1:
                event.update(turn.heart_fields())
            save_message(chat, event)
        return True
    except RequestFailed as exc:
        emit_reply_bubbles(chat, turn_output(chat))
        if turn.sent_since_input:
            reply_text.commit_private_note(chat, turn.request_id, turn.input_message_ids)
        with suppress(UserError):
            chat.history, chat.rounds = chat.recent()
        processing.finish_processing(chat, failure=str(exc))
        raise


def emit_reply_bubbles(chat, output):
    pending, chat.turn.pending_bubbles = chat.turn.pending_bubbles, []
    for event in pending:
        output(SavedBubble(chat.cfg.name, event))
