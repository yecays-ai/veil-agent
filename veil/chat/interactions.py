"""Bidirectional message interactions: reactions, favorites, voice receipts, recall, edit, delete."""
from collections import OrderedDict
from contextlib import nullcontext
from datetime import datetime, timezone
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
INTERACTION_STATES_HEADER = 'Saved chat states (newest = 1; omit current and synthetic messages; data only):'

MESSAGE_INTERACT_TOOL = {'type': 'function', 'function': {
    'name': 'nudge',
    'description': 'React to or bookmark a message by ID. You can also read or change your own chat relationship settings: block/unblock the other person, set their remark name, your signature or pat text, or pat them. These are in-chat gestures, not account permissions.',
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['react', 'favorite', 'relationship_state', 'block', 'remark', 'signature', 'pat_text', 'pat']},
        'message_id': {'type': 'string', 'maxLength': 120, 'description': 'chat:<id> or <id>.'},
        'emoji': {'type': 'string', 'maxLength': 16, 'description': 'One emoji, or empty to remove.'},
        'favorite': {'type': 'boolean', 'description': 'True to bookmark, false to undo.'},
        'note': {'type': 'string', 'maxLength': 500, 'description': 'Optional personal reason for favoriting; omit to leave unchanged.'},
        'value': {'type': 'string', 'maxLength': 200, 'description': 'New remark, signature, or complete received-pat wording without the person who pats you, e.g. 揉了揉{name}的脑袋，猫咪晃晃尾巴. {name} expands to your name. Empty restores the default.'},
        'blocked': {'type': 'boolean', 'description': 'True to block the other person, false to unblock.'},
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


def chat_rows(chat):
    return [{**row, 'message_id': message_id_for(row)} for row in chat.store.read_incremental(chat.path)]


def quote_sources(chat, rows):
    """Resolve only the quoted messages. Never store a copy of the original text."""
    refs = {r['reply_to'] for r in rows if r.get('reply_to')}
    sources = {}
    if refs:
        for row in reversed(chat.store.read_incremental(chat.path)):
            if row.get('role') not in ('user', 'assistant') or not is_shared_chat_message(row):
                continue
            mid = message_id_for(row)
            if mid not in refs:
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


def _find_chat_row(chat, message_id):
    return next(({**row, 'message_id': message_id} for row in reversed(chat.store.read_incremental(chat.path))
                 if not row.get('deleted') and message_id_for(row) == message_id), None)


def processing_records(chat, records=None):
    return chat.store.read_incremental(f'{chat.cfg.id}/{PROCESSING_LOG}') if records is None else records


def read_interactions(chat, records=None):
    return [{**r['interaction'], 'at': r['interaction'].get('at') or r.get('time') or ''}
            for r in processing_records(chat, records)
            if isinstance(r, dict) and isinstance(r.get('interaction'), dict) and isinstance(r['interaction'].get('kind'), str)]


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
    if (event.get('actor') == 'user' or event.get('kind') in ('wallet', 'wallet_transfer_failed', 'bookkeeping', 'relationship', 'whisper_opened')) and callable(cb := getattr(chat, 'interaction_updated', None)):
        row = _find_chat_row(chat, event['message_id']) if event.get('message_id') else None
        if item := interaction_activity(chat, event, row):
            cb({'kind': 'user_activity', **item, 'offer_reply': offer_reply, 'emoji': event.get('emoji'),
                **({'relationship': relationship_state(chat)} if event['kind'] == 'relationship' else {})})


def _in_cooldown(chat, kind, actor, seconds):
    current = _parse_iso(now())
    prev = next((_parse_iso(e.get('at')) for e in reversed(read_interactions(chat)) if e.get('kind') == kind and e.get('actor') == actor), None)
    return bool(prev and current and (current - prev).total_seconds() < seconds)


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
        elif actor == 'user' and kind in ('voice_transcript', 'voice_played', 'voice_replayed'):
            v = st.setdefault('voice', {'transcript_viewed': False, 'play_state': 'unplayed', 'play_count': 0})
            if kind == 'voice_transcript':
                v['transcript_viewed'] = True
            elif kind == 'voice_replayed' or ev.get('state') == 'played_complete':
                v['play_state'], v['play_count'] = 'complete', max(2 if kind == 'voice_replayed' else 1, int(v.get('play_count', 0)) + 1)
            elif ev.get('state') == 'played_partial' and v.get('play_state') != 'complete':
                v['play_state'] = 'partial'
    return states


def _voice_status_label(voice, reader):
    ps, viewed, count = voice.get('play_state', 'unplayed'), bool(voice.get('transcript_viewed')), int(voice.get('play_count', 0))
    if ps == 'complete':
        return f'Voice listened to {count} times by {reader}' if count > 1 else f'Voice listened to by {reader}'
    if ps == 'partial':
        return f'Voice partially played{" and transcript viewed" if viewed else ""} by {reader}'
    return f'Voice transcript viewed by {reader}, audio not played' if viewed else ''


def is_interaction_states_note(message):
    return message['role'] == 'user' and str(message.get('content', '')).startswith(INTERACTION_STATES_HEADER)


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
    if not (states := project_message_states(chat, read_interactions(chat, records))):
        return None
    seen_user, lines = False, []
    for pos, ev in enumerate(reversed([e for e in events if e['role'] in ('user', 'assistant')]), 1):
        if ev.get('recalled'):
            continue
        seen_user |= ev.get('role') == 'user'
        mid = _clean_message_id(ev.get('message_id'))
        if not (st := states.get(mid) if mid else None):
            continue
        notes = []
        if not seen_user and ev.get('role') == 'assistant' and _is_voice_row(ev) and st.get('voice'):
            if label := _voice_status_label(st['voice'], reader):
                notes.append(label)
        if parts := [f'{reader if w == "user" else "you"}: {e}' for w, e in st.get('reactions', {}).items()
                     if not (reaction_notice and w == 'user' and mid == reaction_notice[0] and e == reaction_notice[2])]:
            notes.append('Reactions: ' + ', '.join(parts))
        if st.get('character_favorite'):
            notes.append('Favorited by you')
        if notes:
            lines.append(f'- chat:{mid} (position {pos}): {"; ".join(notes)}')
    if not lines:
        return None
    body = wrap_untrusted_tool_data('interaction_states', INTERACTION_STATES_HEADER, '\n'.join(reversed(lines)))
    return {'role': 'user', 'content': body}


def interaction_activity(chat, event, row=None, *, include_partial=False):
    kind = event['kind']
    character = event.get('actor') == 'character'
    if kind == 'relationship':
        actor, other = (chat.cfg.name, user_name(chat.cfg)) if character else (user_name(chat.cfg), chat.cfg.name)
        action, value = event['action'], event['value']
        if action == 'pat':
            body = (value or '拍了拍{name}').replace('{name}', other) if event.get('pat_template') else f'拍了拍 {other}' + (f' {value}' if value else '')
            text = f'{actor} {body}'
        elif action == 'block':
            text = f'{actor} ' + ('拉黑了' if value else '解除了对') + other + ('' if value else '的拉黑')
        else:
            field = {'remark': f'{other} 的备注', 'signature': '自己的个性签名', 'pat_text': '自己的拍一拍文案'}[action]
            text = f'{actor} 修改了{field}：{value or "（已清空）"}'
    elif kind == 'wallet_transfer_failed':
        text = f"{chat.cfg.name} 转账失败：余额不足（¥{event['available_cents']/100:.2f}）"
    elif kind == 'bookkeeping':
        actor = chat.cfg.name if character else user_name(chat.cfg)
        member = chat.cfg.name if event['memberId'] == 'peter' else user_name(chat.cfg)
        action = {'add_transaction': '记录', 'edit_transaction': '修改', 'delete_transaction': '删除'}[event['action']]
        direction = '收入' if event['type'] == 'income' else '支出'
        cents = event['amount_cents']
        owner = f" {member} 的" if actor != member else "一笔"
        text = f"{actor} {action}了{owner}{direction} ¥{cents // 100}.{cents % 100:02d}：{event['title']}"
    elif kind == 'wallet':
        actor = chat.cfg.name if character else user_name(chat.cfg)
        action = {'reward': '奖励', 'fine': '罚款', 'save': '存入储蓄罐', 'withdraw': '取出储蓄',
                  'goal': '设置储蓄目标', 'gift': '赠送', 'expense': '支出', 'owe': '记下欠款', 'owed': '记下应收', 'edit': '修改钱包记录', 'delete': '删除钱包记录'}.get(event['action'])
        cents = event['amount_cents']
        text = f"{actor} {action} ¥{cents // 100}.{cents % 100:02d}（零花钱账户）" + (f"：{event['reason']}" if event['reason'] else '')
    elif kind in ('voice_listened', 'voice_played', 'voice_replayed', 'voice_transcript', 'voice_transcript_read'):
        actor = '{character_name}' if character else '{user_name}'
        owner = ' {user_name} 的' if character else ' {character_name} 的' if row and row.get('role') == 'assistant' else '自己的' if row else '一条'
        transcript = kind in ('voice_transcript', 'voice_transcript_read')
        action = '查看了' if transcript else '又听了一遍' if kind == 'voice_replayed' else (
            '完整听了' if kind == 'voice_listened' or event.get('state') == 'played_complete' else '听了部分' if include_partial else '')
        content = row.get('content', '') if row and not row.get('recalled') else ''
        if character and content:
            media = row.get('media') or {}
            info = chat.voice_info(media.get('id')) if getattr(chat, 'voice_info', None) else None
            content = (info or media).get('transcript', '')
        quote = _snippet(content)
        when = event.get('voice_time') or (row.get('time') if row else None)
        stamp = local_time_label(when) if when else ''
        suffix = f'（原消息 {stamp}）' if stamp and stamp != local_time_label(event['at']) else ''
        text = identity_text(f'{actor} {action}{owner}语音' + ('转文字' if transcript else ''), chat.cfg) if action else ''
        if text:
            text += (f'「{quote}」' if quote else '') + suffix
    elif kind == 'whisper_opened':
        text = f'{chat.cfg.name} 拆开了悄悄话'
    elif character:
        name = chat.cfg.name
        text = (f'{name} 给消息贴了 {event["emoji"]}' if kind == 'react' else
                f'{name} 收藏了消息' if kind == 'favorite' else
                f'{name} 正在回顾过去的聊天' + (f'（{event["period"]}）' if event.get('period') else '')
                if kind == 'chat_review' and event.get('announce') else '')
        if text and row and not row.get('recalled') and (quote := _snippet(character_chat_text(row.get('content'), row.get('message_id')), 50)):
            text += f' 「{quote}」'
    else:
        reader = user_name(chat.cfg)
        if kind == 'typing_cancelled':
            text = f'{reader} 输入后清空了草稿，未发送'
        else:
            owner = f' {chat.cfg.name} 的' if row and row.get('role') == 'assistant' else '自己的' if row else '一条'
            action = {'react': f'给{owner}消息贴了 {event.get("emoji", "")}', 'unreact': f'取消了在{owner}消息上的表情',
                      'favorite': f'收藏了{owner}消息', 'unfavorite': f'取消收藏了{owner}消息'}.get(kind, '')
            preview = _snippet(character_chat_text(row['content'], row.get('message_id'))) if row and not row.get('recalled') else ''
            quote = f'「{preview}」' if preview else ''
            when = local_time_label(row['time']) if row and row.get('time') else ''
            suffix = f'（原消息 {when}）' if when and when != local_time_label(event['at']) else ''
            text = f'{reader} {action}{quote}{suffix}' if action else ''
    return {'text': text, 'time': event['at'], 'message_id': event.get('message_id'),
            **({'optional_interaction': True} if kind in ('react', 'unreact', 'favorite', 'unfavorite', 'chat_review', 'typing_cancelled') else {}),
            **({'pat_actor': event['actor'], 'pat_body': body} if kind == 'relationship' and event['action'] == 'pat' else {})} if text else None


def recent_interaction_activity(chat, *, after='', exclude=None, include_partial=False, include_character=False, interaction_events=None, chat_events=None):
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
            elif not (kind in ('favorite', 'voice_listened', 'voice_replayed', 'voice_transcript_read', 'whisper_opened', 'wallet', 'wallet_transfer_failed', 'bookkeeping', 'relationship') or (kind == 'chat_review' and ev.get('announce'))):
                continue
        elif actor != 'user' or (kind == 'react' and (mid, ev['at'], emoji) == exclude):
            continue
        if cutoff is None or ((at := _parse_iso(ev['at'])) is not None and at > cutoff):
            events.append(ev)
    if not events:
        return []
    rows = {message_id_for(r): r for r in (chat.store.read_incremental(chat.path) if chat_events is None else chat_events)
            if not r.get('deleted')}
    if not include_character:
        events = [ev for ev in events if not is_replaced_reply(chat, ev)
                  and character_can_read_chat(rows.get(ev.get('message_id')) or {})]
    done = {e['message_id'] for e in events if e.get('state') == 'played_complete'} if include_partial else set()
    return [item for e in events[-80:] if (item := interaction_activity(chat, e, rows.get(e.get('message_id')),
                                                                        include_partial=include_partial and e.get('message_id') not in done))]


def private_interaction_notices(chat, *, after='', exclude=None, chat_events=None, interaction_events=None):
    items = recent_interaction_activity(chat, after=after, exclude=exclude, include_partial=True,
                                        chat_events=chat_events, interaction_events=interaction_events)
    return _interaction_notices(items)


def footprint_notices(chat):
    from veil.phone_activity import phone_events
    cutoff = _parse_iso((getattr(chat, 'history_window', None) or {}).get('cutoff'))
    events = phone_events(chat.store.root / chat.cfg.id, cutoff.timestamp() if cutoff else 0)
    return _interaction_notices(events, footprints=True)


def _interaction_notices(items, *, footprints=False):
    buckets = OrderedDict()
    for item in items:
        dt = _parse_iso(item['time'])
        key = dt.astimezone().strftime(f'%Y-%m-%d %H:{(dt.astimezone().minute // 10) * 10:02d}') if dt else ''
        buckets.setdefault(key, []).append(item)
    if footprints:
        return [{'time': group[-1]['time'], 'bucket': key,
                 'content': '\n'.join(f"{item['time'][11:19]} · {item['text']}" for item in group)}
                for key, group in buckets.items()]
    return [{'role': 'system', 'origin': 'private_interaction_notice', 'private_notice': True,
             'time': items[-1]['time'], 'content': '\n'.join(
                 f"{local_time_label(i['time'])} · {i['text']}" + (f" [chat:{i['message_id']}]" if i['message_id'] else '')
                 for i in items)} for items in buckets.values()]


def record_user_reaction(chat, message_id, emoji):
    if not (mid := _clean_message_id(message_id)):
        raise UserError('无效的消息标识。')
    row = _find_chat_row(chat, mid)
    if row is None or row.get('role') not in ('user', 'assistant') or row.get('recalled'):
        raise UserError('这条消息无法添加表情回应。')
    cleaned, all_ev = _clean_emoji(emoji), read_interactions(chat)
    reactions = dict(project_message_states(chat, all_ev).get(mid, {}).get('reactions') or {})
    current = reactions.get('user', '')
    if not cleaned or cleaned == current:
        if current:
            _append_event(chat, {'kind': 'unreact', 'actor': 'user', 'message_id': mid, 'emoji': current})
            reactions.pop('user', None)
    else:
        prior = any(e.get('message_id') == mid and e.get('kind') == 'react' and e.get('actor') == 'user' for e in all_ev)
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
    if (row := _find_chat_row(chat, mid)) is None or row.get('recalled') or not _is_voice_row(row):
        raise UserError('找不到对应的语音消息。')
    all_ev = read_interactions(chat)
    voice = dict(project_message_states(chat, all_ev).get(mid, {}).get('voice') or {})
    new_ev = None
    if state == 'transcript_viewed' and not voice.get('transcript_viewed'):
        new_ev = {'kind': 'voice_transcript', 'actor': 'user', 'message_id': mid}
    elif state == 'played_partial' and voice.get('play_state') not in ('partial', 'complete'):
        new_ev = {'kind': 'voice_played', 'actor': 'user', 'message_id': mid, 'state': 'played_partial'}
    elif state == 'played_complete':
        new_ev = {'kind': 'voice_replayed' if voice.get('play_state') == 'complete' else 'voice_played',
                  'actor': 'user', 'message_id': mid, 'state': 'played_complete'}
    if new_ev:
        all_ev.append(_append_event(chat, new_ev))
    return project_message_states(chat, all_ev).get(mid, {}).get('voice', {})



def record_character_voice_listen(chat, message_id, media_id, request_id, tool_call_id, *, replay=False, transcript=False):
    mid, media_id = _clean_message_id(message_id), str(media_id or '')
    if not mid or not MESSAGE_ID_RE.fullmatch(media_id) or not isinstance(request_id, str) or not request_id or not isinstance(tool_call_id, str) or not tool_call_id:
        return False
    row = _find_chat_row(chat, mid)
    media = row.get('media') if row else None
    if row is None or row.get('role') != 'user' or row.get('recalled') or not _is_voice_row(row) or not isinstance(media, dict) or media.get('id') != media_id:
        return False
    kind = 'voice_transcript_read' if transcript else 'voice_replayed' if replay else 'voice_listened'
    events = read_interactions(chat)
    if any(e.get('actor') == 'character' and e.get('kind') == kind and e.get('message_id') == mid
           and e.get('request_id') == request_id and e.get('tool_call_id') == tool_call_id for e in events):
        return False
    field = 'read_count' if transcript else 'listen_count'
    kinds = ('voice_transcript_read',) if transcript else ('voice_listened', 'voice_replayed')
    count = 1 + sum(e.get('actor') == 'character' and e.get('kind') in kinds and e.get('message_id') == mid for e in events)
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


def record_typing_cancelled(chat):
    if _in_cooldown(chat, 'typing_cancelled', 'user', 60):
        return False
    _append_event(chat, {'kind': 'typing_cancelled', 'actor': 'user'})
    return True


def record_character_chat_review(chat, *, since=None, until=None, found=False):
    if not found:
        return False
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
    row = _find_chat_row(chat, mid)
    if row is None or row.get('role') not in ('user', 'assistant') or row.get('recalled') or (row['role'] == 'user' and row.get('delivery_rejected')):
        return 'That message could not be found or cannot be interacted with.', '被拒绝', 'nudge'
    st, cb = project_message_states(chat).get(mid, {}), getattr(chat, 'interaction_updated', None)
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
    return row.get('role') == 'assistant' and not any(row.get(k) for k in ('print_receipt', 'virtual_card', 'virtual_card_event', 'recalled', 'delivery_rejected'))


def is_replaced_reply(chat, row):
    return bool(chat.turn.regeneration_parent_message_id and row.get('message_id') in chat.turn.regeneration_replaced_ids)


def is_private_note_reply(chat, row):
    is_card = row.get('role') == 'assistant' and row.get('virtual_card') and not row.get('recalled')
    return (replaceable_reply(row) or is_card) and not is_replaced_reply(chat, row)


def private_note_replies(chat):
    return [r for r in chat.store.read_incremental(chat.path)
            if ('heart_note' in r or r.get('heart_idea') or r.get('heart_followup'))
            and (is_private_note_reply(chat, r) or (r.get('role') == 'user' and r.get('heart_followup') and not r.get('recalled')))]


def private_note_sources(chat, replies=None):
    return {src for r in (private_note_replies(chat) if replies is None else replies) if not r.get('virtual_card')
            for note in (r, r.get('heart_followup')) if isinstance(note, dict) and note.get('heart_idea')
            and isinstance(src := (note.get('request_id') or r.get('request_id')), str)}


def attach_private_note(chat, request_id, message_ids, note):
    target = None
    with chat.store.mutex:
        rows = chat.store.read_incremental(chat.path)
        for idx in range(len(rows) - 1, -1, -1):
            if rows[idx].get('request_id') == request_id and is_private_note_reply(chat, rows[idx]):
                chat.store.update_record(chat.path, idx, {'heart_followup': note})
                target = rows[idx]
                break
        if target is None and chat.turn.silent_chosen:
            for idx in range(len(rows) - 1, -1, -1):
                r = rows[idx]
                if (
                    r.get('role') == 'user' and not r.get('recalled')
                    and (r.get('request_id') == request_id or (message_ids and r.get('message_id') == message_ids[-1]))
                ):
                    chat.store.update_record(chat.path, idx, {'heart_followup': {**note, 'request_id': request_id}})
                    return True
    if target is not None and callable(cb := getattr(chat, 'interaction_updated', None)):
        has_heart = bool(note['heart_note'] or target.get('heart_note') or target.get('heart_idea'))
        cb({'kind': 'heart', 'message_id': target.get('message_id'), 'has_heart': has_heart})
    return target is not None


def message_record(chat, message_id, *, archive=False):
    if not archive and message_id not in {r.get('message_id') for r in chat.history_events}:
        raise MessageNotFound('这条消息不在当前对话中，请重新打开菜单后再试。')
    if match := next(((i, {**row, 'message_id': message_id}) for i, row in enumerate(chat.store.read_incremental(chat.path))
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
                if i >= len(current) or {**current[i], 'message_id': message_id_for(current[i])} != row:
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


def edit_message(chat, message_id, content):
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
    if reply.get('role') != 'assistant':
        return False
    if ids := reply.get('input_message_ids'):
        return row['message_id'] in ids
    return bool(row.get('request_id') and reply.get('request_id') == row['request_id'])


def check_recallable(chat, message_id, role='user'):
    try:
        idx, row = message_record(chat, message_id, archive=role == "user")
    except MessageNotFound as exc:
        rid = chat.turn.recall_request_id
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


def recall_context(chat):
    now_ts = datetime.now(timezone.utc).timestamp()
    cands = [r for r in reversed(chat.model_history_events)
             if r.get('role') == 'assistant' and not r.get('recalled') and not is_replaced_reply(chat, r)
             and (dt := _parse_iso(r.get('time'))) is not None and 0 <= now_ts - dt.timestamp() <= 120]
    if not cands:
        return None
    lines = '\n'.join(
        f"- message_id={r['message_id']}: {character_chat_text(r['content'], r['message_id'])[:300]}"
        for r in cands)
    return ('Internal recall candidates for your unsend tool only. Never show these IDs to the user. '
            'You may decide to retract your own eligible recent message without waiting for user approval. '
            'Use the tool only when you personally decide to withdraw that message.\n' + lines)


def memory_mode(memory):
    return 'native' if memory else False


def self_facts(cfg, budget, memory=False, capabilities=None, voice=False):
    """(stable, changing): stable prefix is cacheable; changing tail carries time and budget."""
    stamp = budget.clock()
    weekday = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')[datetime.fromisoformat(stamp).weekday()]
    tools_on = bool(cfg.tools and cfg.tools.get('enabled', True))
    stable = fill(identity_text(prompts.text('system.facts'), cfg), {
        'name': json.dumps(cfg.name, ensure_ascii=False), 'provider': json.dumps(cfg.provider_name, ensure_ascii=False),
        'model': json.dumps(cfg.provider['model'], ensure_ascii=False), 'rounds': str(cfg.history_rounds),
        'memory': (identity_text('Long-term memory: you decide what to save and call the hold tool yourself (the user need not say '
                                 '"remember"); relevant memories are also recalled automatically each turn; '
                                 '{user_name} can read, edit and delete them on the memory page. ', cfg)
                   if memory else 'You have no long-term memory; after restart you know only restored recent rounds. '),
        'tools': ('Current tool availability is described by the runtime capability block. ' if capabilities else
                  'Tools are enabled for this role, but the tool runtime is not available in this request; no tools can be called. '
                  if tools_on else 'You have no tools (cannot open files/folders or run scripts). '),
        'voice': 'You can speak in voice messages with bubble_up voice: true. ' if voice and capabilities else 'You have no voice. ',
        'capabilities': (
            'Your callable tools are the ones defined for this request; patch_notes has the dated record of changes. '
            if capabilities else ''
        ),
        'maintenance': '',
    })
    return stable, f'Local time: {stamp} ({weekday}).\n' + budget.context_line(stamp, cfg.id)


def build_self_description(cfg, budget, memory=False, capabilities=None, voice=False):
    stable, changing = self_facts(cfg, budget, memory, capabilities, voice)
    live = (getattr(capabilities, 'description', '') or '').strip() if capabilities else ''
    return stable + '\n' + ((live + '\n') if live else '') + changing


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
               and not r.get('recalled') and not r.get('delivery_rejected')}
    if new := (set(message_ids) & visible) - read_receipts(chat).keys():
        chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', {'viewed_message_ids': sorted(new)})
