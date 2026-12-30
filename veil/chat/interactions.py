"""Bidirectional message interactions: reactions, favorites, voice receipts, recall, edit, delete."""
from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import sqlite3

from veil import prompts
from veil.chat.attachment_utils import media_ids
from veil.core.agent_types import MESSAGE_ID_RE, UserError, character_can_read_chat, character_chat_text, external_chat_source, identity_text, is_shared_chat_message, message_id_for, now, user_name, whisper_payload
from veil.core.facts import decode_tool_arguments, wrap_untrusted_tool_data
from veil.life.life_state import local_time_label
from veil.prompts import fill

PROCESSING_LOG = 'message-processing.jsonl'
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


class MessageNotFound(UserError):
    pass


class RecallRejected(UserError):
    pass


def _clean_message_id(value):
    mid = value.strip().removeprefix('chat:') if isinstance(value, str) else ''
    return mid if MESSAGE_ID_RE.fullmatch(mid) else ''


def _clean_emoji(value):
    if value is None:
        return ''
    if not isinstance(value, str) or len(cleaned := value.strip()) > 16 or any(ord(c) < 32 for c in cleaned):
        raise UserError('表情格式无效。')
    return cleaned


def _parse_iso(stamp):
    try:
        return datetime.fromisoformat(stamp.replace('Z', '+00:00')) if isinstance(stamp, str) and stamp else None
    except ValueError:
        return None


def _snippet(text, limit=60):
    compact = ' '.join(str(text or '').split())
    return compact if len(compact) <= limit else compact[:limit - 1].rstrip() + '…'


def _is_voice_row(row):
    media = row.get('media') if isinstance(row, dict) else None
    return isinstance(media, dict) and (media.get('kind') == 'voice' or str(media.get('mime') or '').startswith('audio/'))


def submission_digest(text, ids, reply_to=None):
    payload = text.encode('utf-8') + b'\0' + ','.join(ids).encode()
    if reply_to:
        payload += b'\0' + reply_to.encode()
    return hashlib.sha256(payload).digest()


def receipt_digest(row, media_info=None):
    digest = row.get('submission_digest')
    if not digest and media_info and 'state' not in row and row.get('media'):
        # Legacy media can predate the journal. Only its own upload proves the original text.
        info = media_info(row['media'].get('id')) or {}
        if info.get('request_id') == row['message_id']:
            digest = info.get('submission_digest')
    if digest:
        return bytes.fromhex(digest)
    return submission_digest(row.get('content') or '', media_ids(row.get('media')), row.get('reply_to'))


def chat_event(row):
    # Old printer receipts live in chat.jsonl. Derive the ID before changing their display role.
    event = {**row, 'message_id': message_id_for(row)}
    if row.get('print_receipt'):
        event.update(role='system', origin='tool_receipt')
    return event


def conversation_groups(events, start, *, notices=None, ledger=None):
    # Ledger state is discarded on rewrite. Only append-only sessions may reuse groups.
    previous = ledger.pop('conversation', None) if ledger is not None else None
    cursor, groups = start, []
    if previous and previous[0] == start:
        _, cursor, groups, prior_notices = previous
        notices.extend(prior_notices)
        if groups and cursor < len(events):
            groups[-1] = groups[-1].copy()
    for row in events[cursor:]:
        if row.get('deleted'):
            continue
        role = row['role']
        if role not in ('user', 'assistant') or not isinstance(row['content'], str):
            raise ValueError('invalid chat record')
        if row.get('print_receipt'):
            if notices is not None:
                notices.append(chat_event(row))
            continue
        if (role == 'user' and not row.get('delivery_rejected')) or not groups:
            groups.append([])
        groups[-1].append(row)
    if ledger is not None:
        ledger['conversation'] = start, len(events), groups, notices
        return groups.copy()
    return groups


def chat_rows(chat, *, start=0):
    rows = chat.store.read_incremental(chat.path)
    return [chat_event(row) for row in (rows[start:] if start else rows)]


def quote_sources(chat, rows):
    """Resolve only the quoted messages. Never store a copy of the original text."""
    refs = {r['reply_to'] for r in rows if r.get('reply_to')}
    sources = {}
    if refs:
        for row in reversed(chat.store.read_incremental(chat.path)):
            if row.get('role') not in ('user', 'assistant') or not is_shared_chat_message(row):
                continue
            mid = message_id_for(row)
            if mid not in refs or is_replaced_reply(chat, row):
                continue
            content = row.get('content', '')
            if card := whisper_payload(content):
                hint = card.get('hint')
                content = hint if isinstance(hint, str) and hint else '悄悄话'
            sources[mid] = (row['role'], content[:200])
            refs.remove(mid)
            if not refs:
                break
    return sources


def find_chat_row(chat, message_id):
    if not (message_id := _clean_message_id(message_id)):
        return None
    return next((chat_event(row) for row in reversed(chat.store.read_incremental(chat.path))
                 if not row.get('deleted') and message_id_for(row) == message_id), None)


def processing_records(chat, records=None):
    return chat.store.read_incremental(f'{chat.cfg.id}/{PROCESSING_LOG}') if records is None else records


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
        chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', {'interaction': event})
    publish_event(chat, event)
    return state


def _append_event(chat, payload, *, offer_reply=False):
    event = {**payload, 'at': payload.get('at') or now()}
    chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', {'interaction': event})
    publish_event(chat, event, offer_reply=offer_reply)
    return event


def publish_event(chat, event, *, offer_reply=False):
    if event.get('actor') != 'user' and event.get('kind') not in SHARED_ACTIVITY:
        return
    if not callable(cb := getattr(chat, 'interaction_updated', None)):
        return
    if item := interaction_activity(chat, event, find_chat_row(chat, event.get('message_id'))):
        if event['kind'] == 'relationship':
            item['relationship'] = relationship_state(chat)
        cb({'kind': 'user_activity', **item, 'offer_reply': offer_reply, 'emoji': event.get('emoji')})


def _in_cooldown(chat, kind, actor, seconds):
    current = _parse_iso(now())
    prev = next((_parse_iso(e.get('at')) for e in reversed(read_interactions(chat)) if e.get('kind') == kind and e.get('actor') == actor), None)
    return bool(prev and current and (current - prev).total_seconds() < seconds)


def _apply_voice_receipt(state, event):
    voice = state.setdefault('voice', {'transcript_viewed': False, 'play_state': 'unplayed', 'play_count': 0})
    if event['kind'] == 'voice_transcript':
        voice['transcript_viewed'] = True
    elif event['kind'] == 'voice_replayed' or event.get('state') == 'played_complete':
        voice['play_state'] = 'complete'
        voice['play_count'] = max(2 if event['kind'] == 'voice_replayed' else 1, voice['play_count'] + 1)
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
        elif kind in ('favorite', 'unfavorite') and actor == 'character':
            st['character_favorite'] = kind == 'favorite'
            if kind == 'unfavorite':
                st.pop('character_favorite_note', None)
            elif 'note' in ev:
                st['character_favorite_note'] = ev['note']
        elif actor == 'user' and kind in USER_VOICE_EVENTS:
            _apply_voice_receipt(st, ev)
    return states


def _voice_status_label(voice, reader):
    ps, viewed, count = voice.get('play_state', 'unplayed'), bool(voice.get('transcript_viewed')), int(voice.get('play_count', 0))
    if ps == 'complete':
        return f'Voice listened to {count} times by {reader}' if count > 1 else f'Voice listened to by {reader}'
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
    favorite_times = {ev.get('message_id'): ev.get('at') for ev in interactions if ev['kind'] == 'favorite' and ev.get('actor') == 'character'}
    seen_user = False
    for ev, msg in reversed(list(zip(events, history))):
        if ev.get('recalled') or ev.get('role') not in ('user', 'assistant'):
            continue
        seen_user |= ev['role'] == 'user'
        mid = _clean_message_id(ev.get('message_id'))
        if not (st := states.get(mid) if mid else None):
            continue
        notes = []
        if not seen_user and ev['role'] == 'assistant' and _is_voice_row(ev) and st.get('voice'):
            if label := _voice_status_label(st['voice'], reader):
                notes.append(label)
        for actor, emoji in st.get('reactions', {}).items():
            if reaction_notice and actor == 'user' and mid == reaction_notice[0] and emoji == reaction_notice[2]:
                continue
            name = reader if actor == 'user' else chat.cfg.name
            at = local_time_label(reaction_times.get((mid, actor)), include_seconds=True)
            notes.append(f'Reaction by {name} at {at}: {emoji}')
        if st.get('character_favorite'):
            notes.append(f'Favorited by {chat.cfg.name} at {local_time_label(favorite_times.get(mid), include_seconds=True)}')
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


def _voice_activity(chat, event, row, character, include_partial):
    kind = event['kind']
    transcript = kind in ('voice_transcript', 'voice_transcript_read')
    if transcript:
        action = '查看了'
    elif kind == 'voice_replayed':
        action = '又听了一遍'
    elif kind == 'voice_listened' or event.get('state') == 'played_complete':
        action = '完整听了'
    elif include_partial:
        action = '听了部分'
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
        elif kind == 'favorite':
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


def interaction_activity(chat, event, row=None, *, include_partial=False, private=False):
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
    elif kind in USER_VOICE_EVENTS or kind in CHARACTER_VOICE_EVENTS:
        text = _voice_activity(chat, event, row, character, include_partial)
    elif kind == 'whisper_opened':
        text = f'{chat.cfg.name} 拆开了悄悄话'
    elif kind == 'chat_css_cleared':
        text = f'{actor} 清空了你的临时 CSS' if private else f'{actor} 清空了 {other} 的临时 CSS'
        details['optional_interaction'] = True
    else:
        text = _message_activity(event, row, actor, other)
        details['optional_interaction'] = True
    if text:
        return {'text': text, 'time': event['at'], 'message_id': event.get('message_id'), **details}


def recent_interaction_activity(chat, *, after='', exclude=None, include_partial=False, include_character=False, interaction_events=None, chat_events=None, for_model=False):
    cutoff, events, rx = _parse_iso(after), [], {}
    for ev in (read_interactions(chat) if interaction_events is None else interaction_events):
        kind, actor, mid, emoji = ev['kind'], ev.get('actor'), ev.get('message_id'), ev.get('emoji')
        if actor == 'character' and include_character:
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
    if for_model or not include_character:
        events = [ev for ev in events if not is_replaced_reply(chat, ev)
                  and character_can_read_chat(rows.get(ev.get('message_id')) or {})]
    done = {e['message_id'] for e in events if e.get('state') == 'played_complete'} if include_partial else set()
    return [item for e in events[-80:] if (item := interaction_activity(chat, e, rows.get(e.get('message_id')), private=for_model or not include_character,
                                                                        include_partial=include_partial and e.get('message_id') not in done))]


def private_interaction_notices(chat, *, after='', exclude=None, chat_events=None, interaction_events=None):
    items = recent_interaction_activity(chat, after=after, exclude=exclude, include_character=True, for_model=True,
                                        chat_events=chat_events, interaction_events=interaction_events)
    return [{'role': 'system', 'origin': 'private_interaction_notice', 'private_notice': True,
             'time': item['time'], 'content': f"{local_time_label(item['time'], include_seconds=True)} · {item['text']}"
                        + (f" [chat:{item['message_id']}]" if item['message_id'] else '')} for item in items]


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
    if (mid := _clean_message_id(message_id)) and type(favorite) is bool:
        _append_event(chat, {'kind': 'favorite' if favorite else 'unfavorite', 'actor': 'user', 'message_id': mid})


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
        event = _append_event(chat, event)
        if callable(cb := getattr(chat, 'interaction_updated', None)):
            cb({'kind': kind, 'message_id': mid, 'activity': interaction_activity(chat, event, row)})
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
        chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', {'interaction': event})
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
    ev = _append_event(chat, {'kind': 'chat_review', 'actor': 'character', 'announce': notify, **({'period': period} if period else {})})
    if notify and callable(cb := getattr(chat, 'interaction_updated', None)):
        cb({'kind': 'chat_review', 'activity': interaction_activity(chat, ev), 'soft_notice': True})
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
    if row is None or row.get('role') not in ('user', 'assistant') or row.get('recalled') or (row['role'] == 'user' and row.get('delivery_rejected')):
        return 'That message could not be found or cannot be interacted with.', '被拒绝', 'nudge'
    st = project_message_states(chat, read_interactions(chat, message_id=mid)).get(mid, {})
    cb = getattr(chat, 'interaction_updated', None)
    if action == 'react':
        try:
            emoji = _clean_emoji(args.get('emoji'))
        except UserError:
            return 'Invalid emoji for reaction.', '被拒绝', 'nudge'
        reactions, current = dict(st.get('reactions') or {}), (st.get('reactions') or {}).get('character', '')
        if not emoji:
            if not current:
                return 'You had no reaction on that message.', '成功', 'nudge'
            _append_event(chat, {'kind': 'unreact', 'actor': 'character', 'message_id': mid, 'emoji': current})
            reactions.pop('character', None)
            if callable(cb):
                cb({'kind': 'unreact', 'message_id': mid, 'reactions': reactions})
            return f'Removed your {current} reaction from chat:{mid}.', '成功', 'nudge'
        ev = _append_event(chat, {'kind': 'react', 'actor': 'character', 'message_id': mid, 'emoji': emoji}) if current != emoji else None
        chat.turn.interaction_reply_ids.add(mid)
        if ev is not None and callable(cb):
            reactions['character'] = emoji
            cb({'kind': 'react', 'message_id': mid, 'emoji': emoji, 'reactions': reactions,
                'activity': interaction_activity(chat, ev, row), 'soft_notice': _is_older_message(chat, mid) or chat.turn.autonomy})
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
    ev = _append_event(chat, {'kind': kind, 'actor': 'character', 'message_id': mid,
                              **({'note': note} if fav and note is not None else {})})
    if callable(cb):
        cb({'kind': kind, 'message_id': mid, 'character_favorite': fav,
            'character_favorite_note': note if fav and note is not None else st.get('character_favorite_note', '') if fav else '',
            'activity': interaction_activity(chat, ev, row) if not was_favorite and fav else None,
            'soft_notice': fav and not was_favorite})
    return (f'Favorited chat:{mid}.' if fav else f'Removed chat:{mid} from your favorites.'), '成功', 'nudge'


def replaceable_reply(row):
    return (row.get('role') == 'assistant' and is_shared_chat_message(row)
            and not any(row.get(k) for k in ('print_receipt', 'virtual_card', 'virtual_card_event')))


def is_replaced_reply(chat, row):
    return bool(chat.turn.regeneration_parent_message_id and row.get('message_id') in chat.turn.regeneration_replaced_ids)


def current_assistant_reply(chat, row):
    return row.get('role') == 'assistant' and not row.get('recalled') and not is_replaced_reply(chat, row)


def is_private_note_reply(chat, row):
    is_card = row.get('role') == 'assistant' and row.get('virtual_card') and not row.get('recalled')
    return (replaceable_reply(row) or is_card) and not is_replaced_reply(chat, row)


def private_note_replies(chat):
    return [r for r in chat.store.read_incremental(chat.path)
            if ('heart_note' in r or r.get('heart_idea') or r.get('heart_followup'))
            and (is_private_note_reply(chat, r) or (r.get('role') == 'user' and r.get('heart_followup') and is_shared_chat_message(r)))]


def private_note_sources(chat, replies=None):
    rows = private_note_replies(chat) if replies is None else replies
    sources = set()
    for row in rows:
        for note in (row, row.get('heart_followup') or {}):
            if note.get('thought_source'):
                sources.add(note['thought_source'])
            elif not row.get('virtual_card') and note.get('heart_idea'):
                sources.add(note.get('request_id') or row.get('request_id'))
    return sources


def attach_private_note(chat, request_id, message_ids, note):
    if chat.turn.autonomy and chat.outbox.attach_note(request_id, note):
        return True
    target = None
    with chat.store.mutex:
        rows = chat.store.read_incremental(chat.path)
        for idx in range(len(rows) - 1, -1, -1):
            row = rows[idx]
            same_request = row.get('request_id') == request_id
            if same_request and is_private_note_reply(chat, row):
                if message_ids and row.get('input_message_ids') and message_ids[-1] not in row['input_message_ids']:
                    continue
                chat.store.update_record(chat.path, idx, {'heart_followup': note})
                target = row
                break
            if row.get('role') == 'user' and is_shared_chat_message(row):
                current = row.get('message_id') == message_ids[-1] if message_ids else same_request
                if current and (chat.turn.ending == 'silent' or chat.turn.answered):
                    chat.store.update_record(chat.path, idx, {'heart_followup': {**note, 'request_id': request_id}})
                    return True
    if target is not None and callable(cb := getattr(chat, 'interaction_updated', None)):
        has_heart = bool(note.get('heart_note') or target.get('heart_note') or target.get('heart_idea'))
        cb({'kind': 'heart', 'message_id': target.get('message_id'), 'has_heart': has_heart})
    return target is not None


def message_record(chat, message_id, *, archive=False):
    if not archive and message_id not in {r.get('message_id') for r in chat.history_events}:
        raise MessageNotFound('这条消息不在当前对话中，请重新打开菜单后再试。')
    if match := next(((i, chat_event(row)) for i, row in enumerate(chat.store.read_incremental(chat.path))
                      if not row.get('deleted') and message_id_for(row) == message_id), None):
        return match
    raise MessageNotFound('找不到这条消息，请重新打开菜单后再试。')


def _change_messages(chat, selected, save):
    # The role lock precedes the store mutex. Verify the positions again under both before writing.
    rows = [row for _, row in selected]
    saved = False

    def save_chat():
        nonlocal saved
        with chat.store.mutex:
            current = chat.store.read_incremental(chat.path)
            for i, row in selected:
                if i >= len(current) or chat_event(current[i]) != row:
                    raise RecallRejected('这条消息已变化，请刷新后重试。')
            retire_submissions(chat, rows)
            save()
            saved = True

    changed = False
    sync_error = None
    event_memory = getattr(getattr(chat, 'memory', None), 'event_memory', None)
    if event_memory and (events := event_memory()):
        try:
            # The Brain transaction already owns the same role lock as the profile.
            changed = events.retire_chat_drafts({message_id_for(row) for row in rows}, save_chat=save_chat)
        except (OSError, sqlite3.Error, UserError) as exc:
            if not saved:
                if isinstance(exc, sqlite3.Error):
                    raise UserError('消息和记忆未能同步保存，请刷新后重试。') from exc
                raise
            sync_error = exc
    else:
        with chat.profile.lock if getattr(chat, 'profile', None) else nullcontext():
            save_chat()
    chat.history, chat.rounds = chat.recent()
    _recheck_evidence(chat, rows, changed)
    if sync_error:
        raise UserError('消息已更新，但记忆同步失败。请重新打开以复核，不必重复操作。') from sync_error


def retire_changed_sources(chat, *, replaced):
    try:
        event_memory = getattr(getattr(chat, "memory", None), "event_memory", None)
        events = event_memory and event_memory()
        if events and chat.memory.chat_draft_ids(replaced) and events.retire_chat_drafts(replaced):
            _recheck_evidence(chat, (), True)
        chat.pending_replacements.difference_update(replaced)
    except (OSError, sqlite3.Error, UserError):
        chat.pending_replacements.update(replaced)
        chat.output('消息已更新，自动整理的经历未能同步。请保留现有数据并检查。')


def _recheck_evidence(chat, rows, changed):
    users = [r for r in rows if r.get('role') == 'user']
    if users and (checkpoint := getattr(chat, 'investigation', None)):
        try:
            checkpoint.forget_request_goals({r['request_id'] for r in users if r.get('request_id')})
        except (OSError, UserError):
            chat.output('消息已更新，任务检查点清理失败。请保留现有数据并检查。')
    if (users or changed) and (profile := getattr(chat, 'profile', None)):
        try:
            profile.reverify_relationship_evidence()
        except (OSError, sqlite3.Error, UserError):
            chat.output('消息已更新，关系证据复核失败。请保留现有数据并检查。')


def local_text_submission(row):
    return row.get('content') and not row.get('media') and not external_chat_source(row.get('source'))


def retire_submissions(chat, rows=(), *, voice_draft=None, unsent_id=None):
    # A retry must match the original submission, even after the payload has gone.
    users = {r['message_id']: r for r in rows if r.get('role') == 'user'}
    if not users and not voice_draft and not unsent_id:
        return
    if any(_is_voice_row(r) for r in users.values()):
        # Older listening receipts copied the transcript into the processing log.
        stale = [i for i, r in enumerate(processing_records(chat)) if (e := r.get('interaction'))
                 and e.get('message_id') in users and 'transcript_excerpt' in e]
        if stale:
            def redact(_, row):
                row['interaction'].pop('transcript_excerpt')
                return row
            chat.store.rewrite_records(f'{chat.cfg.id}/{PROCESSING_LOG}', stale, redact)
    path = f'{chat.cfg.id}/incoming-submissions.jsonl'
    journal = chat.store.read_incremental(path)
    if voice_draft:
        users = {r['message_id']: r for r in journal if (r.get('media') or {}).get('id') == voice_draft}
    if unsent_id:
        row = next((r for r in reversed(journal) if r.get('message_id') == unsent_id and r.get('state') == 'received'), None)
        if not row or not local_text_submission(row):
            raise UserError('找不到这条未发送的消息。')
        users[unsent_id] = row
    indexes, last = [], {}
    for i, event in enumerate(journal):
        if (mid := event.get('message_id')) not in users:
            continue
        indexes.append(i)
        last[mid] = i
        # A rejected bubble owns its receipt even if the journal still contains a failed attempt.
        if not users[mid].get('delivery_rejected') and (event.get('state') == 'received' or event.get('submission_digest')):
            users[mid] = event
    retained = {}
    for mid, row in users.items():
        if voice_draft or unsent_id:
            state = 'failed' if voice_draft else 'cancelled'
        else:
            state = 'rejected' if row.get('delivery_rejected') else 'committed'
        digest = receipt_digest(row).hex()
        if mid in last:
            retained[last[mid]] = {'message_id': mid, 'state': state, 'time': row.get('time'), 'submission_digest': digest,
                                   **({'media': {'kind': 'voice'}} if voice_draft else {})}
        else:
            chat.record_incoming_state([mid], state, submission_digest=digest)
    if indexes:
        chat.store.rewrite_records(path, indexes, lambda i, _: retained.get(i))
    return list(users.values())


def delete_messages(chat, message_ids):
    if (
        not isinstance(message_ids, list) or not message_ids
        or any(not isinstance(m, str) for m in message_ids) or len(set(message_ids)) != len(message_ids)
    ):
        raise UserError('请选择有效的消息。')
    rows, req = chat_rows(chat), set(message_ids)
    selected = [(i, r) for i, r in enumerate(rows) if r['message_id'] in req]
    if len(selected) != len(message_ids):
        raise UserError('所选消息不在当前对话中，请刷新后重试。')
    if any(r.get('role') not in ('user', 'assistant') for _, r in selected):
        raise UserError('这类消息不能删除。')
    def remove():
        chat.store.remove_records(chat.path, [i for i, _ in selected], preserve_before=chat.session_start)

    _change_messages(chat, selected, remove)
    return [row for _, row in selected]


def edit_message(chat, message_id, content, previous_content=None):
    idx, row = message_record(chat, message_id, archive=True)
    if row.get('role') not in ('user', 'assistant') or row.get('recalled'):
        raise UserError('这条消息不能编辑。')
    if row.get('virtual_card') or row.get('virtual_card_event'):
        raise UserError('虚拟卡片不能编辑。')
    if not isinstance(content, str) or not content.strip() or len(content) > 12000:
        raise UserError('消息内容不能为空或超过 12,000 个字符。')
    if row.get('media'):
        raise UserError('图片和语音消息不能编辑。')
    content = content.strip()
    card = whisper_payload(content)
    if (card and card['secret'] is None) or (not card and whisper_payload(row['content'])):
        raise UserError('悄悄话格式无效，未保存修改。')
    if content == row['content']:
        return row
    if previous_content is not None and row['content'] != previous_content:
        raise UserError('消息已在另一端修改，请重新打开核对。')
    changes = {'message_id': message_id, 'content': content, 'edited_at': now()}
    _change_messages(chat, [(idx, row)], lambda: chat.store.update_record(chat.path, idx, changes))
    return {**row, **changes}


def favorite_message(chat, message_id, favorite):
    idx, row = message_record(chat, message_id, archive=True)
    if row.get('role') not in ('user', 'assistant') or row.get('recalled'):
        raise UserError('这条消息不能收藏。')
    if type(favorite) is not bool:
        raise UserError('收藏状态无效。')
    chat.store.update_record(chat.path, idx, {'message_id': message_id, 'favorite': favorite})
    return {**row, 'favorite': favorite}


def answers(reply, row):
    if reply.get('role') != 'assistant' or reply.get('print_receipt'):
        return False
    if ids := reply.get('input_message_ids'):
        return row['message_id'] in ids
    return bool(row.get('request_id') and reply.get('request_id') == row['request_id'])


def check_recallable(chat, message_id, role='user'):
    try:
        idx, row = message_record(chat, message_id, archive=role == "user")
    except MessageNotFound as exc:
        rid = chat.turn.request_id
        current = next(
            ((i, r) for i, r in enumerate(chat_rows(chat))
             if r.get('message_id') == message_id and r.get('request_id') == rid),
            None,
        ) if role == 'assistant' and rid else None
        if current is None:
            raise RecallRejected(str(exc)) from exc
        idx, row = current
    if row.get('role') != role or role not in ('user', 'assistant') or row.get('recalled'):
        raise RecallRejected('这条消息不能撤回。')
    if (dt := _parse_iso(row.get('time'))) is None:
        raise RecallRejected('这条消息的发送时间无法确认，不能撤回。')
    if not 0 <= datetime.now(timezone.utc).timestamp() - dt.timestamp() <= 120:
        raise RecallRejected('消息只能在发送后两分钟内撤回。')
    if role == 'user' and any(answers(e, row) for e in chat_rows(chat)):
        raise RecallRejected(identity_text('{character_name} 已经处理了这条消息，不能再撤回。', chat.cfg))
    return idx, row


def recall_message(chat, message_id, role='user'):
    _, row = check_recallable(chat, message_id, role)
    if role == 'assistant' and is_replaced_reply(chat, row):
        raise RecallRejected('This reply is being replaced, not withdrawn.')
    if row.get('source') == 'qq':
        if role != 'assistant':
            raise RecallRejected('请在原 QQ 会话撤回自己发到 QQ 的消息。')
        if (bridge := chat.mcp_services.channel('qq')) is None:
            raise RecallRejected('原 QQ 账号未连接。')
        try:
            bridge.withdraw_main(message_id, row.get('qq_message_id'))
        except (OSError, ValueError, UserError) as exc:
            raise RecallRejected(f'QQ 撤回未确认：{exc}') from exc
    return finish_message_recall(chat, message_id, role, qq_message_id=row.get('qq_message_id')) or row


def finish_message_recall(chat, message_id, role, *, qq_message_id=None):
    original = next(((i, r) for i, r in enumerate(chat_rows(chat))
                     if r.get('message_id') == message_id and r.get('role') == role and not r.get('recalled')
                     and (qq_message_id is None or (r.get('source') == 'qq' and r.get('qq_message_id') == qq_message_id))), None)
    if not original:
        return None
    changes = {
        'message_id': message_id, 'content': '[Message recalled]', 'recalled': True, 'media': None,
        'attachments': [], 'capture_source': None, 'virtual_card': None, 'virtual_card_event': None, 'reply_to': None,
    }
    _change_messages(chat, [original], lambda: chat.store.update_record(chat.path, original[0], changes))
    return original[1]


def publish_own_recall(chat, row):
    if callable(cb := getattr(chat, 'message_recalled', None)):
        cb(row)


def recall_context(chat):
    now_ts = datetime.now(timezone.utc).timestamp()
    cands = [r for r in reversed(chat.model_history_events)
             if current_assistant_reply(chat, r)
             and (dt := _parse_iso(r.get('time'))) is not None and 0 <= now_ts - dt.timestamp() <= 120]
    if not cands:
        return None
    lines = '\n'.join(
        f"- message_id={r['message_id']}: {character_chat_text(r['content'], r['message_id'])[:300]}"
        for r in cands)
    return 'Internal recall candidates for unsend. Keep IDs out of chat.\n' + lines


def self_facts(cfg, budget, memory=None, capabilities=()):
    """(stable, changing): stable prefix is cacheable; changing tail carries time and budget."""
    stamp = budget.clock()
    weekday = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')[datetime.fromisoformat(stamp).weekday()]
    tools = {s['function']['name']: s['function'] for s in capabilities or ()}
    voice = 'voice' in tools.get('bubble_up', {}).get('parameters', {}).get('properties', {})
    memory_fact = 'You have no long-term memory; after restart you know only restored recent rounds. '
    if memory:
        memory_fact = identity_text('Long-term memory: {user_name} can read, edit and delete notes on the memory page. ', cfg)
        if 'hold' in tools:
            memory_fact += 'You decide what to save with hold, even without an explicit request. '
    stable = fill(identity_text(prompts.text('system.facts'), cfg), {
        'name': json.dumps(cfg.name, ensure_ascii=False), 'provider': json.dumps(cfg.provider_name, ensure_ascii=False),
        'model': json.dumps(cfg.provider['model'], ensure_ascii=False), 'rounds': str(cfg.history_rounds),
        'memory': memory_fact,
        'tools': '' if capabilities else 'There are no tools attached to this request. ',
        'voice': 'You can speak in voice messages with bubble_up voice: true. ' if voice else 'You have no voice. ',
        'capabilities': '',
        'maintenance': '',
    })
    return stable, f'Local time: {stamp} ({weekday}).\n' + budget.context_line(stamp, cfg.id)


def read_receipts(chat, records=None):
    receipts = {}
    for r in processing_records(chat, records):
        for mid in r.get('viewed_message_ids', ()):
            receipts.setdefault(mid, r['time'])
    return receipts


def autonomy_message_note(message, facts):
    if (
        message['role'] != 'assistant' or not message.get('autonomy_run_id')
        or message.get('recalled') or (fact := facts.get(message.get('message_id'))) is None
    ):
        return ''
    last_user, wakes = fact
    place = f", after: {message['autonomy_origin']}" if isinstance(message.get('autonomy_origin'), str) and message['autonomy_origin'] else ''
    channel = f" via {message['source'].upper()}" if external_chat_source(message.get('source')) else ''
    unit = 'time' if wakes == 1 else 'times'
    since = (
        f'; she had not written since {local_time_label(last_user)}; '
        f'you had woken and messaged her {wakes} {unit} since'
    ) if last_user else ''
    return f'\n[p.s. you sent this on your own during an autonomous wake{channel}{place}{since}]'


def record_read_receipts(chat, message_ids):
    # A tool bubble can already be on screen before the turn refreshes in-memory history.
    visible = {message_id_for(r) for r in chat.store.read_incremental(chat.path)[chat.session_start:]
               if r.get('role') == 'assistant' and r.get('origin', 'reply') == 'reply'
               and not r.get('print_receipt') and is_shared_chat_message(r)}
    if new := (set(message_ids) & visible) - read_receipts(chat).keys():
        chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', {'viewed_message_ids': sorted(new)})
