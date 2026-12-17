"""Publish messages and cards, and own the tools that defer or skip a reply."""
from veil.core.character_config import identity_fields, semantic_role, user_name
from contextlib import contextmanager, nullcontext
from decimal import Decimal
from datetime import datetime, timedelta
import json
import re
import signal
from threading import current_thread, main_thread
import uuid

from veil.chat.bubble_split import split_bubbles
from veil.core.agent_types import identity_text, RequestFailed, TooLong, BudgetExceeded, ChatOutput, EmptyReplyError, UserError, now


def read_receipts(chat):
    receipts = {}
    for row in chat.store.read_incremental(f'{chat.cfg.id}/message-processing.jsonl'):
        for message_id in row.get('viewed_message_ids', ()):
            receipts.setdefault(message_id, row['time'])
    return receipts


def project_open_read_receipts(chat, history, events):
    """A new human reply closes the earlier run of outgoing messages."""
    from veil.life.life_state import local_time_label
    receipts = read_receipts(chat) if events else {}
    reader = user_name(chat.cfg)
    for event, message in reversed(list(zip(events, history))):
        if event.get('recalled'):
            continue
        if event['role'] == 'user':
            break
        if event['role'] == 'assistant' and event.get('origin') == 'reply':
            seen = receipts.get(event.get('message_id'))
            status = f'Read by {reader} at {local_time_label(seen)}' if seen else f'Unread by {reader}'
            message['content'] += f'\n[{status}]'


def record_read_receipts(chat, message_ids):
    if (not isinstance(message_ids, list) or not 1 <= len(message_ids) <= 100
            or any(not isinstance(mid, str) or not 1 <= len(mid) <= 100 for mid in message_ids)):
        raise UserError('无效的已读消息。')
    visible = {row.get('message_id') for row in chat.history_events
               if row.get('role') == 'assistant' and row.get('origin') == 'reply' and not row.get('recalled')}
    new = (set(message_ids) & visible) - read_receipts(chat).keys()
    if new:
        chat.store.append(f'{chat.cfg.id}/message-processing.jsonl', {'viewed_message_ids': sorted(new)})


@contextmanager
def saving():
    if current_thread() is not main_thread():
        yield
        return
    # Once a reply is available, finish saving before honoring Ctrl+C.
    interrupted = []
    previous = signal.signal(signal.SIGINT, lambda *_: interrupted.append(True))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
    if interrupted:
        raise KeyboardInterrupt


def memory_ref_fields(chat):
    """Ticket 353: the memories a reply was given and how each was chosen, for the recall panel."""
    refs = list(getattr(chat, 'turn_memory_refs', []) or [])
    kinds = getattr(chat, 'turn_memory_kinds', {}) or {}
    fields = {'memory_refs': refs}
    labelled = {key: kinds[key] for key in refs if isinstance(kinds.get(key), str)}
    if labelled:
        fields['memory_ref_kinds'] = labelled
    return fields


def read_reply_later(chat):
    path = chat.store.root / chat.cfg.id / 'reply-later.json'
    try:
        saved = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(saved, dict) or any(not isinstance(saved.get(key, []), list)
                                              for key in ('pending', 'wake_log')):
            raise ValueError('invalid reply-later ledger')
        return saved
    except FileNotFoundError:
        return {'pending': [], 'wake_log': []}
    except (OSError, ValueError) as exc:
        raise UserError('定时回复记录读不到，原记录未改动。') from exc


class MessageDelivery:
    def _heart_fields(self):
        note = getattr(self, 'heart_note', None)
        return {} if note is None else {'heart_note': note, 'heart_note_time': self.heart_note_time}

    def separate_heart(self, text):
        """Strip private output before splitting, speech or delivery, even on truncation."""
        if not isinstance(text, str) or ('<heart' not in text.lower() and '</heart' not in text.lower()):
            return text
        def extract(match):
            if getattr(self, 'heart_enabled', False):
                if match['clear']:
                    self.heart_note = ''
                elif match['end'] and match['body'].strip():
                    self.heart_note = match['body'].strip()[:1200]
                else:
                    return ''
                self.heart_note_time = now()
            return ''
        # Some responses mix the clear token with a closing tag. Keep that private too.
        return re.sub(r'<heart\b(?:(?P<clear>\s*/>(?:[^<]*?</heart\s*>)?)|[^>]*>(?P<body>.*?)(?:(?P<end></heart\s*>)|\Z)|[^>]*\Z)|</heart\s*>',
                      extract, text, flags=re.I | re.S).strip()

    @contextmanager
    def background_turn(self, run_id, *, hub=None, should_yield=None,
                        approval=None, on_message=None, glance_steps=None):
        """Bind the delivery policy for one background turn; keep queued bubbles after exit."""
        bindings = {
            'autonomy_run_id': run_id,
            'autonomy_message_output': self.output if on_message is None else on_message,
        }
        if hub is not None:
            bindings.update(autonomy_message_lock=hub.cond, autonomy_composing_active=hub.is_user_composing,
                            autonomy_should_yield=should_yield)
        if approval is not None:
            # Only explicit deliveries reach the user; thoughts and the final activity note do not.
            bindings.update(output=lambda *_: None, approval=approval)
        if glance_steps is not None:
            bindings.update(glance_mode=True, glance_tool_limit=glance_steps)
        previous = {key: getattr(self, key) for key in bindings}
        vars(self).update(bindings)
        try:
            if hub is not None:
                with hub.cond:
                    hub.autonomy_busy = True
            yield
        finally:
            vars(self).update(previous)
            self.autonomy_mode = False
            if hub is not None:
                with hub.cond:
                    hub.autonomy_busy = False
                    hub.autonomy_interrupted.clear()

    def is_replaced_reply(self, row):
        return bool(getattr(self, 'regeneration_parent_message_id', None)
                    and row.get('message_id') in getattr(self, 'regeneration_replaced_ids', ()))

    def publish_own_recall(self, row):
        callback = getattr(self, 'message_recalled', None)
        if callable(callback):
            callback(row)

    def quote_target(self, reference):
        if not isinstance(reference, str):
            return None
        message_id = reference.removeprefix('chat:')
        return next((row for row in self._chat_rows()
                     if row.get('message_id') == message_id and row.get('role') == 'user'
                     and not row.get('recalled')), None)

    @staticmethod
    def replaceable_reply(row):
        return row.get('role') == 'assistant' and not any(
            row.get(key) for key in ('print_receipt', 'virtual_card', 'virtual_card_event', 'recalled'))

    def regeneration_has_reply(self):
        return any(self.replaceable_reply(row) and row.get('request_id') == self._turn_recall_request_id
                   for row in self._chat_rows())

    def prepare_regeneration(self, message_id):
        rows = self._chat_rows()
        if message_id not in {row.get('message_id') for row in self.history_events}:
            raise UserError('这条消息不在当前对话中，请重新打开菜单后再试。')
        positions = {row['message_id']: index for index, row in enumerate(rows)}
        selected_index = positions.get(message_id)
        if selected_index is None:
            raise UserError('找不到这条消息，请重新打开菜单后再试。')
        selected = rows[selected_index]
        request_id = selected.get('request_id')
        if not self.replaceable_reply(selected) or not isinstance(request_id, str):
            raise UserError(identity_text('这条 {character_name} 回复无法重新生成。', self.cfg))
        turn_indexes = [index for index, row in enumerate(rows)
                        if self.replaceable_reply(row) and row.get('request_id') == request_id]
        if not turn_indexes or any((row.get('role') == 'user' or self.replaceable_reply(row))
                                   and index > max(turn_indexes)
                                   and row.get('request_id') != request_id
                                   for index, row in enumerate(rows)):
            raise UserError(identity_text('只能重新生成最近一轮 {character_name} 回复。', self.cfg))
        first = min(turn_indexes)
        parent_message_id = selected.get('regeneration_parent_message_id')
        if parent_message_id is not None:
            # A recorded parent that is gone (Lan deleted it) must not fall back to an
            # older turn: finish_regeneration would then replace this reply.
            user_index = next((index for index, row in enumerate(rows[:first])
                               if row.get('role') == 'user'
                               and row.get('message_id') == parent_message_id), None)
            if user_index is None:
                raise UserError('这轮回复对应的用户消息已删除，无法重新生成。')
        else:
            user_indexes = [index for index, row in enumerate(rows[:first])
                            if row.get('role') == 'user' and row.get('request_id') == request_id]
            user_index = user_indexes[-1] if user_indexes else None
        if user_index is None and any(rows[index].get('autonomy_run_id') for index in turn_indexes):
            # Autonomous messages answer no user request.
            raise UserError(identity_text('{character_name} 自己主动发的消息无法重新生成。', self.cfg))
        if user_index is None:
            # Regenerated replies written before the parent ID was recorded use
            # a fresh request ID. The nearest preceding user is the original turn.
            user_index = next((index for index in range(first - 1, -1, -1)
                               if rows[index].get('role') == 'user'), None)
        if user_index is None:
            raise UserError('找不到这轮回复对应的用户消息。')
        user = dict(rows[user_index])
        user['user_events'] = [dict(row) for row in rows
                               if row.get('role') == 'user'
                               and (row.get('message_id') == user['message_id']
                                    or user.get('request_id')
                                    and row.get('request_id') == user['request_id'])]
        user['content'] = '\n'.join(row['content'] for row in user['user_events'])
        removed = [rows[index]['message_id'] for index in turn_indexes]
        self.regeneration_replaced_ids = frozenset(removed)
        self.regeneration_release_refs = [ref for index in turn_indexes
                                          for ref in (rows[index].get('memory_refs') or []) if isinstance(ref, str)]
        # The user input is re-added once; confirmed receipts and other messages stay visible.
        expression_ids = {row['message_id'] for row in user['user_events']}
        if not any(row.get('message_id') in expression_ids for row in self.model_history_events):
            raise UserError('找不到这轮回复对应的上下文。')
        omitted = expression_ids | self.regeneration_replaced_ids
        kept = [(row, message) for row, message in zip(self.model_history_events, self.history)
                if row.get('message_id') not in omitted]
        self.model_history_events = [row for row, _ in kept]
        self.history = [message for _, message in kept]
        return user, removed

    def finish_regeneration(self, message_ids):
        rows = self._chat_rows()
        selected = set(message_ids)
        indexes = [index for index, row in enumerate(rows) if row['message_id'] in selected]
        if len(indexes) != len(selected):
            raise UserError('重新生成的旧回复记录已变化；新回复已保存，旧回复仍保留。')
        self.store.remove_records(self.path, indexes)
        self.history, self.rounds = self.recent()
        by_id = {row['message_id']: row for row in rows if row['message_id'] in selected}
        return [by_id[message_id] for message_id in message_ids]

    def _discard_prepared_message(self, event):
        if event.get('media'):
            self.voice.discard(event['media'])
        if event.get('attachments') and callable(self.attachment_discarder):
            self.attachment_discarder(event['attachments'][0])

    def _save_prepared_message(self, event, output, *, track=True):
        with saving():
            try:
                self.store.append(self.path, event)
            except BaseException:
                self._discard_prepared_message(event)
                raise
            if track:
                self.delivered_heart = event.get('heart_note')
                self.sent_messages.append(event['content'])
                self.sent_message_ids.append(event['message_id'])
            if 'autonomy_run_id' in event or 'virtual_card' in event:
                self.history, self.rounds = self.recent()
            output(ChatOutput(f'{self.cfg.name}: {event["content"]}', event.get('media'),
                              event['message_id'], event['request_id'], event.get('memory_refs'),
                              event.get('attachments'), reply_to=event.get('reply_to'),
                              virtual_card=event.get('virtual_card')))

    def note_context_read_failure(self, label, exc):
        """Tell lan once when saved context cannot be read; the current chat still goes through."""
        failures = self.__dict__.setdefault('_context_read_failures', {})
        if exc is None:
            failures.pop(label, None)
            return ''
        if failures.get(label) == str(exc):
            return ''
        failures[label] = str(exc)
        self.output(ChatOutput(f'{label}读不出来，这一轮先不带这部分信息：{exc}', is_error=True))
        return ''

    def cancel_autonomy_messages(self):
        pending = getattr(self, '_held_autonomy_messages', None)
        if not pending:
            return False
        events = tuple(pending.values())
        pending.clear()
        for event, _ in events:
            self._discard_prepared_message(event)
        return True

    def flush_autonomy_messages(self):
        """Commit queued messages once on the chat thread, never by replaying their tools."""
        pending = getattr(self, '_held_autonomy_messages', None)
        while pending:
            key = next(iter(pending))
            event, output = pending.pop(key)
            try:
                self._save_prepared_message(event, output, track=False)
            except (OSError, UserError):
                self.output(ChatOutput('一条自主消息未能确认送达，请在聊天记录里核对。',
                                       request_id=event['request_id'], is_error=True))

    @staticmethod
    def _incoming_rows(rows):
        unique = []
        seen = set()
        for row in rows:
            mid = row.get('message_id')
            if mid and mid in seen:
                continue
            if mid:
                seen.add(mid)
            unique.append(row)
        return unique

    def _steer_events(self, item):
        return self._incoming_rows(getattr(item, 'user_events', None) or [
            {'content': str(item), 'message_id': getattr(item, 'message_id', None),
             'media': getattr(item, 'media', None), 'source': getattr(item, 'source', None)}])

    def accept_steer(self, item, request_id, *, commit=True):
        events = self._steer_events(item)
        if commit:
            self.commit_steer(item, request_id)
        context = self._user_content(str(item), getattr(item, 'media', None), events)
        if getattr(item, 'runtime_context', None):
            if isinstance(context, list):
                context.append({'type': 'text', 'text': item.runtime_context})
            else:
                context += '\n\n' + item.runtime_context
        return {'role': 'user', 'content': context}

    def _save_incoming_chat_rows(self, rows, request_id, received, history, stamp=None):
        in_history = {row.get('message_id') for row in history}
        for row in rows:
            mid = row.get('message_id') or uuid.uuid4().hex
            if mid in in_history:
                continue
            event = {'role': 'user', 'content': row['content'], 'request_id': request_id,
                     'message_id': mid, 'source': row.get('source')}
            # Preserve the admission time already rendered in the request; the next turn reads it back.
            if event_time := received.get(mid) or stamp:
                event['time'] = event_time
            if isinstance(row.get('media'), dict):
                event['media'] = self._compact_media(row['media'])
            self.store.append(self.path, event)
            in_history.add(mid)
        ids = [row.get('message_id') for row in rows]
        self.mark_incoming_processing(ids)
        self.commit_incoming(ids)

    def commit_steer(self, item, request_id):
        with saving():
            received = {row.get('message_id'): row.get('time')
                        for row in self.store.read(f'{self.cfg.id}/incoming-submissions.jsonl')
                        if row.get('state') == 'received'}
            self._save_incoming_chat_rows(self._steer_events(item), request_id, received, self.store.read(self.path))
        complete = getattr(item, 'complete', None)
        if callable(complete):
            complete(True)

    def _publish_send_reply(self, reply, request_id, tool_summaries, autonomy,
                            opening_turn, processing_batch, message_ids):
        with saving():
            if not isinstance(reply, str):
                raise EmptyReplyError('接口没有返回文字回复；本次保留预留费用。')
            reply = self.separate_heart(reply)
            quiet_heart = autonomy and self.heart_note is not None
            if not reply.strip() and not quiet_heart and not (autonomy and self.tool_mode and (
                    tool_summaries or self.tool_stop_reason or self.autonomy_step_limited)):
                if (autonomy or not self.tool_mode or self.force_reply
                        or not (self.sent_messages or self.silent_chosen or self.reply_later_called
                                or self.interaction_reply_ids or self.tool_stop_reason)):
                    raise EmptyReplyError('接口没有返回文字回复；本次保留预留费用。')
                self.reply_displayed = True
                reply = ''
            self.last_tool_summaries = tool_summaries
            if autonomy and isinstance(reply, str) and reply.strip():
                self.autonomy_reply_delivered = True
            if not autonomy and not self.reply_displayed:
                should_split = (self.cfg.tools or {}).get('split_bubbles', True)
                parts = ([p for p in split_bubbles(reply) if isinstance(p, str) and p.strip()] or [reply]) if should_split else [reply]
                self.last_reply_request_id = request_id
                self.last_reply_bubbles = []
                for part in parts:
                    msg_id = uuid.uuid4().hex
                    event = {'role': 'assistant', 'content': part,
                        'request_id': request_id, 'origin': 'reply',
                        'message_id': msg_id,
                        **memory_ref_fields(self), **self._heart_fields()}
                    if self.regeneration_parent_message_id:
                        event['regeneration_parent_message_id'] = self.regeneration_parent_message_id
                    self.store.append(self.path, event)
                    self.last_reply_bubbles.append((part, msg_id))
                self.last_reply_message_id = self.last_reply_bubbles[-1][1]
                self.reply_row_saved = True
            if (self.heart_note is not None and self.heart_note != self.delivered_heart
                    and (autonomy or self.reply_displayed)
                    and not self.autonomy_interrupted and not self.user_stop.is_set()):
                self._save_followup_heart(request_id, autonomy)
        return self.finish_send_delivery(reply, autonomy, opening_turn, processing_batch, message_ids)

    def _save_followup_heart(self, request_id, autonomy):
        note = {'heart_note': self.heart_note, 'time': self.heart_note_time}
        if autonomy:
            from veil.brain.recent_experiences import record_experience
            record_experience(self.store, self.cfg, {'kind': 'heart', 'id': 'heart', **note})
            return
        # A late private note belongs to its reply, not to an autonomous wake
        # or a permanent side-effect receipt. The original bubble snapshot stays as it was.
        with self.store.mutex:
            rows = self.store.read_incremental(self.path)
            for index in range(len(rows) - 1, -1, -1):
                row = rows[index]
                if row.get('request_id') == request_id and self.replaceable_reply(row):
                    self.store.update_record(self.path, index, {'heart_followup': note})
                    break

    def finish_send_delivery(self, reply, autonomy, opening_turn, processing_batch, message_ids):
        if opening_turn:
            self.opening_pending = False
        if not autonomy:
            self.history, self.rounds = self.recent()
            if processing_batch:
                state = ('replied' if self.sent_messages or self.interaction_reply_ids.intersection(message_ids)
                         or (isinstance(reply, str) and reply.strip())
                         else 'reply_later' if self.reply_later_called else 'silent')
                # A real reply or explicitly choosing silence counts as read, not a timeout or pause.
                read = state == 'replied' or (state == 'silent' and self.silent_chosen and not self.user_stop.is_set())
                latest_id = message_ids[-1] if read and message_ids else None
                record = {'batch_id': processing_batch, 'state': state, 'at': now()}
                if latest_id:
                    record['read_message_id'] = latest_id
                self.store.append(f'{self.cfg.id}/message-processing.jsonl', record)
                if latest_id:
                    self.publish_message_receipt('message_read', latest_id)
        self.autonomy_mode = False
        return reply

    def publish_message_receipt(self, kind, message_id):
        sink = getattr(self, 'message_receipt_output', None)
        if sink is not None:
            sink(ChatOutput('', message_id=message_id, receipt=kind))

    def emit_reply_bubbles(self, output, reply):
        """Emit each saved natural bubble for an ordinary assistant reply."""
        if self.reply_displayed:
            return
        bubbles = getattr(self, 'last_reply_bubbles', None) or [(reply, self.last_reply_message_id)]
        for part, msg_id in bubbles:
            output(ChatOutput(f'{self.cfg.name}: {part}', message_id=msg_id,
                              request_id=self.last_reply_request_id,
                              memory_refs=self.turn_memory_refs))

    def _send_virtual_card_message(self, args, allowed, request_id, tool_call_id):
        from veil.life.virtual_cards import VirtualCardError, build_card

        if 'transfer' in args and 'gift' in args:
            return 'Send a transfer or a gift, not both in one call. Nothing was sent.', '被拒绝', 'send_message'
        if args.get('voice') is True or 'file' in args or 'sticker' in args:
            return ('A virtual card cannot include voice, a file, or a sticker. Nothing was sent.',
                    '被拒绝', 'send_message')
        kind = 'transfer' if 'transfer' in args else 'gift'
        try:
            card = build_card(kind, args.get(kind), 'assistant')
        except VirtualCardError as exc:
            return f'{exc.en} Nothing was sent.', '被拒绝', 'send_message'
        rest = {key: value for key, value in args.items() if key not in ('transfer', 'gift')}
        has_text = isinstance(rest.get('text'), str) and rest['text'].strip()
        if has_text:
            if (not set(rest).issubset(allowed) or not isinstance(rest.get('text'), str)
                    or ('file' in rest and (not isinstance(rest['file'], str) or not rest['file'].strip()
                                            or len(rest['file']) > 240))
                    or ('done' in rest and type(rest['done']) is not bool)):
                return 'send_message arguments are invalid; nothing was sent.', '被拒绝', 'send_message'
            first = self._deliver_message({}, request_id, tool_call_id, None, card=card)
            if first[1] not in ('成功', '已存在', '已暂缓'):
                return first
            return self.send_message(rest, request_id,
                                     f'{tool_call_id}:text' if tool_call_id else tool_call_id)
        if rest:
            if set(rest) - {'done'} or type(rest.get('done', False)) is not bool:
                return 'A virtual card is its own message. Nothing was sent.', '被拒绝', 'send_message'
        return self._deliver_message(rest, request_id, tool_call_id, None, card=card)

    def create_virtual_card(self, sender, kind, fields, client_action_id=None):
        """Save one card from Lan or from a caller that is not inside send_message."""
        from veil.life.virtual_cards import VirtualCardError, build_card, card_text, client_action_id as normalize_client

        card = build_card(kind, fields, sender)
        client_action_id = normalize_client(client_action_id)
        if client_action_id:
            existing = next((row for row in reversed(self.store.read(self.path))
                             if row.get('client_action_id') == client_action_id
                             and isinstance(row.get('virtual_card'), dict)), None)
            if existing:
                prior = identity_fields(existing['virtual_card'])
                if any(prior.get(key) != value for key, value in card.items() if key != 'status'):
                    raise VirtualCardError('这次重试的卡片内容变了，请重新发送。', 'This retry has different card content.')
                return existing, False
        message_id = uuid.uuid4().hex
        content = card_text(card, message_id, user_name(self.cfg), self.cfg.name)
        row = {'role': 'assistant' if semantic_role(sender) == 'character' else 'user', 'content': content,
               'message_id': message_id, 'origin': 'reply' if semantic_role(sender) == 'character' else 'card',
               'virtual_card': card}
        if client_action_id:
            row['client_action_id'] = client_action_id
        self.store.append(self.path, row)
        try:
            self.history, self.rounds = self.recent()
        except UserError:
            pass
        return row, True

    def act_on_virtual_card(self, actor, message_id, action):
        from veil.life.virtual_cards import (MESSAGE_ID_RE, VirtualCardError, can_apply, card_text, event_payload,
                                   event_text, next_status)

        if not isinstance(message_id, str) or not MESSAGE_ID_RE.fullmatch(message_id):
            raise VirtualCardError('无效的消息。', 'The message id is invalid.')
        if not isinstance(action, str):
            raise VirtualCardError('这个操作无效。', 'This card action is invalid.')
        index, row = self.message_record(message_id)
        card = row.get('virtual_card')
        if not isinstance(card, dict) or card.get('type') not in ('transfer', 'gift'):
            raise VirtualCardError('找不到这张虚拟卡片。', 'That virtual card was not found.')
        if not can_apply(card, actor, action):
            if semantic_role(card.get('sender')) == semantic_role(actor) and semantic_role(card.get('recipient')) != semantic_role(actor):
                raise VirtualCardError('这张卡片要等对方处理。', 'This card is addressed to the other person.')
            raise VirtualCardError('现在不能这样处理这张卡片。', 'This card can no longer be changed that way.')
        updated = {**identity_fields(card), 'status': next_status(card, action)}
        content = card_text(updated, message_id, user_name(self.cfg), self.cfg.name)
        event_id = uuid.uuid4().hex
        payload = event_payload(updated, message_id, action, actor)
        event = {'role': 'assistant' if semantic_role(actor) == 'character' else 'user',
                 'content': event_text(updated, message_id, action, actor, user_name(self.cfg), self.cfg.name),
                 'message_id': event_id, 'origin': 'reply' if semantic_role(actor) == 'character' else 'card',
                 'virtual_card_event': payload}
        self.store.update_record(self.path, index, {'virtual_card': updated, 'content': content}, append=event)
        try:
            self.history, self.rounds = self.recent()
        except UserError:
            pass
        return updated, event, content

    def card_action(self, arguments):
        from veil.life.virtual_cards import VirtualCardError

        try:
            args = json.loads(arguments or '{}')
        except (ValueError, TypeError):
            args = None
        if (not isinstance(args, dict) or set(args) != {'message_id', 'action'}
                or not isinstance(args.get('message_id'), str) or not isinstance(args.get('action'), str)):
            return 'card_action needs a message_id and an action. Nothing was changed.', '被拒绝', 'card_action'
        try:
            with saving():
                updated, event, content = self.act_on_virtual_card('assistant', args['message_id'], args['action'])
        except VirtualCardError as exc:
            return f'{exc.en} Nothing was changed.', '被拒绝', 'card_action'
        except UserError as exc:
            return f'{exc} Nothing was changed.', '被拒绝', 'card_action'
        callback = getattr(self, 'virtual_card_changed', None)
        if callable(callback):
            callback(args['message_id'], updated, content)
        output = self.autonomy_message_output if self.autonomy_mode else None
        (output or self.output)(ChatOutput(
            f'{self.cfg.name}: {event["content"]}', message_id=event['message_id'],
            virtual_card_event=event['virtual_card_event']))
        return (f'Updated the virtual card {args["message_id"]} with {args["action"]}. '
                f'Result message_id={event["message_id"]}. No real money or property moved.',
                '成功', 'card_action')

    def virtual_card_context(self):
        from veil.life.virtual_cards import card_context
        return card_context(self.history_events, self.cfg.name, user_name(self.cfg))

    def _paragraph_bubbles(self, args):
        """The text of a plain message cut into one bubble per line, or None when it goes out whole."""
        if (not (self.cfg.tools or {}).get('split_bubbles', True)
                or not isinstance(args, dict)
                or any(key not in ('text', 'done')
                       and not (value is False and key == 'voice' and self.voice is not None)
                       for key, value in args.items())
                or not isinstance(args.get('done', True), bool)):
            return None
        parts = split_bubbles(args.get('text'))
        return parts if len(parts) > 1 else None

    def send_message(self, arguments, request_id, tool_call_id=None, split=True):
        try:
            args = arguments.copy() if isinstance(arguments, dict) else json.loads(arguments)
        except (ValueError, TypeError):
            args = None
        if isinstance(args, dict) and isinstance(args.get('text'), str):
            args['text'] = self.separate_heart(args['text'])
        if split:
            # A wake's paragraphs share one composing window, not one per bubble.
            gate = self.autonomy_message_lock if self.autonomy_mode else None
            with gate if gate is not None else nullcontext():
                parts = self._paragraph_bubbles(args)
                if parts:
                    # Ticket 355: each paragraph is its own message; "done" belongs to the last one.
                    outcome = None
                    for index, part in enumerate(parts):
                        last = index == len(parts) - 1
                        piece = {'text': part, **({'done': args['done']} if last and 'done' in args else {})}
                        outcome = self.send_message(piece, request_id,
                                                    f'{tool_call_id}:{index}' if tool_call_id else tool_call_id,
                                                    split=False)
                        if outcome[1] not in ('成功', '已存在', '已暂缓') or self.turn_done:
                            break
                    return outcome
        allowed = {'text', 'voice', 'done'} if self.voice is not None else {'text', 'done'}
        allowed.add('reply_to')
        if callable(self.attachment_reader) and callable(self.attachment_saver):
            allowed.add('file')
        if callable(self.attachment_saver):
            allowed.add('capture_ref')
        if self.sticker_library is not None:
            allowed.add('sticker')
        if not isinstance(args, dict):
            return 'send_message requires non-empty text inside a JSON object.', '被拒绝', 'send_message'
        quote = self.quote_target(args['reply_to']) if 'reply_to' in args else None
        if 'reply_to' in args and quote is None:
            return 'That user message is no longer available to quote; nothing was sent.', '被拒绝', 'send_message'
        if 'transfer' in args or 'gift' in args:
            return self._send_virtual_card_message(args, allowed - {'reply_to'}, request_id, tool_call_id)
        if 'sticker' in args and self.sticker_library is not None:
            # Ticket 222: a sticker is sent as the plain-text marker the chat window draws as a picture.
            if args.get('voice') is True:
                return 'A sticker cannot be sent as a voice message; nothing was sent.', '被拒绝', 'send_message'
            sticker_ref = args['sticker']
            pack_name, _, sticker_name = (sticker_ref.partition('/') if isinstance(sticker_ref, str) else ('', '', ''))
            found = self.sticker_library.find(pack_name, sticker_name) if sticker_name else None
            if not found:
                from veil.chat import stickers as sticker_module
                hint = sticker_module.not_found_hint(self.sticker_library, pack_name, sticker_name or None)
                return ('No sticker "' + str(sticker_ref)[:80] + '"; nothing was sent. ' + hint
                        + ' Use the stickers tool to list a pack, and copy "pack/name" exactly.'), '被拒绝', 'send_message'
            from veil.chat import stickers as sticker_module
            if (isinstance(args.get('text'), str) and args['text'].strip()) or 'capture_ref' in args or 'file' in args:
                # Ticket 223: a sticker is always its own bubble. Words or attachments sent with it go next.
                rest = {k: v for k, v in args.items() if k != 'sticker'}
                rest.setdefault('text', '')
                if (not set(rest).issubset(allowed) or not isinstance(rest.get('text'), str)
                        or ('file' in rest and 'capture_ref' in rest)
                        or ('file' in rest and (not isinstance(rest['file'], str) or not rest['file'].strip()
                                                or len(rest['file']) > 240))
                        or ('capture_ref' in rest and (not isinstance(rest['capture_ref'], str)
                                                       or not rest['capture_ref'].strip()
                                                       or rest['capture_ref'].strip() not in (getattr(self, '_turn_captures', None) or {})))
                        or ('done' in rest and type(rest['done']) is not bool)):
                    return 'send_message arguments are invalid; nothing was sent.', '被拒绝', 'send_message'
                first = self.send_message({'sticker': sticker_ref}, request_id,
                                          tool_call_id)
                if first[1] not in ('成功', '已存在', '已暂缓'):
                    return first
                return self.send_message(rest, request_id,
                                         f'{tool_call_id}:text' if tool_call_id else tool_call_id)
            args = {**args, 'text': sticker_module.marker(found['pack'], found['name'])}
            del args['sticker']
        if not set(args).issubset(allowed):
            unknown = sorted(set(args) - allowed)
            return f'send_message requires non-empty text (or supported attachments); unknown field(s): {", ".join(unknown)}.', '被拒绝', 'send_message'
        if 'file' in args and 'capture_ref' in args:
            return 'Use either file or capture_ref in one send_message call, not both.', '被拒绝', 'send_message'
        if 'done' in args and type(args['done']) is not bool:
            return 'send_message done must be a boolean (true or false).', '被拒绝', 'send_message'
        if 'voice' in args and type(args['voice']) is not bool:
            return 'send_message voice must be a boolean.', '被拒绝', 'send_message'
        capture_payload = None
        if 'capture_ref' in args:
            ref = args['capture_ref']
            if not isinstance(ref, str) or not ref.strip() or len(ref) > 80:
                return 'send_message capture_ref must be the token returned by a browsing tool.', '被拒绝', 'send_message'
            capture_payload = (getattr(self, '_turn_captures', None) or {}).get(ref.strip())
            if capture_payload is None:
                return ('This capture_ref is invalid, expired, or not from the current turn; nothing was sent.'), '被拒绝', 'send_message'
            if args.get('voice') is True:
                return 'A captured image cannot be sent as a voice message; nothing was sent.', '被拒绝', 'send_message'
            if 'text' in args and not isinstance(args['text'], str):
                return 'send_message text must be a string.', '被拒绝', 'send_message'
        elif ('text' not in args or not isinstance(args['text'], str) or not args['text'].strip()):
            return 'send_message requires non-empty text (or sticker/capture_ref).', '被拒绝', 'send_message'
        if 'file' in args and (not isinstance(args['file'], str) or
                               not args['file'].strip() or len(args['file']) > 240):
            return 'send_message file must be one Lab-relative path.', '被拒绝', 'send_message'
        return self._deliver_message(args, request_id, tool_call_id, capture_payload,
                                     reply_to=quote['message_id'] if quote else None)

    def _deliver_message(self, args, request_id, tool_call_id, capture_payload, *, print_receipt=None, reply_to=None, card=None):
        text = args.get('text', '')
        autonomy = self.autonomy_mode
        gate = self.autonomy_message_lock if autonomy else None
        with gate if gate is not None else nullcontext():
            if not print_receipt and autonomy and self.autonomy_should_yield and self.autonomy_should_yield():
                self.autonomy_interrupted = True
                return 'Autonomous activity yielded before sending this message; nothing was sent.', '被拒绝', 'send_message'
            rows = self.store.read(self.path) if autonomy else []
            run_id = self.autonomy_run_id if autonomy else None
            if autonomy and (not isinstance(run_id, str) or not run_id or
                             not isinstance(tool_call_id, str) or not tool_call_id):
                return 'The current autonomous wake or tool-call identifier is missing; nothing was sent.', '被拒绝', 'send_message'
            pending = getattr(self, '_held_autonomy_messages', None)
            key = (run_id, tool_call_id)
            if autonomy:
                existing = next((row for row in rows
                                 if row.get('autonomy_run_id') == run_id
                                 and row.get('autonomy_tool_call_id') == tool_call_id), None)
                if existing:
                    self.history, self.rounds = self.recent()
                    return 'This message was already saved and will not be sent again.', '已存在', 'send_message'
                queued = ('Message queued in memory; not saved or delivered yet.', '已暂缓', 'send_message')
                if pending and key in pending:
                    return queued
            voice_requested = args.get('voice') is True
            attachment_snapshot = None
            if 'file' in args:
                try:
                    attachment_snapshot = self.attachment_reader(args['file'])
                except (OSError, ValueError, UserError):
                    return ('The Lab file was rejected or could not be copied safely; nothing was sent. '
                            'Use an ordinary supported file inside your own Lab, no larger than 5 MB.',
                            '被拒绝', 'send_message')
            elif capture_payload is not None:
                try:
                    from veil.chat.attachment_utils import inspect_attachment
                    meta = inspect_attachment(capture_payload.filename, capture_payload.data)
                    attachment_snapshot = {
                        'name': meta['name'],
                        'mime': meta['mime'],
                        'view': meta['view'],
                        'size': meta['size'],
                        'data': capture_payload.data,
                    }
                except ValueError:
                    return 'The captured image could not be validated; nothing was sent.', '被拒绝', 'send_message'
            attachment = None
            if attachment_snapshot is not None:
                try:
                    attachment = self.attachment_saver(attachment_snapshot)
                    if not isinstance(attachment, dict):
                        msg = ('The captured image could not be saved as an attachment; nothing was sent.'
                               if capture_payload is not None else
                               'The Lab file could not be saved as an attachment; nothing was sent.')
                        return msg, '出错', 'send_message'
                except (OSError, ValueError, UserError):
                    return ('The attachment was rejected or could not be saved safely; nothing was sent.',
                            '被拒绝', 'send_message')
            media = None
            voice_failure = None
            if voice_requested:
                try:
                    media = self.voice.synthesize(text)
                except BudgetExceeded as exc:
                    voice_failure = str(exc)
                except Exception as exc:
                    from veil.chat.voice_output import VoiceError
                    if not isinstance(exc, VoiceError):
                        if attachment and callable(self.attachment_discarder):
                            self.attachment_discarder(attachment)
                        raise
                    voice_failure = exc.user_message
            displayed_text = (f'语音生成失败：{voice_failure}\n{text}' if voice_failure else text)
            message_id = uuid.uuid4().hex
            event = {'role': 'assistant', 'content': displayed_text,
                     'request_id': request_id, 'origin': 'reply', 'message_id': message_id,
                     **memory_ref_fields(self)}
            regeneration_parent = getattr(self, 'regeneration_parent_message_id', None)
            if isinstance(regeneration_parent, str) and regeneration_parent:
                event['regeneration_parent_message_id'] = regeneration_parent
            if card is not None:
                from veil.life.virtual_cards import card_text
                event.update(virtual_card=card, content=card_text(card, message_id, user_name(self.cfg), self.cfg.name))
            if media:
                event['media'] = media
            if attachment:
                event['attachments'] = [attachment]
            if reply_to:
                event['reply_to'] = reply_to
            if capture_payload is not None:
                event['capture_source'] = {
                    'source': capture_payload.source,
                    'summary': capture_payload.summary,
                }
            if autonomy:
                event.update({'autonomy_run_id': run_id,
                              'autonomy_tool_call_id': tool_call_id})
                from veil.tools.tool_groups import origin_note
                note = origin_note(self.last_tool_summaries, self.canonical_tool_name)
                if note:
                    event['autonomy_origin'] = note  # ticket 360: shown to the model only
            output = (self.autonomy_message_output if autonomy else None) or self.output
            if print_receipt:
                event.update(print_receipt=True, print_proof_id=print_receipt)
            else:
                event.update(self._heart_fields())
            if not print_receipt and autonomy and (pending or (callable(self.autonomy_composing_active)
                                           and self.autonomy_composing_active())):
                if pending is None:
                    pending = self._held_autonomy_messages = {}
                self.delivered_heart = event.get('heart_note')
                pending[key] = event, output
                return queued
            self._save_prepared_message(event, output)
        if voice_failure:
            return (f'Voice generation failed: {voice_failure} The message was sent as text instead.',
                    '成功', 'send_message（语音失败，已发文字）')
        result = 'Sent as a voice message.' if media else 'Sent.'
        if card is not None:
            result = identity_text(f'Sent a virtual {card["type"]} to {{user_name}}. message_id={message_id}. '
                                   'It is an in-chat gesture, not real money or property.', self.cfg)
        if args.get('done') is True and (not autonomy or self.glance_mode):
            self.turn_done = True
            self.message_turn_done = True
            result += ' Your turn ends here.'
        return result, '成功', 'send_message'

    def reply_later(self, arguments):
        try:
            args = json.loads(arguments or '{}')
        except (ValueError, TypeError):
            args = None
        if self.force_reply:
            return identity_text('reply_later is unavailable because {user_name} requested an actual reply now.', self.cfg), '被拒绝', 'reply_later'
        if isinstance(args, dict) and args.get('cancel') is True and set(args) == {'cancel'}:
            path = f'{self.cfg.id}/reply-later.json'
            try:
                saved = read_reply_later(self)
            except UserError as exc:
                return str(exc), '出错', 'reply_later'
            dropped = 0
            for row in saved.get('pending', []):
                if isinstance(row, dict) and row.get('state') == 'pending':
                    row['state'] = 'cancelled_by_peter'
                    dropped += 1
            if dropped:
                self.store.replace(path, saved)
            if self.reply_later_called:
                self.reply_later_called = False
                if not self.message_turn_done and not self.silent_chosen:
                    self.turn_done = False
            return (f'Cancelled {dropped} pending reply_later reminder(s).' if dropped
                    else 'No reply_later is pending.'), '成功', 'reply_later'
        if (not isinstance(args, dict) or set(args) - {'minutes', 'at', 'note'}
                or not isinstance(args.get('note'), str) or not args['note'].strip()
                or (('minutes' in args) == ('at' in args))):
            return 'Give exactly one of minutes or at, plus a non-empty note.', '被拒绝', 'reply_later'
        current = datetime.now().astimezone()
        try:
            if 'minutes' in args:
                if type(args['minutes']) is not int or args['minutes'] < 1:
                    raise ValueError
                due = current + timedelta(minutes=args['minutes'])
            else:
                due = datetime.fromisoformat(args['at'])
                if due.tzinfo is None:
                    due = due.replace(tzinfo=current.tzinfo)
                due = due.astimezone()
        except (ValueError, TypeError, OverflowError):
            return 'The reply_later time is invalid.', '被拒绝', 'reply_later'
        max_hours = int((self.cfg.tools or {}).get('reply_later_max_hours', 24))
        if due <= current or due > current + timedelta(hours=max_hours):
            return f'reply_later must be in the future and no more than {max_hours} hours away.', '被拒绝', 'reply_later'
        path = f'{self.cfg.id}/reply-later.json'
        try:
            saved = read_reply_later(self)
        except UserError as exc:
            return str(exc), '出错', 'reply_later'
        rows = [x for x in saved.get('pending', []) if isinstance(x, dict)]
        pending = [x for x in rows if x.get('state') == 'pending']
        if len(pending) >= int((self.cfg.tools or {}).get('reply_later_max_pending', 3)):
            return 'At most 3 reply_later reminders may be pending at once.', '被拒绝', 'reply_later'
        batch = self.reply_later_batch or uuid.uuid4().hex
        deferrals = sum(1 for x in rows if x.get('batch_id') == batch)
        if deferrals >= int((self.cfg.tools or {}).get('reply_later_max_deferrals', 2)):
            return 'The same message batch may be postponed at most 2 times.', '被拒绝', 'reply_later'
        rows.append({'id': uuid.uuid4().hex, 'batch_id': batch, 'due': due.isoformat(),
                     'note': args['note'].strip(), 'created_at': current.isoformat(), 'state': 'pending'})
        self.store.replace(path, {'pending': rows, 'wake_log': saved.get('wake_log', [])})
        self.reply_later_called = True
        if not self.autonomy_mode:
            self.turn_done = True
        return f'Reminder saved for {due.isoformat()}.', '成功', 'reply_later'

    def stay_silent(self):
        # Ticket 142: an explicit way to leave Lan on read; the program ends the turn showing nothing.
        if self.autonomy_mode:
            if self.reply_later_batch:
                return 'No reply sent. You can continue your autonomous activity.', '成功', 'stay_silent'
            return 'stay_silent needs an incoming chat message.', '被拒绝', 'stay_silent'
        if self.force_reply:
            return identity_text('{user_name} pressed Request Reply, so this turn needs actual message text.', self.cfg), '被拒绝', 'stay_silent'
        self.silent_chosen = True
        self.turn_done = True
        return 'Staying silent. Your turn ends here.', '成功', 'stay_silent'

    def pending_reply_later_context(self, cancel=False):
        try:
            saved = read_reply_later(self)
        except UserError:
            return None  # The scheduler surfaces the read failure; ordinary chat can continue.
        pending = [x for x in saved.get('pending', []) if isinstance(x, dict) and x.get('state') == 'pending']
        if not pending:
            return None
        if cancel:
            for row in pending:
                row['state'] = 'cancelled_by_request_reply'
            self.store.replace(f'{self.cfg.id}/reply-later.json', saved)
        lines = [f"- due {row.get('due')}: {row.get('note')}" for row in pending]
        return 'Pending reply_later choices from earlier turns:\n' + '\n'.join(lines)


PROCESSING_LOG = 'message-processing.jsonl'


def _chat_processing(chat):
    """Project ordinary batches onto surviving user messages in the current conversation."""
    users = {row['message_id']: row.get('request_id') for row in chat.history_events
             if row.get('role') == 'user' and not row.get('recalled')}
    latest = {}
    for row in chat.store.read(f'{chat.cfg.id}/{PROCESSING_LOG}'):
        batch = row.get('batch_id')
        if batch and not batch.startswith('reply_later:'):
            previous = latest.get(batch, {})
            latest[batch] = {**previous, **row}
    for batch, row in reversed(latest.items()):
        msg_id = next((key for key in (row.get('message_ids') or [batch]) if key in users), None)
        request_id = row.get('request_id')
        if msg_id or (request_id and request_id in users.values()):
            yield {**row, 'request_id': users.get(msg_id) or request_id or batch}


def latest_user_request(chat):
    return next((row.get('request_id') for row in reversed(chat.history_events)
                 if row.get('role') == 'user' and not row.get('recalled')), None)


def latest_reply_message_id(chat):
    return next((row.get('message_id') for row in reversed(chat.history_events)
                 if row.get('role') == 'assistant' and row.get('origin') == 'reply' and not row.get('recalled')), None)


def failed_chat_batch(chat, request_id):
    return next((row for row in _chat_processing(chat)
                 if request_id and row['request_id'] == request_id and row['state'] in ('failed', 'pending')), None)


def settle_chat_reply(chat, batch):
    if batch:
        chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}',
                          {'batch_id': batch['batch_id'], 'state': 'replied', 'at': now()})
        chat.paused_tasks.cancel_paused_task('reply_delivered', request_id=batch['request_id'])


def reply_delivered_since(chat, task):
    created = datetime.fromisoformat(task['created_at'])
    return any(row['request_id'] == task.get('request_id') and row['state'] == 'replied'
               and datetime.fromisoformat(row['at']) >= created for row in _chat_processing(chat))


def resume_input_is_current(chat, task):
    request_id = task.get('request_id')
    if not request_id:
        return True
    history = chat._chat_rows()
    rows = {row['message_id']: row for row in history[chat.session_start:]
            if row.get('role') == 'user' and row.get('request_id') == request_id}
    if any(row.get('recalled') for row in rows.values()):
        return False
    processing = chat.store.read(f'{chat.cfg.id}/{PROCESSING_LOG}')
    batch = next((row.get('batch_id') for row in reversed(processing)
                  if row.get('request_id') == request_id and row.get('state') == 'failed'), None)
    if not batch:
        return bool(rows) or not any(row.get('request_id') == request_id and row.get('role') == 'user'
                                     for row in history[:chat.session_start])
    original_ids = next((row['message_ids'] for row in processing
                         if row.get('batch_id') == batch and row.get('message_ids')), ())
    return bool(rows) and {key for key in original_ids if key} <= rows.keys()


def _announce_paused_task_terminal(chat, tasks, task_id, output):
    """Tell the user once when automatic resume ended without delivering the reply."""
    try:
        current = tasks.paused_task(task_id)
    except UserError:
        return
    if not isinstance(current, dict) or current.get('status') not in ('exhausted', 'cancelled'):
        return
    if current['status'] == 'cancelled' and (current.get('cancel_reason') == 'user_stop' or chat.user_stop.is_set()):
        return
    prefix = '自动续跑失败' if current['status'] == 'exhausted' else '自动续跑已停止'
    reason = str(current.get('failure_reason') or current.get('cancel_reason') or '').strip()
    output(ChatOutput(prefix + '，这条消息没有完成。' + (f'原因：{reason}' if reason else ''),
                      request_id=current.get('request_id') or None, is_error=True))

def paused_task_due(chat, task, output, *, runner=None):
    """Resume a paused task after cooldown recovery without replaying completed/unknown tools."""
    tasks = getattr(chat, 'paused_tasks', None)
    if tasks is None or not isinstance(task, dict):
        return
    task_id = task.get('id')
    if chat.user_stop.is_set() or tasks.is_paused_task_cancelled(task_id):
        tasks.cancel_paused_task('user_stop', task_id=task_id)
        return
    if not task.get('autonomy') and reply_delivered_since(chat, task):
        tasks.cancel_paused_task('reply_delivered', task_id=task_id)
        return
    if not task.get('autonomy') and not resume_input_is_current(chat, task):
        tasks.cancel_paused_task('input_removed', task_id=task_id)
        return
    extra = tasks.resume_context(task)
    run_id = task.get('autonomy_run_id')
    try:
        if task.get('autonomy'):
            if not run_id:
                raise UserError('这条旧续跑记录没有原自主活动编号，本次没有重放。')
            with chat.background_turn(
                    run_id, on_message=output, hub=runner.hub if runner else None,
                    should_yield=runner.should_yield if runner else None):
                pending = getattr(chat, 'pending_approvals', None)
                grant = pending.autonomy_grant_for_wake(run_id) if pending is not None else Decimal(0)
                old_cap = getattr(chat, 'autonomy_run_budget', None)
                base_cap = task.get('autonomy_base_budget')
                try:
                    with chat.budget.autonomous(chat.cfg.id, wake_id=run_id), chat.budget.granted(grant):
                        chat.autonomy_run_budget = Decimal(base_cap) + grant if base_cap is not None else None
                        chat.send(
                            task.get('input_text') or task.get('goal') or 'continue',
                            autonomy=True, persist_user=False,
                            retry_of_request_id=task.get('request_id') or None, paused_task_id=task_id,
                            extra_context=extra,
                        )
                finally:
                    chat.autonomy_run_budget = old_cap
                attempts = [row for row in chat.last_tool_summaries
                            if chat.canonical_tool_name(row.get('tool', '')) == 'send_message' and row.get('path') == 'send_message']
                if attempts and all(row.get('state') in ('被拒绝', '出错') for row in attempts) and not chat.sent_messages:
                    raise UserError('续跑尝试发送消息，但都没有送达。')
        else:
            reply = chat.send(
                task.get('input_text') or task.get('goal') or 'continue',
                persist_user=False, force_reply=True,
                retry_of_request_id=task.get('request_id') or None, paused_task_id=task_id,
                extra_context=extra,
            )
    except (TooLong, RequestFailed, UserError) as exc:
        # Keep the reason with the task, not in the conversation.
        tasks.release_resuming_paused_task(task_id, failure=exc)
        _announce_paused_task_terminal(chat, tasks, task_id, output)
    except BaseException:
        tasks.release_resuming_paused_task(task_id)
        raise
    else:
        tasks.complete_paused_task(task_id)
        if not task.get('autonomy'):
            settle_chat_reply(chat, failed_chat_batch(chat, task.get('request_id')))
            chat.emit_reply_bubbles(output, reply)


def interrupted_wake(chat, reply, output, text, event_id):
    if not (chat.user_stop.is_set() and not str(reply or '').strip() and not chat.reply_row_saved):
        return False
    entry = chat.user_notices.record_timeline(text, kind='interrupted_wake', event_id=event_id)
    if entry:
        publish = getattr(chat, 'publish_timeline', None)
        if callable(publish):
            publish(entry)
        else:
            output(ChatOutput(entry['content']))
        chat.history, chat.rounds = chat.recent()
    return True


def claim_due_reply_later(chat):
    saved = read_reply_later(chat)
    current = datetime.now().astimezone()
    wakes = []
    for stamp in saved.get('wake_log', []):
        try:
            if isinstance(stamp, str) and datetime.fromisoformat(stamp).astimezone().date() == current.date():
                wakes.append(stamp)
        except ValueError:
            continue
    daily = int((chat.cfg.tools or {}).get('reply_later_daily_wakes', 20))
    for row in saved.get('pending', []):
        if not isinstance(row, dict) or row.get('state') != 'pending':
            continue
        try:
            due = datetime.fromisoformat(row['due']).astimezone()
        except (ValueError, TypeError, KeyError):
            continue
        controller = chat.autonomy_controller
        bounds = controller._quiet_bounds(due) if controller and controller.quiet_enabled() else None
        if bounds:
            due = bounds[1]
            row['due'] = due.isoformat()
        if due > current:
            continue
        if len(wakes) >= daily:
            return {'daily_cap': current.date().isoformat()}
        row['state'] = 'claimed'
        wakes.append(current.isoformat())
        saved['wake_log'] = wakes[-100:]
        chat.store.replace(f'{chat.cfg.id}/reply-later.json', saved)
        _record_reply_later_processing(chat, row, 'pending')
        return row
    return None


def _record_reply_later_processing(chat, due, state, reason=''):
    batch_id = f'reply_later:{due.get("id")}'
    record = {'batch_id': batch_id, 'request_id': batch_id, 'state': state, 'at': now()}
    if reason:
        record['reason'] = str(reason)[:500]
    chat.store.append(f'{chat.cfg.id}/message-processing.jsonl', record)
    return batch_id


def _finish_reply_later(chat, due, state, reason=''):
    # On restart, a claimed row is reconciled from this terminal processing record.
    batch_id = _record_reply_later_processing(chat, due, state, reason)
    path = f'{chat.cfg.id}/reply-later.json'
    try:
        saved = read_reply_later(chat)
    except UserError:
        return batch_id
    for row in saved.get('pending', []):
        if isinstance(row, dict) and row.get('id') == due.get('id'):
            row['state'] = state
            row['finished_at'] = now()
            if reason:
                row['reason'] = str(reason)[:500]
            chat.store.replace(path, saved)
            break
    return batch_id


def request_reply(chat, queued, output):
    """Handle this press once, unless the in-flight turn already delivered."""
    if 'last_reply' in queued and latest_reply_message_id(chat) != queued['last_reply']:
        return
    try:
        pending_later = chat.pending_reply_later_context(cancel=True)
        current_request = latest_user_request(chat)
        failed_batch = failed_chat_batch(chat, current_request)
        checkpoint = chat.investigation.read()
        resume = bool(current_request and checkpoint and checkpoint.get('request_id') == current_request
                      and checkpoint.get('status') in ('active', 'interrupted'))
        reply = chat.send(
            identity_text('{user_name} pressed Request Reply.', chat.cfg),
            persist_user=False, force_reply=True, allow_auto_resume=False,
            retry_of_request_id=failed_batch.get('request_id') if failed_batch else current_request if resume else None,
            extra_context='\n\n'.join(x for x in (
                identity_text('{user_name} pressed Request Reply: she wants an actual reply now.', chat.cfg), pending_later) if x))
        chat.emit_reply_bubbles(output, reply)
        settle_chat_reply(chat, failed_batch)
    except (TooLong, RequestFailed, UserError) as exc:
        output(ChatOutput(getattr(exc, 'chat_message', str(exc)), is_error=True))


def reply_later_due(chat, due, output):
    batch_id = due.get('batch_id')
    try:
        later = chat.pending_reply_later_context()
        reply = chat.send(
            'A reply_later reminder became due.', persist_user=False, reply_later_batch=batch_id,
            extra_context=f"Your reply_later reminder is due now. Your note: {due.get('note')}\n" + (later or ''))
    except (TooLong, RequestFailed, UserError) as exc:
        reply = None
        failure = exc
    else:
        failure = None
    if interrupted_wake(chat, reply, output, '系统通知：定时回复唤醒被用户打断，未发出回复。',
                    f'interrupted:reply:{batch_id}' if batch_id else None):
        _finish_reply_later(chat, due, 'failed', reason='用户叫停')
        return
    if failure:
        request_id = _finish_reply_later(chat, due, 'failed', reason=str(failure))
        output(ChatOutput(str(failure), request_id=request_id, is_error=True))
    else:
        delivered = bool(str(reply or '').strip() or chat.sent_messages)
        silent = not delivered and getattr(chat, 'silent_chosen', False)
        deferred = not delivered and getattr(chat, 'reply_later_called', False)
        state = 'replied' if delivered else 'reply_later' if deferred else 'silent' if silent else 'failed'
        reason = '定时回复没有生成消息。' if state == 'failed' else ''
        request_id = _finish_reply_later(chat, due, state, reason)
        if reason:
            output(ChatOutput(reason, request_id=request_id, is_error=True))
        elif delivered:
            chat.emit_reply_bubbles(output, reply)
