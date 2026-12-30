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
    character_chat_text,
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


LEDGER_EVENTS = {'wallet', 'wallet_transfer_failed', 'bookkeeping'}


SHARED_ACTIVITY = LEDGER_EVENTS | {'relationship', 'whisper_opened'}


CHARACTER_ACTIVITY = SHARED_ACTIVITY | CHARACTER_VOICE_EVENTS | {'favorite'}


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


def _snippet(text, limit=60):
    compact = ' '.join(str(text or '').split())
    return compact if len(compact) <= limit else compact[:limit - 1].rstrip() + '…'


def read_interactions(chat, records=None, *, message_id=None):
    return [{**ev, 'at': ev.get('at') or r.get('time') or ''}
            for r in processing_records(chat, records)
            if isinstance(r, dict) and isinstance(ev := r.get('interaction'), dict) and isinstance(ev.get('kind'), str)
            and (message_id is None or ev.get('message_id') == message_id)]


RELATIONSHIP_FIELDS = {'block': 'blocked', 'remark': 'remark', 'signature': 'signature', 'pat_text': 'pat_text'}


RELATIONSHIP_ACTIONS = frozenset((*RELATIONSHIP_FIELDS, 'pat', 'relationship_state'))


def relationship_state(chat, events=None):
    state = {actor: {'blocked': False, 'remark': '', 'signature': '', 'pat_text': ''} for actor in ('user', 'character')}
    for event in read_interactions(chat) if events is None else events:
        if event['kind'] == 'relationship' and event.get('actor') in state and (field := RELATIONSHIP_FIELDS.get(event.get('action'))):
            value = event['value']
            if field == 'pat_text' and value and not event.get('pat_template'):
                value = '拍了拍{name} ' + value
            state[event['actor']][field] = value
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
            event['pat_template'] = True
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
            if action == 'pat_text':
                event['pat_template'] = True
        event = _append_event(chat, event, emit=False)
    publish_event(chat, event)
    return state


def _append_event(chat, payload, *, offer_reply=False, emit=True):
    event = {**payload, 'at': payload.get('at') or now()}
    chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', {'interaction': event})
    if emit:
        publish_event(chat, event, offer_reply=offer_reply)
    return event


def publish_event(chat, event, *, offer_reply=False):
    """One committed event drives state changes and the live notification."""
    if not callable(cb := getattr(chat, 'interaction_updated', None)):
        return
    kind, actor, mid = event['kind'], event.get('actor'), event.get('message_id')
    item = interaction_activity(chat, event, find_chat_row(chat, mid))
    state = (project_message_states(chat, read_interactions(chat, message_id=mid)).get(mid, {})
             if kind in ('react', 'unreact', 'favorite', 'unfavorite') or kind in USER_VOICE_EVENTS | CHARACTER_VOICE_EVENTS else {})
    voice = state.get('voice' if actor == 'user' else 'character_voice') if kind in USER_VOICE_EVENTS | CHARACTER_VOICE_EVENTS else None
    if actor == 'user' or kind in SHARED_ACTIVITY:
        if item:
            if kind == 'relationship':
                item['relationship'] = relationship_state(chat)
            if kind in ('react', 'unreact'):
                item['reactions'] = state.get('reactions', {})
            elif kind in ('favorite', 'unfavorite'):
                item['favorite'] = state.get('favorite', False)
            if voice:
                item['voice_state'] = voice
            cb({'kind': 'user_activity', **item, 'offer_reply': offer_reply, 'emoji': event.get('emoji')})
        elif voice:
            cb({'kind': 'voice_state', 'message_id': mid, 'voice_state': voice})
        return
    payload = {'kind': kind, 'message_id': mid, 'activity': item}
    if kind in ('react', 'unreact'):
        payload['reactions'] = state.get('reactions', {})
        payload['emoji'] = event.get('emoji')
        payload['soft_notice'] = bool(item and (_is_older_message(chat, mid) or chat.turn.autonomy))
    elif kind in ('favorite', 'unfavorite'):
        payload.update(character_favorite=state.get('character_favorite', False),
                       character_favorite_note=state.get('character_favorite_note', ''), soft_notice=bool(item))
    elif voice:
        payload['voice_state'] = voice
    elif not item:
        return
    elif kind == 'chat_review':
        payload['soft_notice'] = True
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


def project_message_states(chat, events=None):
    """Project current reactions, character favorite, and voice playback state per message_id."""
    states = {}
    for ev in (read_interactions(chat) if events is None else events):
        if not (mid := ev.get('message_id')):
            continue
        kind, actor, st = ev.get('kind'), ev.get('actor'), states.setdefault(mid, {})
        if kind == 'react' and actor in ('user', 'character') and ev.get('emoji'):
            st.setdefault('reactions', {})[actor] = ev['emoji']
        elif kind == 'unreact' and actor in ('user', 'character') and (rx := st.get('reactions')):
            rx.pop(actor, None)
            if not rx:
                st.pop('reactions', None)
        elif kind in ('favorite', 'unfavorite') and actor == 'user':
            st['favorite'] = kind == 'favorite'
        elif kind in ('favorite', 'unfavorite') and actor == 'character':
            st['character_favorite'] = kind == 'favorite'
            if kind == 'unfavorite':
                st.pop('character_favorite_note', None)
            elif 'note' in ev:
                st['character_favorite_note'] = ev['note']
        elif (actor == 'user' and kind in USER_VOICE_EVENTS) or (actor == 'character' and kind in CHARACTER_VOICE_EVENTS):
            _apply_voice_receipt(st, ev)
    return states


def _voice_status_label(voice, reader):
    ps, viewed, count = voice.get('play_state', 'unplayed'), bool(voice.get('transcript_viewed')), int(voice.get('play_count', 0))
    if ps == 'complete':
        label = f'Voice listened to {count} times by {reader}' if count > 1 else f'Voice listened to by {reader}'
        return label + (f'; transcript viewed by {reader}' if viewed else '')
    if ps == 'partial':
        return f'Voice partially played{" and transcript viewed" if viewed else ""} by {reader}'
    return f'Voice transcript viewed by {reader}, audio not played' if viewed else ''


def project_open_state(chat, history, events, *, include_read_receipts=False, reaction_notice=None):
    if not events:
        return None
    records = processing_records(chat)
    receipts, reader = (read_receipts(chat, records) if include_read_receipts else {}), user_name(chat.cfg)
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
    interactions = read_interactions(chat, records)
    states = project_message_states(chat, interactions)
    reaction_times = {(ev.get('message_id'), ev.get('actor')): ev.get('at')
                      for ev in interactions if ev['kind'] == 'react'}
    favorite_times = {(ev.get('message_id'), ev.get('actor')): ev.get('at') for ev in interactions if ev['kind'] == 'favorite'}
    voice_times = {(ev.get('message_id'), ev.get('actor')): ev.get('at') for ev in interactions
                   if ev['kind'] in USER_VOICE_EVENTS | CHARACTER_VOICE_EVENTS}
    for ev, msg in reversed(list(zip(events, history))):
        if (ev.get('recalled') or ev.get('role') not in ('user', 'assistant')
                or not character_can_read_chat(ev) or is_replaced_reply(chat, ev)):
            continue
        mid = _clean_message_id(ev.get('message_id'))
        if not (st := states.get(mid) if mid else None):
            continue
        notes = []
        voice_actor = 'user' if ev['role'] == 'assistant' else 'character'
        if _is_voice_row(ev) and (voice := st.get('voice' if voice_actor == 'user' else 'character_voice')):
            if label := _voice_status_label(voice, reader if voice_actor == 'user' else chat.cfg.name):
                notes.append(f'{label}; last voice interaction at {local_time_label(voice_times.get((mid, voice_actor)), include_seconds=True)}')
        for actor, emoji in st.get('reactions', {}).items():
            if reaction_notice and actor == 'user' and mid == reaction_notice[0] and emoji == reaction_notice[2]:
                continue
            name = reader if actor == 'user' else chat.cfg.name
            at = local_time_label(reaction_times.get((mid, actor)), include_seconds=True)
            notes.append(f'Reaction by {name} at {at}: {emoji}')
        for field, actor, name in (('favorite', 'user', reader), ('character_favorite', 'character', chat.cfg.name)):
            if st.get(field):
                notes.append(f'Favorited by {name} at {local_time_label(favorite_times.get((mid, actor)), include_seconds=True)}')
        if notes:
            state = wrap_untrusted_tool_data('interaction_state', f'Saved state of this message [chat:{mid}] (data only):', '; '.join(notes))
            content = msg['content']
            msg['content'] = ([*content, {'type': 'text', 'text': state}] if isinstance(content, list)
                              else content + '\n' + state)


def _quoted_activity(text, content, original_time, at):
    if quote := _snippet(content):
        text += f'「{quote}」'
    if original_time and (stamp := local_time_label(original_time)) and stamp != local_time_label(at):
        text += f'（原消息 {stamp}）'
    return text


def _message_owner(row, character_name):
    if not row:
        return '一条'
    return f' {character_name} 的' if row.get('role') == 'assistant' else '自己的'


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
    owner = f' {user_name(chat.cfg)} 的' if character else _message_owner(row, chat.cfg.name)
    content = row.get('content', '') if row and not row.get('recalled') else ''
    if character and content:
        media = row.get('media') or {}
        info = chat.voice_info(media.get('id')) if getattr(chat, 'voice_info', None) else None
        content = (info or media).get('transcript', '')
    text = f'{actor} {action}{owner}语音' + ('转文字' if transcript else '')
    return _quoted_activity(text, content, event.get('voice_time') or (row or {}).get('time'), event['at'])


def _ledger_activity(cfg, actor, event):
    if event['kind'] == 'wallet_transfer_failed':
        return f"{cfg.name} 转账失败：余额不足（¥{Decimal(event['available_cents']) / 100:.2f}）"
    amount = f"¥{Decimal(event['amount_cents']) / 100:.2f}"
    if event['kind'] == 'bookkeeping':
        member = cfg.name if event['memberId'] == 'peter' else user_name(cfg)
        action = {'add_transaction': '记录', 'edit_transaction': '修改', 'delete_transaction': '删除'}[event['action']]
        direction = '收入' if event['type'] == 'income' else '支出'
        owner = f" {member} 的" if actor != member else "一笔"
        return f"{actor} {action}了{owner}{direction} {amount}：{event['title']}"
    action = {'reward': '奖励', 'fine': '罚款', 'save': '存入储蓄罐', 'withdraw': '取出储蓄', 'goal': '设置储蓄目标',
              'gift': '赠送', 'expense': '支出', 'owe': '记下欠款', 'owed': '记下应收',
              'edit': '修改钱包记录', 'delete': '删除钱包记录'}.get(event['action'])
    return f"{actor} {action} {amount}（零花钱账户）" + (f"：{event['reason']}" if event['reason'] else '')


def _message_activity(event, row, actor, other):
    kind = event['kind']
    content = character_chat_text(row.get('content'), row.get('message_id')) if row and not row.get('recalled') else ''
    if event.get('actor') == 'character':
        if kind == 'react':
            text = f'{actor} 给消息贴了 {event["emoji"]}'
        elif kind == 'favorite' and event.get('announce', True):
            text = f'{actor} 收藏了消息'
        elif kind == 'chat_review' and event.get('announce'):
            text = f'{actor} 正在回顾过去的聊天' + (f'（{event["period"]}）' if event.get('period') else '')
        else:
            return None
        return text + (f' 「{quote}」' if (quote := _snippet(content, 50)) else '')
    if kind == 'typing_cancelled':
        return f'{actor} 输入后清空了草稿，未发送'
    owner = _message_owner(row, other)
    action = {'react': f'给{owner}消息贴了 {event.get("emoji", "")}', 'unreact': f'取消了在{owner}消息上的表情',
              'favorite': f'收藏了{owner}消息', 'unfavorite': f'取消收藏了{owner}消息'}.get(kind)
    if action:
        return _quoted_activity(f'{actor} {action}', content, (row or {}).get('time'), event['at'])


def interaction_activity(chat, event, row=None):
    kind = event['kind']
    character = event.get('actor') == 'character'
    actor, other = (chat.cfg.name, user_name(chat.cfg)) if character else (user_name(chat.cfg), chat.cfg.name)
    details = {}
    if kind == 'relationship':
        action, value = event['action'], event['value']
        if action == 'pat':
            if event.get('pat_template'):
                body = (value or '拍了拍{name}').replace('{name}', other)
            else:
                body = f'拍了拍 {other}' + (f' {value}' if value else '')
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
    elif kind in USER_VOICE_EVENTS or kind in CHARACTER_VOICE_EVENTS:
        text = _voice_activity(chat, event, row, character)
    elif kind == 'whisper_opened':
        text = f'{chat.cfg.name} 拆开了悄悄话'
    elif kind == 'chat_css_cleared':
        text = f'{actor} 清空了 {other} 的临时 CSS'
        details['optional_interaction'] = True
    else:
        text = _message_activity(event, row, actor, other)
        details['optional_interaction'] = True
    if text:
        return {'text': text, 'time': event['at'], 'message_id': event.get('message_id'), **details}


def recent_interaction_activity(chat, *, after='', exclude=None, interaction_events=None, chat_events=None, for_model=False):
    cutoff, events, rx = _parse_iso(after), [], {}
    for ev in (read_interactions(chat) if interaction_events is None else interaction_events):
        kind, actor, mid, emoji = ev['kind'], ev.get('actor'), ev.get('message_id'), ev.get('emoji')
        if actor == 'character':
            if kind == 'unreact':
                rx.pop(mid, None)
            if kind == 'react':
                if not emoji or rx.get(mid) == emoji:
                    continue
                rx[mid] = emoji
            elif kind not in CHARACTER_ACTIVITY and not (kind == 'chat_review' and ev.get('announce')):
                continue
        elif actor != 'user' or (kind == 'react' and (mid, ev['at'], emoji) == exclude):
            continue
        if cutoff is None or ((at := _parse_iso(ev['at'])) is not None and at > cutoff):
            events.append(ev)
    if not events:
        return []
    rows = {message_id_for(r): r for r in (chat.store.read_incremental(chat.path) if chat_events is None else chat_events)
            if not r.get('deleted')}
    if for_model:
        events = [ev for ev in events if not is_replaced_reply(chat, ev)
                  and character_can_read_chat(rows.get(ev.get('message_id')) or {})]
    return [item for e in events if (item := interaction_activity(chat, e, rows.get(e.get('message_id'))))]


def model_interaction_timeline(chat, *, after='', exclude=None, chat_events=None, interaction_events=None):
    items = recent_interaction_activity(chat, after=after, exclude=exclude, for_model=True,
                                        chat_events=chat_events, interaction_events=interaction_events)
    return [{'role': 'system', 'origin': 'interaction_activity',
             'time': item['time'], 'content': item['text']
                        + (f" [chat:{item['message_id']}]" if item['message_id'] else ''),
             **({'notice_id': item['notice_id']} if 'notice_id' in item else {})} for item in items]


def record_user_reaction(chat, message_id, emoji):
    if not (mid := _clean_message_id(message_id)):
        raise UserError('无效的消息标识。')
    row = find_chat_row(chat, mid)
    if row is None or row.get('role') not in ('user', 'assistant') or row.get('recalled'):
        raise UserError('这条消息无法添加表情回应。')
    cleaned, events = _clean_emoji(emoji), read_interactions(chat, message_id=mid)
    reactions = project_message_states(chat, events).get(mid, {}).get('reactions', {})
    current = reactions.get('user', '')
    if not cleaned or cleaned == current:
        if current:
            _append_event(chat, {'kind': 'unreact', 'actor': 'user', 'message_id': mid, 'emoji': current})
            reactions.pop('user', None)
    else:
        prior = any(e['kind'] == 'react' and e.get('actor') == 'user' for e in events)
        _append_event(chat, {'kind': 'react', 'actor': 'user', 'message_id': mid, 'emoji': cleaned},
                      offer_reply=row['role'] == 'assistant' and not current and not prior)
        reactions['user'] = cleaned
    return reactions


def record_user_favorite_event(chat, message_id, favorite):
    mid = _clean_message_id(message_id)
    row = find_chat_row(chat, mid)
    if not row or row.get('role') not in ('user', 'assistant') or row.get('recalled') or type(favorite) is not bool:
        raise UserError('Invalid message or favorite state.')
    with chat.store.mutex:
        current = project_message_states(chat, read_interactions(chat, message_id=mid)).get(mid, {}).get('favorite', False)
        if current == favorite:
            return favorite
        event = _append_event(chat, {'kind': 'favorite' if favorite else 'unfavorite', 'actor': 'user', 'message_id': mid}, emit=False)
    publish_event(chat, event)
    return favorite


def record_voice_state(chat, message_id, state):
    if not (mid := _clean_message_id(message_id)) or state not in VOICE_STATES:
        raise UserError('无效的语音状态。')
    if (row := find_chat_row(chat, mid)) is None or row.get('recalled') or not _is_voice_row(row):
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
    return _apply_voice_receipt(message, _append_event(chat, event))


def record_character_voice_listen(chat, message_id, media_id, request_id, tool_call_id, *, replay=False, transcript=False):
    mid, media_id = _clean_message_id(message_id), str(media_id or '')
    if not mid or not MESSAGE_ID_RE.fullmatch(media_id) or not all(isinstance(v, str) and v for v in (request_id, tool_call_id)):
        return False
    row = find_chat_row(chat, mid)
    if not _is_voice_row(row) or row.get('role') != 'user' or row.get('recalled') or row['media'].get('id') != media_id:
        return False
    kind = 'voice_transcript_read' if transcript else 'voice_replayed' if replay else 'voice_listened'
    events = [e for e in read_interactions(chat, message_id=mid) if e.get('actor') == 'character']
    if any(e['kind'] == kind and e.get('request_id') == request_id and e.get('tool_call_id') == tool_call_id for e in events):
        return False
    field = 'read_count' if transcript else 'listen_count'
    kinds = ('voice_transcript_read',) if transcript else ('voice_listened', 'voice_replayed')
    count = 1 + sum(e['kind'] in kinds for e in events)
    event = {'kind': kind, 'actor': 'character', 'message_id': mid,
             'request_id': request_id, 'tool_call_id': tool_call_id, field: count,
             'voice_time': row.get('time', '')}
    try:
        _append_event(chat, event)
    except (OSError, UserError):
        return False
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
    row = find_chat_row(chat, mid)
    if row is None or row.get('role') not in ('user', 'assistant') or row.get('recalled') or is_replaced_reply(chat, row) or (row['role'] == 'user' and row.get('delivery_rejected')):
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
            _append_event(chat, {'kind': 'unreact', 'actor': 'character', 'message_id': mid, 'emoji': current})
            return f'Removed your {current} reaction from chat:{mid}.', '成功', 'nudge'
        chat.turn.interaction_reply_ids.add(mid)
        if current != emoji:
            _append_event(chat, {'kind': 'react', 'actor': 'character', 'message_id': mid, 'emoji': emoji})
        return f'Reacted {emoji} to chat:{mid}.', '成功', 'nudge'
    if type(fav := args.get('favorite')) is not bool:
        return 'action="favorite" requires boolean favorite (true or false).', '被拒绝', 'nudge'
    if 'note' in args and (not isinstance(args['note'], str) or len(args['note']) > 500):
        return 'Favorite note must be text up to 500 characters.', '被拒绝', 'nudge'
    note = args['note'].strip() if 'note' in args else None
    was_favorite = bool(st.get('character_favorite'))
    if was_favorite == fav and (not fav or note is None or note == st.get('character_favorite_note', '')):
        return f'Favorite state is already set for chat:{mid}.', '成功', 'nudge'
    kind = 'favorite' if fav else 'unfavorite'
    _append_event(chat, {'kind': kind, 'actor': 'character', 'message_id': mid, 'announce': fav and not was_favorite,
                         **({'note': note} if fav and note is not None else {})})
    return (f'Favorited chat:{mid}.' if fav else f'Removed chat:{mid} from your favorites.'), '成功', 'nudge'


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
