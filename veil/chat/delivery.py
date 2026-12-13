from veil.core.character_config import identity_fields, semantic_role, user_name
"""Publish messages and cards, and own the tools that defer or skip a reply."""
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
import json
import re
import signal
import uuid

from veil.chat.bubble_split import split_bubbles
from veil.core.agent_types import identity_text, BudgetExceeded, ChatOutput, EmptyReplyError, UserError, now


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
    def background_turn(self, run_id, *, gate=None, is_composing=None, should_yield=None,
                        approval=None, on_message=None, glance_steps=None):
        """Bind the delivery policy for one background turn; keep queued bubbles after exit."""
        deferred = []
        bindings = {
            'autonomy_run_id': run_id,
            'autonomy_message_output': self.output if on_message is None else on_message,
            'autonomy_deferred_thoughts': deferred,
        }
        if gate is not None:
            bindings.update(autonomy_message_lock=gate, autonomy_composing_active=is_composing,
                            autonomy_should_yield=should_yield)
        if approval is not None:
            # Only explicit deliveries reach the user; thoughts and the final activity note do not.
            bindings.update(output=lambda *_: None, approval=approval)
        if glance_steps is not None:
            bindings.update(glance_mode=True, glance_tool_limit=glance_steps)
        previous = {key: getattr(self, key) for key in bindings}
        vars(self).update(bindings)
        try:
            yield deferred
        finally:
            vars(self).update(previous)
            self.autonomy_mode = False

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
        if callable(getattr(getattr(self, 'profile', None), 'invalidate_evidence_cache', None)):
            self.profile.invalidate_evidence_cache()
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
            if 'autonomy_run_id' in event:
                self.history, self.rounds = self.recent()
            output(ChatOutput(f'{self.cfg.name}: {event["content"]}', event.get('media'),
                              event['message_id'], event['request_id'], event.get('memory_refs'),
                              event.get('attachments'), reply_to=event.get('reply_to')))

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

    def _steer_events(self, item):
        return getattr(item, 'user_events', None) or [
            {'content': str(item), 'message_id': getattr(item, 'message_id', None),
             'media': getattr(item, 'media', None), 'source': getattr(item, 'source', None)}]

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

    def commit_steer(self, item, request_id):
        events = self._steer_events(item)
        with saving():
            in_history = {row.get('message_id') for row in self.store.read(self.path)}
            received = {row.get('message_id'): row.get('time')
                        for row in self.store.read(f'{self.cfg.id}/incoming-submissions.jsonl')
                        if row.get('state') == 'received'}
            for row in events:
                event = {'role': 'user', 'content': row['content'], 'request_id': request_id,
                         'message_id': row.get('message_id') or uuid.uuid4().hex, 'source': row.get('source')}
                if received.get(event['message_id']):
                    event['time'] = received[event['message_id']]
                row_media = row.get('media')
                if isinstance(row_media, dict):
                    event['media'] = self._compact_media(row_media)
                if event['message_id'] not in in_history:
                    self.store.append(self.path, event)
                    in_history.add(event['message_id'])
            self.mark_incoming_processing([row.get('message_id') for row in events])
            self.commit_incoming([row.get('message_id') for row in events if row.get('message_id')])
        complete = getattr(item, 'complete', None)
        if callable(complete):
            complete(True)
        # Ticket 142: Lan wrote again, so Peter has a fresh 10 messages to answer her.
        self.send_message_count = 0

    def _publish_send_reply(self, reply, usage, request_id, tool_summaries, autonomy,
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
            if not self.tool_mode:
                reservation, prompt, completion, cached, sent_bytes, usage_status, *rest = usage
                self.budget.settle(reservation, rest[0] if rest else self.cfg, prompt, completion, cached, input_bytes=sent_bytes,
                                   tolerate_over_bound=True, usage_status=usage_status)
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
            if not self.autonomy_mode and self.send_message_count >= 9:
                return (identity_text('You may send at most 10 messages since {user_name} last wrote. A card with words is two '
                        'messages, so nothing was sent; its tool call remains in the conversation context.', self.cfg),
                        '被拒绝', 'send_message')
            first = self._commit_assistant_card(card, request_id, tool_call_id, done=False)
            if first[1] not in ('成功', '已存在'):
                return first
            return self.send_message(json.dumps(rest, ensure_ascii=False), request_id,
                                     f'{tool_call_id}:text' if tool_call_id else tool_call_id)
        if rest:
            if set(rest) - {'done'} or type(rest.get('done', False)) is not bool:
                return 'A virtual card is its own message. Nothing was sent.', '被拒绝', 'send_message'
        return self._commit_assistant_card(card, request_id, tool_call_id, done=args.get('done') is True)

    def _commit_assistant_card(self, card, request_id, tool_call_id, done=False):
        from veil.life.virtual_cards import card_text

        autonomy = self.autonomy_mode
        if not autonomy:
            if self.send_message_count >= 10:
                return (identity_text('You may send at most 10 messages since {user_name} last wrote. This card was not sent; its tool call '
                        'remains in the conversation context so you can continue in a later turn.', self.cfg),
                        '被拒绝', 'send_message')
            self.send_message_count += 1
        gate = self.autonomy_message_lock if autonomy else None
        with gate if gate is not None else nullcontext():
            if autonomy and self.autonomy_should_yield and self.autonomy_should_yield():
                self.autonomy_interrupted = True
                return 'Autonomous activity yielded before sending this card; nothing was sent.', '被拒绝', 'send_message'
            if autonomy and callable(self.autonomy_composing_active) and self.autonomy_composing_active():
                thought = (card.get('note') or card.get('content') or card.get('kind') or 'virtual card').strip()[:300]
                if thought:
                    self.autonomy_deferred_thoughts.append(thought)
                return (identity_text('{user_name} is composing a message right now, so this message was held instead of interrupting her. '
                        'Your brief thought was kept in your autonomous record for after she finishes.', self.cfg)), '已暂缓', 'send_message'
            rows = self.store.read(self.path) if autonomy else []
            run_id = self.autonomy_run_id if autonomy else None
            if autonomy and (not isinstance(run_id, str) or not run_id or
                             not isinstance(tool_call_id, str) or not tool_call_id):
                return 'The current autonomous wake or tool-call identifier is missing; nothing was sent.', '被拒绝', 'send_message'
            if autonomy:
                existing = next((row for row in rows
                                 if row.get('autonomy_run_id') == run_id
                                 and row.get('autonomy_tool_call_id') == tool_call_id), None)
                if existing:
                    self.history, self.rounds = self.recent()
                    return 'This card was already saved and will not be sent again.', '已存在', 'send_message'
            message_id = uuid.uuid4().hex
            content = card_text(card, message_id, user_name(self.cfg), self.cfg.name)
            event = {'role': 'assistant', 'content': content, 'request_id': request_id,
                     'origin': 'reply', 'message_id': message_id,
                     **memory_ref_fields(self),
                     'virtual_card': card}
            regeneration_parent = getattr(self, 'regeneration_parent_message_id', None)
            if isinstance(regeneration_parent, str) and regeneration_parent:
                event['regeneration_parent_message_id'] = regeneration_parent
            if autonomy:
                event.update({'autonomy_run_id': run_id, 'autonomy_tool_call_id': tool_call_id})
            with saving():
                self.store.append(self.path, event)
                self.delivered_heart = event.get('heart_note')
                self.sent_messages.append(content)
                self.sent_message_ids.append(message_id)
                self.history, self.rounds = self.recent()
                output = self.autonomy_message_output if autonomy else None
                (output or self.output)(ChatOutput(
                    f'{self.cfg.name}: {content}', message_id=message_id, request_id=request_id,
                    memory_refs=getattr(self, 'turn_memory_refs', []), virtual_card=card))
        result = (identity_text(f'Sent a virtual {card["type"]} to {{user_name}}. message_id={message_id}. '
                  'It is an in-chat gesture, not real money or property.', self.cfg))
        if done and not autonomy:
            self.turn_done = True
            self.message_turn_done = True
            result += ' Your turn ends here.'
        elif not autonomy and self.send_message_count >= 10:
            self.turn_done = True
            self.message_turn_done = True
            result += (identity_text(' That was your 10th message since {user_name} last wrote, so your turn ends here. '
                       'Anything unsaid can wait for her next message.', self.cfg))
        return result, '成功', 'send_message'

    def create_virtual_card(self, sender, kind, fields, client_action_id=None):
        """Save one card from Lan or from a caller that is not inside send_message."""
        from veil.life.virtual_cards import build_card, card_text, client_action_id as normalize_client

        client_action_id = normalize_client(client_action_id)
        if client_action_id:
            existing = next((row for row in reversed(self.store.read(self.path))
                             if row.get('client_action_id') == client_action_id
                             and isinstance(row.get('virtual_card'), dict)), None)
            if existing:
                return existing, False
        card = build_card(kind, fields, sender)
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
        self.store.update_record(self.path, index, {'virtual_card': updated, 'content': content})
        event_id = uuid.uuid4().hex
        payload = event_payload(updated, message_id, action, actor)
        event = {'role': 'assistant' if semantic_role(actor) == 'character' else 'user',
                 'content': event_text(updated, message_id, action, actor, user_name(self.cfg), self.cfg.name),
                 'message_id': event_id, 'origin': 'reply' if semantic_role(actor) == 'character' else 'card',
                 'virtual_card_event': payload}
        self.store.append(self.path, event)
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
        # Never plan more bubbles than the send limit still allows, or the tail would be dropped.
        room = 10 if self.autonomy_mode else 10 - self.send_message_count
        parts = split_bubbles(args.get('text'), limit=room)
        return parts if len(parts) > 1 else None

    def send_message(self, arguments, request_id, tool_call_id=None, split=True):
        try:
            args = json.loads(arguments)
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
                        outcome = self.send_message(json.dumps(piece, ensure_ascii=False), request_id,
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
                if not self.autonomy_mode and self.send_message_count >= 9:
                    return (identity_text('You may send at most 10 messages since {user_name} last wrote. A sticker with words is two '
                            'messages, so nothing was sent; its tool call remains in the conversation context.', self.cfg),
                            '被拒绝', 'send_message')
                first = self.send_message(json.dumps({'sticker': sticker_ref}, ensure_ascii=False), request_id,
                                          tool_call_id)
                if first[1] not in ('成功', '已存在', '已暂缓'):
                    return first
                return self.send_message(json.dumps(rest, ensure_ascii=False), request_id,
                                         f'{tool_call_id}:text' if tool_call_id else tool_call_id)
            args = {**args, 'text': sticker_module.marker(found['pack'], found['name'])}
            del args['sticker']
            arguments = json.dumps(args, ensure_ascii=False)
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
        return self._deliver_message(args, arguments, request_id, tool_call_id, capture_payload,
                                     reply_to=quote['message_id'] if quote else None)

    def _deliver_message(self, args, arguments, request_id, tool_call_id, capture_payload, *, print_receipt=None, reply_to=None):
        text = args.get('text', '')
        autonomy = self.autonomy_mode
        if not autonomy and not print_receipt:
            if self.send_message_count >= 10:
                return (identity_text('You may send at most 10 messages since {user_name} last wrote. This message was not sent; its tool call '
                        'remains in the conversation context so you can continue in a later turn.', self.cfg),
                        '被拒绝', 'send_message')
            self.send_message_count += 1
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
                queued = ('The message is queued until the user finishes composing; do not send it again.',
                          '已暂缓', 'send_message')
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
        if args.get('done') is True and not autonomy:
            self.turn_done = True
            self.message_turn_done = True
            result += ' Your turn ends here.'
        elif not autonomy and not print_receipt and self.send_message_count >= 10:
            # Ticket 142: the 10th message closes the turn instead of letting later sends bounce.
            self.turn_done = True
            self.message_turn_done = True
            result += (identity_text(' That was your 10th message since {user_name} last wrote, so your turn ends here. '
                       'Anything unsaid can wait for her next message.', self.cfg))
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
