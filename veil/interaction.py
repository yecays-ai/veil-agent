"""Interaction perception: committed behavior, current state and shared timeline notices."""
import json
from decimal import Decimal

from veil.chat.processing import (
    PROCESSING_LOG,
    _clean_message_id,
    _is_voice_row,
    _parse_iso,
    find_chat_row,
    is_replaced_reply,
    processing_records,
)
from veil.core.agent_types import (
    MESSAGE_ID_RE,
    UserError,
    character_can_read_chat,
    external_chat_source,
    is_shared_chat_message,
    message_id_for,
    now,
    timeline_time,
    user_name,
)
from veil.core.facts import decode_tool_arguments, wrap_untrusted_tool_data
from veil.life.life_state import local_time_label
from veil.tools.recorded_tools import recorded_tool_name

VOICE_STATES = frozenset({'transcript_viewed', 'played_partial', 'played_complete'})
USER_VOICE_EVENTS = {'voice_transcript', 'voice_played', 'voice_replayed'}
CHARACTER_VOICE_EVENTS = {'voice_listened', 'voice_replayed', 'voice_transcript_read'}
VOICE_EVENTS = USER_VOICE_EVENTS | CHARACTER_VOICE_EVENTS
MESSAGE_STATE_EVENTS = VOICE_EVENTS | {'react', 'unreact', 'favorite', 'unfavorite'}
LEDGER_EVENTS = {'wallet', 'wallet_transfer_failed', 'bookkeeping'}

# Text-only events use the same wording live, after restart and on model turns.
ACTIVITY_TEXT = {
    'typing_cancelled': '{actor} 输入后清空了草稿，未发送',
    'chat_css_cleared': '{actor} 清空了 {other} 的临时 CSS',
    'whisper_opened': '{actor} 拆开了悄悄话',
}


MESSAGE_INTERACT_TOOL = {'type': 'function', 'function': {
    'name': 'nudge',
    'description': 'React or bookmark by ID, pat, or manage your side of this chat. No account permissions.',
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['react', 'favorite', 'relationship_state', 'block', 'remark', 'signature', 'pat_text', 'pat']},
        'message_id': {'type': 'string', 'maxLength': 120, 'description': 'chat:<id> or <id>.'},
        'emoji': {'type': 'string', 'maxLength': 16, 'description': 'One emoji, or empty to remove.'},
        'favorite': {'type': 'boolean', 'description': 'False removes bookmark.'},
        'note': {'type': 'string', 'maxLength': 500, 'description': 'Bookmark reason; omit to keep.'},
        'value': {'type': 'string', 'maxLength': 200, 'description': 'Remark, signature or full pat suffix (e.g. 揉了揉{name}的脑袋). {name} means you. Empty resets.'},
        'blocked': {'type': 'boolean', 'description': 'False unblocks.'},
    }, 'required': ['action'], 'additionalProperties': False},
}}


def _clean_emoji(value):
    if value is None:
        return ''
    if not isinstance(value, str) or len(cleaned := value.strip()) > 16 or any(ord(c) < 32 for c in cleaned):
        raise UserError('表情格式无效。')
    return cleaned


def read_interactions(chat, records=None, *, message_id=None):
    return [ev
            for r in processing_records(chat, records)
            if isinstance(r, dict) and isinstance(ev := r.get('interaction'), dict) and isinstance(ev.get('kind'), str)
            and isinstance(ev.get('at'), str) and (message_id is None or ev.get('message_id') == message_id)]


RELATIONSHIP_FIELDS = {'block': 'blocked', 'remark': 'remark', 'signature': 'signature', 'pat_text': 'pat_text'}


RELATIONSHIP_ACTIONS = frozenset((*RELATIONSHIP_FIELDS, 'pat', 'relationship_state'))


def relationship_state(chat, events=None):
    state = {actor: {'blocked': False, 'remark': '', 'signature': '', 'pat_text': ''} for actor in ('user', 'character')}
    for event in read_interactions(chat) if events is None else events:
        if event['kind'] == 'relationship' and event.get('actor') in state and (field := RELATIONSHIP_FIELDS.get(event.get('action'))):
            state[event['actor']][field] = event['value']
    return state


def valid_relationship_action(body):
    action = body.get('action')
    if not isinstance(action, str):
        return False
    if action in ('relationship_state', 'pat'):
        return set(body) == {'action'}
    if action == 'block':
        return set(body) == {'action', 'blocked'} and type(body.get('blocked')) is bool
    return (action in RELATIONSHIP_FIELDS and set(body) == {'action', 'value'}
            and isinstance(body.get('value'), str) and len(body['value']) <= 200)


def relationship_action(chat, actor, body):
    if not valid_relationship_action(body) or actor not in ('user', 'character'):
        raise UserError('无效的聊天关系操作。')
    action = body['action']
    with chat.store.mutex:
        state = relationship_state(chat)
        if action == 'relationship_state':
            return state
        other = 'character' if actor == 'user' else 'user'
        event = {'kind': 'relationship', 'actor': actor, 'action': action, 'at': now()}
        if action == 'pat':
            if state[other]['blocked']:
                raise UserError('对方已拉黑你，拍一拍未送达。')
            event['value'] = state[other]['pat_text']
        else:
            field = RELATIONSHIP_FIELDS[action]
            value = body['blocked'] if action == 'block' else body['value'].strip()
            if action == 'pat_text':
                # Subject is supplied by the event, never by the editable wording.
                initiator = chat.cfg.name if actor == 'user' else user_name(chat.cfg)
                for prefix in (initiator, '你'):
                    if prefix and value.startswith(prefix):
                        value = value[len(prefix):].lstrip()
                        break
            if state[actor][field] == value:
                return state
            state[actor][field] = event['value'] = value
        event = _append_event(chat, event, emit=False)
    publish_event(chat, event)
    return state


def _append_event(chat, payload, *, offer_reply=False, emit=True):
    event = {**payload, 'at': payload.get('at') or now()}
    if (mid := event.get('message_id')) and event['kind'] in MESSAGE_STATE_EVENTS | {'whisper_opened'}:
        # The source may later be deleted. Record the actual visibility, not its text.
        event['source_readable'] = is_shared_chat_message(find_chat_row(chat, mid))
    chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', {'interaction': event})
    if emit:
        publish_event(chat, event, offer_reply=offer_reply)
    return event


def current_message_update(chat, kind, actor, mid):
    state = project_message_states(chat, read_interactions(chat, message_id=mid)).get(mid, {})
    if kind in ('react', 'unreact'):
        return {'reactions': state.get('reactions', {})}
    if kind in ('favorite', 'unfavorite'):
        if actor == 'user':
            return {'favorite': bool(state.get('favorite'))}
        return {'character_favorite': bool(state.get('character_favorite')),
                'character_favorite_note': state.get('character_favorite_note', '')}
    return {'voice_state': state.get('voice' if actor == 'user' else 'character_voice', {})}


def publish_event(chat, event, *, offer_reply=False):
    """One committed event drives state changes and the live notification."""
    if not callable(cb := getattr(chat, 'interaction_updated', None)):
        return
    kind, actor, mid = event['kind'], event.get('actor'), event.get('message_id')
    item = interaction_activity(chat, event, find_chat_row(chat, mid))
    payload = {'kind': kind, 'actor': actor, 'message_id': mid, 'activity': item, 'receipt': event}
    if kind == 'relationship':
        payload['relationship'] = relationship_state(chat)
    elif mid and kind in MESSAGE_STATE_EVENTS:
        payload.update(current_message_update(chat, kind, actor, mid))
        if kind in ('react', 'unreact'):
            payload.update(emoji=event.get('emoji'), offer_reply=offer_reply)
        if actor == 'character':
            push = kind == 'favorite' or (kind == 'react' and (chat.turn.autonomy or _is_older_message(chat, mid)))
            payload['soft_notice'] = bool(item and push)
    elif not item:
        return
    cb(payload)


def _in_cooldown(chat, kind, actor, seconds):
    current = _parse_iso(now())
    prev = next((_parse_iso(e.get('at')) for e in reversed(read_interactions(chat)) if e.get('kind') == kind and e.get('actor') == actor), None)
    return bool(prev and current and (current - prev).total_seconds() < seconds)


def _apply_voice_receipt(state, event):
    voice = state.setdefault('character_voice' if event.get('actor') == 'character' else 'voice', {'transcript_viewed': False, 'play_state': 'unplayed', 'play_count': 0})
    if event['kind'] in ('voice_transcript', 'voice_transcript_read'):
        voice['transcript_viewed'] = True
    elif event['kind'] in ('voice_replayed', 'voice_listened') or event.get('state') == 'played_complete':
        voice['play_state'] = 'complete'
        voice['play_count'] = event.get('listen_count') or max(2 if event['kind'] == 'voice_replayed' else 1, voice['play_count'] + 1)
    elif event.get('state') == 'played_partial' and voice['play_state'] != 'complete':
        voice['play_state'] = 'partial'
    return voice


def project_message_states(chat, events=None, *, targets=None):
    """Project current reactions, character favorite, and voice playback state per message_id."""
    states = {}
    for ev in (read_interactions(chat) if events is None else events):
        if not (mid := ev.get('message_id')) or (targets is not None and mid not in targets):
            continue
        kind, actor, st = ev.get('kind'), ev.get('actor'), states.setdefault(mid, {})
        if kind == 'react' and actor in ('user', 'character') and ev.get('emoji'):
            st.setdefault('reactions', {})[actor] = ev['emoji']
            st.setdefault('reaction_at', {})[actor] = ev['at']
        elif kind == 'unreact' and actor in ('user', 'character') and (rx := st.get('reactions')):
            rx.pop(actor, None)
            st['reaction_at'].pop(actor, None)
            if not rx:
                st.pop('reactions')
                st.pop('reaction_at')
        elif kind in ('favorite', 'unfavorite') and actor in ('user', 'character'):
            field = 'favorite' if actor == 'user' else 'character_favorite'
            if kind == 'favorite':
                if actor != 'user' or ev.get('announce') is not False:
                    st.setdefault(field + '_at', ev['at'])
                if actor == 'character' and 'note' in ev:
                    st['character_favorite_note'] = ev['note']
            else:
                st.pop(field + '_at', None)
                st.pop(field + '_note', None)
            st[field] = kind == 'favorite'
        elif (actor == 'user' and kind in USER_VOICE_EVENTS) or (actor == 'character' and kind in CHARACTER_VOICE_EVENTS):
            _apply_voice_receipt(st, ev)
            st['voice_at' if actor == 'user' else 'character_voice_at'] = ev['at']
    return states


def _voice_status_label(voice, reader):
    ps, viewed, count = voice.get('play_state', 'unplayed'), bool(voice.get('transcript_viewed')), int(voice.get('play_count', 0))
    if ps == 'complete':
        label = f'Voice listened to {count} times by {reader}' if count > 1 else f'Voice listened to by {reader}'
        return label + (f'; transcript viewed by {reader}' if viewed else '')
    if ps == 'partial':
        return f'Voice partially played{" and transcript viewed" if viewed else ""} by {reader}'
    return f'Voice transcript viewed by {reader}, audio not played' if viewed else ''


def message_state_text(chat, row, state, reaction_notice=None):
    reader, character = user_name(chat.cfg), chat.cfg.name
    notes = []
    field = 'voice' if row['role'] == 'assistant' else 'character_voice'
    if _is_voice_row(row) and (voice := state.get(field)):
        if label := _voice_status_label(voice, reader if field == 'voice' else character):
            at = local_time_label(state[field + '_at'], include_seconds=True)
            notes.append(f'{label}; last voice interaction at {at}')
    for actor, emoji in state.get('reactions', {}).items():
        stamp = state['reaction_at'][actor]
        if actor == 'user' and reaction_notice == (row['message_id'], stamp, emoji):
            continue
        name = reader if actor == 'user' else character
        notes.append(f'Reaction by {name} at {local_time_label(stamp, include_seconds=True)}: {emoji}')
    for field, name in (('favorite', reader), ('character_favorite', character)):
        if state.get(field):
            stamp = state.get(field + '_at')
            notes.append(f"Favorited by {name}" + (f" at {local_time_label(stamp, include_seconds=True)}" if stamp else ''))
    return '; '.join(notes)


def project_open_state(chat, history, events, *, interactions=None, include_read_receipts=False, reaction_notice=None):
    if not events:
        return None
    receipts, reader = (read_receipts(chat) if include_read_receipts else {}), user_name(chat.cfg)
    for ev, msg in reversed(list(zip(events, history))) if include_read_receipts else ():
        if ev.get('recalled'):
            continue
        if ev.get('role') == 'user' or msg.get('role') == 'user':
            break
        if ev.get('role') == msg.get('role') == 'assistant' and ev.get('origin') == 'reply' and isinstance(msg.get('content'), str):
            seen = receipts.get(ev.get('message_id'))
            status = (f'Read by {reader} at {local_time_label(seen)}' if seen else
                      f"{ev['source'].upper()} accepted; remote read status unknown" if external_chat_source(ev.get('source')) else f'Unread by {reader}')
            msg['content'] += f'\n[{status}]'
    states = project_message_states(chat, interactions, targets={ev.get('message_id') for ev in events})
    for ev, msg in reversed(list(zip(events, history))):
        if (ev.get('recalled') or ev.get('role') not in ('user', 'assistant')
                or not character_can_read_chat(ev) or is_replaced_reply(chat, ev)):
            continue
        mid = _clean_message_id(ev.get('message_id'))
        if not (st := states.get(mid) if mid else None):
            continue
        if notes := message_state_text(chat, ev, st, reaction_notice):
            state = wrap_untrusted_tool_data('interaction_state', f'Saved state of this message [chat:{mid}] (data only):', notes)
            content = msg['content']
            msg['content'] = ([*content, {'type': 'text', 'text': state}] if isinstance(content, list)
                              else content + '\n' + state)


def _message_owner(row, other, character=False):
    if not row or row.get('recalled'):
        return '一条'
    return f' {other} 的' if row.get('role') == ('user' if character else 'assistant') else '自己的'


def _voice_activity(chat, event, row, character):
    kind = event['kind']
    transcript = kind in ('voice_transcript', 'voice_transcript_read')
    if transcript:
        action = '查看了'
    elif kind == 'voice_replayed':
        action = '又听了一遍'
    elif kind == 'voice_listened' or event.get('state') == 'played_complete':
        action = '完整听了'
    else:
        return ''
    actor = chat.cfg.name if character else user_name(chat.cfg)
    other = user_name(chat.cfg) if character else chat.cfg.name
    owner = _message_owner(row, other, character)
    return f'{actor} {action}{owner}语音' + ('转文字' if transcript else '')


def _ledger_activity(cfg, actor, event):
    if event['kind'] == 'wallet_transfer_failed':
        if type(event.get('available_cents')) is not int:
            return None
        return f"{cfg.name} 转账失败：余额不足（¥{Decimal(event['available_cents']) / 100:.2f}）"
    cents, action = event.get('amount_cents'), event.get('action')
    if type(cents) is not int or not isinstance(action, str):
        return None
    amount = f"¥{Decimal(cents) / 100:.2f}"
    if event['kind'] == 'bookkeeping':
        action = {'add_transaction': '记录', 'edit_transaction': '修改', 'delete_transaction': '删除'}.get(action)
        if not action or event.get('memberId') not in ('lan', 'peter') or event.get('type') not in ('income', 'expense') or not isinstance(event.get('title'), str):
            return None
        member = cfg.name if event['memberId'] == 'peter' else user_name(cfg)
        direction = '收入' if event['type'] == 'income' else '支出'
        owner = f" {member} 的" if actor != member else "一笔"
        return f"{actor} {action}了{owner}{direction} {amount}：{event['title']}"
    action = {'reward': '奖励', 'fine': '罚款', 'save': '存入储蓄罐', 'withdraw': '取出储蓄', 'goal': '设置储蓄目标',
              'gift': '赠送', 'expense': '支出', 'owe': '记下欠款', 'owed': '记下应收',
              'edit': '修改钱包记录', 'delete': '删除钱包记录'}.get(action)
    if not action:
        return None
    return f"{actor} {action} {amount}（零花钱账户）" + (f"：{event['reason']}" if event.get('reason') else '')


def _message_activity(event, row, actor, other):
    kind = event['kind']
    character = event.get('actor') == 'character'
    if kind == 'chat_review' and character and event.get('announce'):
        return f'{actor} 正在回顾过去的聊天' + (f'（{event["period"]}）' if event.get('period') else '')
    if (character and (kind in ('unreact', 'unfavorite') or (kind == 'favorite' and not event.get('announce')))) or (
            kind == 'favorite' and event.get('announce') is False):
        return None
    owner = _message_owner(row, other, character)
    action = {'react': f'给{owner}消息贴了 {event.get("emoji", "")}', 'unreact': f'取消了在{owner}消息上的表情',
              'favorite': f'收藏了{owner}消息', 'unfavorite': f'取消收藏了{owner}消息'}.get(kind)
    return f'{actor} {action}' if action else None


def interaction_activity(chat, event, row=None):
    kind = event['kind']
    character = event.get('actor') == 'character'
    actor, other = (chat.cfg.name, user_name(chat.cfg)) if character else (user_name(chat.cfg), chat.cfg.name)
    details = {}
    if kind == 'relationship':
        action, value = event['action'], event['value']
        if action == 'pat':
            body = (value or '拍了拍{name}').replace('{name}', other)
            text = f'{actor} {body}'
            details.update(pat_actor=event['actor'], pat_body=body)
        elif action == 'block':
            text = f'{actor} 拉黑了{other}' if value else f'{actor} 解除了对{other}的拉黑'
        else:
            field = {'remark': f'{other} 的备注', 'signature': '自己的个性签名', 'pat_text': '自己的拍一拍文案'}[action]
            text = f'{actor} 修改了{field}：{value or "（已清空）"}'
    elif kind in LEDGER_EVENTS:
        text = _ledger_activity(chat.cfg, actor, event)
        if kind == 'wallet' and event.get('action') == 'reward' and event.get('id'):
            details['notice_id'] = 'wallet-' + event['id']
    elif kind in VOICE_EVENTS:
        text = _voice_activity(chat, event, row, character)
    elif kind in ACTIVITY_TEXT:
        text = ACTIVITY_TEXT[kind].format(actor=actor, other=other)
        if kind != 'whisper_opened':
            details['optional_interaction'] = True
    else:
        text = _message_activity(event, row, actor, other)
        details['optional_interaction'] = True
    if text:
        target = event.get('message_id') if row and not row.get('recalled') else None
        if event.get('message_id') and not target:
            text += '（原消息已不可用）'
        return {'text': text, 'time': event['at'], 'message_id': target, **details}


def recent_interaction_activity(chat, *, after='', exclude=None, interaction_events=None, chat_events=None, for_model=False):
    cutoff, events = _parse_iso(after), []
    for ev in (read_interactions(chat) if interaction_events is None else interaction_events):
        if ev.get('actor') not in ('character', 'user'):
            continue
        if ev['kind'] == 'react' and ev['actor'] == 'user' and (ev.get('message_id'), ev['at'], ev.get('emoji')) == exclude:
            continue
        if cutoff is None or ((at := _parse_iso(ev['at'])) is not None and at > cutoff):
            events.append(ev)
    targets = {ev['message_id'] for ev in events if ev.get('message_id')}
    rows = {}
    if targets:
        source = chat.store.read_incremental(chat.path) if chat_events is None else chat_events
        rows = {mid: r for r in source if not r.get('deleted') and (mid := message_id_for(r)) in targets}
    if for_model:
        events = [ev for ev in events if not is_replaced_reply(chat, ev)
                  and (not ev.get('message_id') or
                       (character_can_read_chat(source) and not source.get('delivery_rejected')
                        if (source := rows.get(ev['message_id'])) is not None else ev.get('source_readable') is True))]
    return [item for e in events if (item := interaction_activity(chat, e, rows.get(e.get('message_id'))))]


def model_interaction_timeline(chat, *, after='', exclude=None, chat_events=None, interaction_events=None):
    items = recent_interaction_activity(chat, after=after, exclude=exclude, for_model=True,
                                        chat_events=chat_events, interaction_events=interaction_events)
    return [{'role': 'system', 'origin': 'interaction_activity',
             'time': item['time'], 'content': item['text']
                        + (f" [chat:{item['message_id']}]" if item['message_id'] else ''),
             **({'notice_id': item['notice_id']} if 'notice_id' in item else {})} for item in items]


def _interaction_source(chat, mid):
    row = find_chat_row(chat, mid)
    if is_shared_chat_message(row) and row.get('role') in ('user', 'assistant') and not is_replaced_reply(chat, row):
        return row


def record_user_reaction(chat, message_id, emoji):
    if not (mid := _clean_message_id(message_id)):
        raise UserError('无效的消息标识。')
    cleaned = _clean_emoji(emoji)
    with chat.store.mutex:
        row = _interaction_source(chat, mid)
        if not row:
            raise UserError('这条消息无法添加表情回应。')
        events = read_interactions(chat, message_id=mid)
        reactions = project_message_states(chat, events).get(mid, {}).get('reactions', {})
        current = reactions.get('user', '')
        offer_reply = False
        if not cleaned or cleaned == current:
            if not current:
                return reactions
            event = _append_event(chat, {'kind': 'unreact', 'actor': 'user', 'message_id': mid, 'emoji': current}, emit=False)
            reactions.pop('user', None)
        else:
            prior = any(e['kind'] == 'react' and e.get('actor') == 'user' for e in events)
            event = _append_event(chat, {'kind': 'react', 'actor': 'user', 'message_id': mid, 'emoji': cleaned}, emit=False)
            offer_reply = row['role'] == 'assistant' and not current and not prior
            reactions['user'] = cleaned
    publish_event(chat, event, offer_reply=offer_reply)
    return reactions


def record_user_favorite_event(chat, message_id, favorite):
    mid = _clean_message_id(message_id)
    with chat.store.mutex:
        if not _interaction_source(chat, mid) or type(favorite) is not bool:
            raise UserError('Invalid message or favorite state.')
        current = project_message_states(chat, read_interactions(chat, message_id=mid)).get(mid, {}).get('favorite', False)
        if current == favorite:
            return favorite
        event = _append_event(chat, {'kind': 'favorite' if favorite else 'unfavorite', 'actor': 'user', 'message_id': mid}, emit=False)
    publish_event(chat, event)
    return favorite


def record_voice_state(chat, message_id, state):
    if not (mid := _clean_message_id(message_id)) or state not in VOICE_STATES:
        raise UserError('无效的语音状态。')
    with chat.store.mutex:
        if not _is_voice_row(row := _interaction_source(chat, mid)) or row['role'] != 'assistant':
            raise UserError('找不到对应的语音消息。')
        message = project_message_states(chat, read_interactions(chat, message_id=mid)).get(mid, {})
        voice = message.get('voice', {})
        event = {'actor': 'user', 'message_id': mid}
        if state == 'transcript_viewed':
            if voice.get('transcript_viewed'):
                return voice
            event['kind'] = 'voice_transcript'
        else:
            if state == 'played_partial' and voice.get('play_state') in ('partial', 'complete'):
                return voice
            event.update(kind='voice_replayed' if voice.get('play_state') == 'complete' else 'voice_played', state=state)
        event = _append_event(chat, event, emit=False)
        voice = _apply_voice_receipt(message, event)
    publish_event(chat, event)
    return voice


def record_character_voice_listen(chat, message_id, media_id, request_id, tool_call_id, *, replay=False, transcript=False):
    mid, media_id = _clean_message_id(message_id), str(media_id or '')
    if not mid or not MESSAGE_ID_RE.fullmatch(media_id) or not all(isinstance(v, str) and v for v in (request_id, tool_call_id)):
        return False
    with chat.store.mutex:
        row = _interaction_source(chat, mid)
        if not _is_voice_row(row) or row['role'] != 'user' or not character_can_read_chat(row) or row['media'].get('id') != media_id:
            return False
        kind = 'voice_transcript_read' if transcript else 'voice_replayed' if replay else 'voice_listened'
        events = [e for e in read_interactions(chat, message_id=mid) if e.get('actor') == 'character']
        if any(e['kind'] == kind and e.get('request_id') == request_id and e.get('tool_call_id') == tool_call_id for e in events):
            return False
        field = 'read_count' if transcript else 'listen_count'
        kinds = ('voice_transcript_read',) if transcript else ('voice_listened', 'voice_replayed')
        count = 1 + sum(e['kind'] in kinds for e in events)
        event = {'kind': kind, 'actor': 'character', 'message_id': mid,
                 'request_id': request_id, 'tool_call_id': tool_call_id, field: count}
        try:
            event = _append_event(chat, event, emit=False)
        except (OSError, UserError):
            return False
    publish_event(chat, event)
    return count


def record_whisper_opened(chat, row):
    _append_event(chat, {'kind': 'whisper_opened', 'actor': 'character', 'message_id': row['message_id']})


def clear_chat_css(chat, expires_at):
    from veil.chat.chat_appearance import current

    with chat.store.mutex:
        if not (style := current(chat)):
            return False
        if style['expires_at'] != expires_at:
            raise UserError('临时 CSS 已更新，请查看后再恢复。')
        event = {'kind': 'chat_css_cleared', 'actor': 'user', 'at': now()}
        event = _append_event(chat, event, emit=False)
        chat.chat_appearance = None
    publish_event(chat, event)
    return True


def record_typing_cancelled(chat):
    if _in_cooldown(chat, 'typing_cancelled', 'user', 60):
        return False
    _append_event(chat, {'kind': 'typing_cancelled', 'actor': 'user'})
    return True


def record_character_chat_review(chat, *, since=None, until=None):
    notify = not _in_cooldown(chat, 'chat_review', 'character', 600)
    period = ' ~ '.join(p for p in (since, until) if isinstance(p, str) and p.strip())
    _append_event(chat, {'kind': 'chat_review', 'actor': 'character', 'announce': notify, **({'period': period} if period else {})})
    return True


def _is_older_message(chat, message_id):
    visible = [r.get('message_id') for r in getattr(chat, 'history_events', []) if r.get('role') in ('user', 'assistant') and not r.get('recalled')]
    return not visible or message_id not in visible[-6:]


def execute_message_interact(chat, raw_arguments):
    try:
        args = decode_tool_arguments(raw_arguments)
    except ValueError:
        return 'nudge arguments must be valid JSON.', '被拒绝', 'nudge'
    if not isinstance(args, dict):
        return 'nudge arguments must be a JSON object.', '被拒绝', 'nudge'
    action, mid = args.get('action'), _clean_message_id(args.get('message_id'))
    if isinstance(action, str) and action in RELATIONSHIP_ACTIONS:
        try:
            state = relationship_action(chat, 'character', args)
        except UserError as exc:
            return str(exc), '被拒绝', 'nudge'
        return json.dumps(state, ensure_ascii=False), '成功', 'nudge'
    if action not in ('react', 'favorite') or not mid:
        return 'Provide action ("react" or "favorite") and a valid message_id.', '被拒绝', 'nudge'
    event = None
    with chat.store.mutex:
        row = _interaction_source(chat, mid)
        if not row or not character_can_read_chat(row):
            return 'That message could not be found or cannot be interacted with.', '被拒绝', 'nudge'
        st = project_message_states(chat, read_interactions(chat, message_id=mid)).get(mid, {})
        if action == 'react':
            try:
                emoji = _clean_emoji(args.get('emoji'))
            except UserError:
                return 'Invalid emoji for reaction.', '被拒绝', 'nudge'
            current = st.get('reactions', {}).get('character', '')
            if not emoji:
                if not current:
                    return 'You had no reaction on that message.', '成功', 'nudge'
                event = _append_event(chat, {'kind': 'unreact', 'actor': 'character', 'message_id': mid, 'emoji': current}, emit=False)
                result = f'Removed your {current} reaction from chat:{mid}.'
            else:
                if current != emoji:
                    event = _append_event(chat, {'kind': 'react', 'actor': 'character', 'message_id': mid, 'emoji': emoji}, emit=False)
                result = f'Reacted {emoji} to chat:{mid}.'
        else:
            if type(fav := args.get('favorite')) is not bool:
                return 'action="favorite" requires boolean favorite (true or false).', '被拒绝', 'nudge'
            if 'note' in args and (not isinstance(args['note'], str) or len(args['note']) > 500):
                return 'Favorite note must be text up to 500 characters.', '被拒绝', 'nudge'
            note = args['note'].strip() if 'note' in args else None
            was_favorite = bool(st.get('character_favorite'))
            if was_favorite == fav and (not fav or note is None or note == st.get('character_favorite_note', '')):
                return f'Favorite state is already set for chat:{mid}.', '成功', 'nudge'
            kind = 'favorite' if fav else 'unfavorite'
            event = _append_event(chat, {'kind': kind, 'actor': 'character', 'message_id': mid, 'announce': fav and not was_favorite,
                                         **({'note': note} if fav and note is not None else {})}, emit=False)
            result = f'Favorited chat:{mid}.' if fav else f'Removed chat:{mid} from your favorites.'
    if event is not None:
        publish_event(chat, event)
    if action == 'react' and emoji:
        chat.turn.interaction_reply_ids.add(mid)
    return result, '成功', 'nudge'


def read_receipts(chat, records=None):
    receipts = {}
    for r in processing_records(chat, records):
        for mid in r.get('viewed_message_ids', ()):
            receipts.setdefault(mid, r['time'])
    return receipts


def record_read_receipts(chat, message_ids):
    # A tool bubble can already be on screen before the turn refreshes in-memory history.
    visible = {message_id_for(r) for r in chat.store.read_incremental(chat.path)[chat.session_start:]
               if r.get('role') == 'assistant' and r.get('origin', 'reply') == 'reply'
               and not r.get('print_receipt') and is_shared_chat_message(r)}
    if new := (set(message_ids) & visible) - read_receipts(chat).keys():
        chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', {'viewed_message_ids': sorted(new)})


def visible_tool_timeline(rows, after):
    """Only confirmed user-facing output, not internal tool traces."""
    events, shown, finished = {}, {}, {}
    cutoff = timeline_time(after)
    for row in rows:
        stamp, call = row.get('time', ''), row.get('call_id')
        if not call:
            continue
        if recorded_tool_name(row) == 'ambush_screen' and row.get('screen_pop_event') in ('dismissed', 'finished'):
            if type(row.get('screen_pop_item')) is int and _parse_iso(stamp):
                finished.setdefault(call, {})[row['screen_pop_item']] = stamp
            continue
        if recorded_tool_name(row) == 'ambush_screen' and row.get('screen_pop_event') == 'shown':
            label = '弹幕' if row.get('screen_pop_style') == 'danmaku' else '弹窗'
            if str(row.get('autonomy_run_id') or '').startswith('glance:'):
                label = '瞄一眼 · ' + label
            original = row.get('screen_pop_text')
            total = row.get('screen_pop_total')
            shown[call] = (total if type(total) is int and 1 <= total <= 64 else 1, row.get('screen_pop_style'))
            content = f'{label}已显示' + (f'：{original}' if isinstance(original, str) and original else '。')
            private = ''
        elif row.get('print_proof_id') and recorded_tool_name(row) == 'mcp__printer__submit_print' and row.get('state') == '成功':
            content, private = '🖨️ 已提交一次打印。', ''
        elif recorded_tool_name(row) == 'mcp__printer__print_note' and row.get('state') == '成功':
            _, marker, private = str(row.get('detail') or '').partition('纸条原文：')
            if not marker or not private.strip():
                continue
            content = '🖨️ 已提交一次打印。'
        else:
            continue
        if timeline_time(stamp) <= cutoff:
            continue
        events[call] = {'role': 'system', 'origin': 'tool_receipt', 'time': stamp,
                        'message_id': 'output:' + call, 'content': content,
                        'private_original': private.strip()[:2000]}
        if proof := row.get('print_proof_id'):
            events[call].update(print_receipt=True, print_proof_id=proof)
    for call, (count, style) in shown.items():
        if call not in events:
            continue
        state = 'Display confirmed; whether they were read is unknown.'
        if ends := finished.get(call):
            remaining = max(0, count - len(ends))
            kind = 'danmaku' if style == 'danmaku' else 'popups'
            status = f'{remaining} of {count} {kind} remain' if remaining else f'{kind} dismissed/finished'
            state = f'{status}; latest event at {local_time_label(max(ends.values(), key=timeline_time), include_seconds=True)}. {state}'
        events[call]['screen_state'] = state
    originals = [key for key, row in events.items() if row['private_original']]
    for key in originals[:-2]:
        events[key]['private_original'] = ''
    return list(events.values())


def project_chat_timeline(chat, history, cutoff, tool_rows, *, chat_events, reaction_notice=None):
    """The same time window for user-visible receipts and model-readable interaction facts."""
    shared = sorted([
        *chat.user_notices.with_history(history, after=cutoff), *chat.pending_approvals.timeline(cutoff),
        *visible_tool_timeline(tool_rows, cutoff),
    ], key=lambda row: timeline_time(row.get('time')))
    model = sorted([
        *(row for row in shared if not row.get('notice_pending') and character_can_read_chat(row)),
        *model_interaction_timeline(chat, after=cutoff, exclude=reaction_notice, chat_events=chat_events),
    ], key=lambda row: timeline_time(row.get('time')))
    return shared, model
