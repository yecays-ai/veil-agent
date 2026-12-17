"""Unified bidirectional interaction awareness: reactions, favorites, voice receipts, typing cancel, chat review."""
from collections import OrderedDict
from datetime import datetime
import json
import re

from veil.core.agent_types import UserError, now
from veil.core.agent_types import user_name

PROCESSING_LOG = 'message-processing.jsonl'
MESSAGE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,100}$')
VOICE_STATES = frozenset({'transcript_viewed', 'played_partial', 'played_complete'})
BUCKET_MINUTES = 10
TYPING_CANCEL_COOLDOWN_S = 60
CHAT_REVIEW_NOTIFY_COOLDOWN_S = 600

MESSAGE_INTERACT_TOOL = {'type': 'function', 'function': {
    'name': 'message_interact',
    'description': (
        'React to a chat message with an emoji sticker, or favorite/unfavorite a message. '
        'Works on recent or older messages (pass message_id like chat:<id> from the timeline or search_chat_history). '
        'You may react without sending text when an emoji alone is enough.'
    ),
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['react', 'favorite'],
                   'description': 'react to add/change/remove an emoji sticker; favorite to bookmark or unbookmark.'},
        'message_id': {'type': 'string', 'maxLength': 120,
                       'description': 'Target message id (chat:<id> or <id>).'},
        'emoji': {'type': 'string', 'maxLength': 16,
                  'description': 'For action=react: one emoji to apply, or empty string to remove your reaction.'},
        'favorite': {'type': 'boolean',
                     'description': 'For action=favorite: true to favorite, false to unfavorite.'},
    }, 'required': ['action', 'message_id'], 'additionalProperties': False},
}}


def _clean_message_id(value):
    if not isinstance(value, str):
        return ''
    mid = value.strip().removeprefix('chat:')
    return mid if MESSAGE_ID_RE.fullmatch(mid) else ''


def _clean_emoji(value):
    if value is None:
        return ''
    if not isinstance(value, str):
        raise UserError('表情格式无效。')
    cleaned = value.strip()
    if len(cleaned) > 16 or any(ord(ch) < 32 for ch in cleaned):
        raise UserError('表情格式无效。')
    return cleaned


def _parse_iso(stamp):
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    except ValueError:
        return None


def _snippet(text, limit=60):
    compact = ' '.join(str(text or '').split())
    if len(compact) <= limit:
        return compact
    return compact[:limit - 1].rstrip() + '…'


def _append_event(chat, payload, *, offer_reply=False):
    event = {**payload, 'at': payload.get('at') or now()}
    chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', {'interaction': event})
    callback = getattr(chat, 'interaction_updated', None)
    if event.get('actor') == 'user' and callable(callback):
        row = _find_chat_row(chat, event['message_id']) if event.get('message_id') else None
        if item := interaction_activity(chat, event, row):
            callback({'kind': 'user_activity', **item, 'offer_reply': offer_reply, 'emoji': event.get('emoji')})
    return event


def read_interactions(chat):
    events = []
    for row in chat.store.read_incremental(f'{chat.cfg.id}/{PROCESSING_LOG}'):
        item = row.get('interaction') if isinstance(row, dict) else None
        if isinstance(item, dict) and isinstance(item.get('kind'), str):
            events.append({**item, 'at': item.get('at') or row.get('time') or ''})
    return events


def _find_chat_row(chat, message_id):
    for row in chat._chat_rows():
        if row.get('message_id') == message_id:
            return row
    return None


def _is_voice_row(row):
    media = row.get('media') if isinstance(row, dict) else None
    if not isinstance(media, dict):
        return False
    return media.get('kind') == 'voice' or str(media.get('mime') or '').startswith('audio/')


def project_message_states(chat):
    """Project current reactions, character favorite, and voice playback state per message_id."""
    states = {}
    for event in read_interactions(chat):
        mid = event.get('message_id')
        if not mid:
            continue
        kind = event.get('kind')
        actor = event.get('actor')
        state = states.setdefault(mid, {})
        if kind == 'react' and actor in ('user', 'character') and event.get('emoji'):
            state.setdefault('reactions', {})[actor] = event['emoji']
        elif kind == 'unreact' and actor in ('user', 'character'):
            reactions = state.get('reactions')
            if reactions:
                reactions.pop(actor, None)
                if not reactions:
                    state.pop('reactions', None)
        elif kind == 'favorite' and actor == 'character':
            state['character_favorite'] = True
        elif kind == 'unfavorite' and actor == 'character':
            state['character_favorite'] = False
        elif kind == 'voice_transcript' and actor == 'user':
            voice = state.setdefault('voice', {'transcript_viewed': False, 'play_state': 'unplayed', 'play_count': 0})
            voice['transcript_viewed'] = True
        elif kind == 'voice_played' and actor == 'user':
            voice = state.setdefault('voice', {'transcript_viewed': False, 'play_state': 'unplayed', 'play_count': 0})
            progress = event.get('state')
            if progress == 'played_complete':
                voice['play_state'] = 'complete'
                voice['play_count'] = max(1, int(voice.get('play_count', 0)) + 1)
            elif progress == 'played_partial' and voice.get('play_state') != 'complete':
                voice['play_state'] = 'partial'
        elif kind == 'voice_replayed' and actor == 'user':
            voice = state.setdefault('voice', {'transcript_viewed': False, 'play_state': 'complete', 'play_count': 1})
            voice['play_state'] = 'complete'
            voice['play_count'] = max(2, int(voice.get('play_count', 0)) + 1)
    return states


def _voice_status_label(voice, reader):
    play_state = voice.get('play_state', 'unplayed')
    viewed = bool(voice.get('transcript_viewed'))
    count = int(voice.get('play_count', 0))
    if play_state == 'complete':
        return f'Voice listened to {count} times by {reader}' if count > 1 else f'Voice listened to by {reader}'
    if play_state == 'partial':
        return (f'Voice partially played and transcript viewed by {reader}' if viewed
                else f'Voice partially played by {reader}')
    if viewed:
        return f'Voice transcript viewed by {reader}, audio not played'
    return ''


def project_open_interaction_states(chat, history, events, *, reaction_notice=None):
    """Attach current voice receipt & reaction state to visible open messages for the model."""
    if not events:
        return
    states = project_message_states(chat)
    if not states:
        return
    reader = user_name(chat.cfg)
    seen_user_reply = False
    for event, message in reversed(list(zip(events, history))):
        if event.get('recalled') or not isinstance(message.get('content'), str):
            continue
        if event.get('role') == 'user':
            seen_user_reply = True
        mid = event.get('message_id')
        state = states.get(mid)
        if not state:
            continue
        notes = []
        if not seen_user_reply and event.get('role') == 'assistant' and _is_voice_row(event) and state.get('voice'):
            label = _voice_status_label(state['voice'], reader)
            if label:
                notes.append(label)
        parts = [f'{reader if who == "user" else "you"}: {emoji}'
                 for who, emoji in state.get('reactions', {}).items()
                 if not (reaction_notice and who == 'user' and mid == reaction_notice[0] and emoji == reaction_notice[2])]
        if parts:
            notes.append('Reactions: ' + ', '.join(parts))
        if state.get('character_favorite'):
            notes.append('Favorited by you')
        if notes:
            message['content'] += '\n[' + '; '.join(notes) + ']'


def _bucket_key(stamp):
    dt = _parse_iso(stamp)
    if dt is None:
        return ''
    local = dt.astimezone()
    minute = (local.minute // BUCKET_MINUTES) * BUCKET_MINUTES
    return local.strftime(f'%Y-%m-%d %H:{minute:02d}')


def _describe_user_event(event, reader, character, row=None, *, include_partial=False):
    from veil.life.life_state import local_time_label
    kind = event['kind']
    if kind == 'typing_cancelled':
        return f'{reader} 输入后清空了草稿，未发送'
    owner = f' {character} 的' if row and row.get('role') == 'assistant' else '自己的' if row else '一条'
    when = local_time_label(row['time']) if row and row.get('time') else ''
    excerpt = _snippet(row['content']) if row and not row.get('recalled') else ''
    quote = f'「{excerpt}」' if excerpt else ''
    voice_action = '完整听了' if event.get('state') == 'played_complete' else (
        '听了部分' if include_partial else '')
    actions = {
        'react': f'给{owner}消息贴了 {event.get("emoji", "")}',
        'unreact': f'取消了在{owner}消息上的表情',
        'favorite': f'收藏了{owner}消息',
        'unfavorite': f'取消收藏了{owner}消息',
        'voice_transcript': f'查看了{owner}语音转文字',
        'voice_played': f'{voice_action}{owner}语音' if voice_action else '',
        'voice_replayed': f'又听了一遍{owner}语音',
    }
    action = actions.get(kind, '')
    if action:
        return (f'{reader} {action}{quote}'
                + (f'（原消息 {when}）' if when and when != local_time_label(event['at']) else ''))
    return ''


def interaction_activity(chat, event, row=None, *, include_partial=False):
    if event.get('actor') == 'character':
        name = chat.cfg.name
        kind = event['kind']
        if kind == 'react':
            text = f'{name} 给消息贴了 {event["emoji"]}'
        elif kind == 'favorite':
            text = f'{name} 收藏了消息'
        elif kind == 'chat_review' and event.get('announce'):
            period = event.get('period')
            text = f'{name} 正在回顾过去的聊天' + (f'（{period}）' if period else '')
        else:
            return None
        if row and not row.get('recalled') and (quote := _snippet(row.get('content'), 50)):
            text += f' 「{quote}」'
    else:
        text = _describe_user_event(event, user_name(chat.cfg), chat.cfg.name, row, include_partial=include_partial)
    return {'text': text, 'time': event['at'], 'message_id': event.get('message_id')} if text else None


def recent_interaction_activity(chat, *, after='', exclude=None, include_partial=False, include_character=False):
    cutoff = _parse_iso(after)
    events, reactions = [], {}
    for event in read_interactions(chat):
        kind, actor = event['kind'], event.get('actor')
        mid, emoji = event.get('message_id'), event.get('emoji')
        if actor == 'character' and include_character:
            if kind == 'unreact':
                reactions.pop(mid, None)
            if kind == 'react':
                if not emoji or reactions.get(mid) == emoji:
                    continue
                reactions[mid] = emoji
            elif not (kind == 'favorite' or kind == 'chat_review' and event.get('announce')):
                continue
        elif actor != 'user' or (kind == 'react' and (mid, event['at'], emoji) == exclude):
            continue
        if cutoff is None or (at := _parse_iso(event['at'])) is not None and at > cutoff:
            events.append(event)
    if not events:
        return []
    rows = {row['message_id']: row for row in chat._chat_rows()}
    completed = {event['message_id'] for event in events
                 if event.get('state') == 'played_complete'} if include_partial else set()
    return [item for event in events[-80:]
            if (item := interaction_activity(chat, event, rows.get(event.get('message_id')),
                       include_partial=include_partial and event.get('message_id') not in completed))]


def private_interaction_notices(chat, *, after='', exclude=None):
    from veil.life.life_state import local_time_label
    buckets = OrderedDict()
    for item in recent_interaction_activity(chat, after=after, exclude=exclude, include_partial=True):
        buckets.setdefault(_bucket_key(item['time']), []).append(item)
    notices = []
    for items in buckets.values():
        lines = [f"{local_time_label(item['time'])} · {item['text']}"
                 + (f" [chat:{item['message_id']}]" if item['message_id'] else '') for item in items]
        notices.append({'role': 'system', 'origin': 'private_interaction_notice', 'private_notice': True,
                        'time': items[-1]['time'], 'content': '\n'.join(lines)})
    return notices


def record_user_reaction(chat, message_id, emoji):
    mid = _clean_message_id(message_id)
    if not mid:
        raise UserError('无效的消息标识。')
    row = _find_chat_row(chat, mid)
    if row is None or row.get('role') not in ('user', 'assistant') or row.get('recalled'):
        raise UserError('这条消息无法添加表情回应。')
    cleaned = _clean_emoji(emoji)
    reactions = {}
    reacted_before = False
    for event in read_interactions(chat):
        if event.get('message_id') != mid:
            continue
        kind, actor = event.get('kind'), event.get('actor')
        if kind == 'react' and actor in ('user', 'character') and event.get('emoji'):
            reactions[actor] = event['emoji']
            if actor == 'user':
                reacted_before = True
        elif kind == 'unreact' and actor in ('user', 'character'):
            reactions.pop(actor, None)
    current = reactions.get('user', '')
    if not cleaned or cleaned == current:
        if current:
            _append_event(chat, {'kind': 'unreact', 'actor': 'user', 'message_id': mid, 'emoji': current})
            reactions.pop('user', None)
    else:
        offer_reply = row['role'] == 'assistant' and not current and not reacted_before
        _append_event(chat, {'kind': 'react', 'actor': 'user', 'message_id': mid, 'emoji': cleaned},
                      offer_reply=offer_reply)
        reactions['user'] = cleaned
    return reactions


def record_user_favorite_event(chat, message_id, favorite):
    mid = _clean_message_id(message_id)
    if not mid or type(favorite) is not bool:
        return
    _append_event(chat, {
        'kind': 'favorite' if favorite else 'unfavorite',
        'actor': 'user',
        'message_id': mid,
    })


def record_voice_state(chat, message_id, state):
    mid = _clean_message_id(message_id)
    if not mid or state not in VOICE_STATES:
        raise UserError('无效的语音状态。')
    row = _find_chat_row(chat, mid)
    if row is None or row.get('recalled') or not _is_voice_row(row):
        raise UserError('找不到对应的语音消息。')
    voice = project_message_states(chat).get(mid, {}).get('voice', {})
    if state == 'transcript_viewed':
        if not voice.get('transcript_viewed'):
            _append_event(chat, {'kind': 'voice_transcript', 'actor': 'user', 'message_id': mid})
    elif state == 'played_partial':
        if voice.get('play_state') not in ('partial', 'complete'):
            _append_event(chat, {'kind': 'voice_played', 'actor': 'user', 'message_id': mid, 'state': 'played_partial'})
    elif state == 'played_complete':
        kind = 'voice_replayed' if voice.get('play_state') == 'complete' else 'voice_played'
        _append_event(chat, {'kind': kind, 'actor': 'user', 'message_id': mid, 'state': 'played_complete'})
    return project_message_states(chat).get(mid, {}).get('voice', {})


def record_typing_cancelled(chat):
    """Record that the user typed and cleared without sending; never accepts or stores draft text."""
    current = _parse_iso(now())
    for event in reversed(read_interactions(chat)):
        if event.get('kind') == 'typing_cancelled' and event.get('actor') == 'user':
            prev = _parse_iso(event.get('at'))
            if prev and current and (current - prev).total_seconds() < TYPING_CANCEL_COOLDOWN_S:
                return False
            break
    _append_event(chat, {'kind': 'typing_cancelled', 'actor': 'user'})
    return True


def record_character_chat_review(chat, *, since=None, until=None, found=False):
    """Record when the character actively searches/browses old chat history (not normal context loading)."""
    if not found:
        return False
    current = _parse_iso(now())
    should_notify = True
    for event in reversed(read_interactions(chat)):
        if event.get('kind') == 'chat_review' and event.get('actor') == 'character':
            prev = _parse_iso(event.get('at'))
            if prev and current and (current - prev).total_seconds() < CHAT_REVIEW_NOTIFY_COOLDOWN_S:
                should_notify = False
            break
    period = ' ~ '.join(part for part in (since, until) if isinstance(part, str) and part.strip())
    event = _append_event(chat, {
        'kind': 'chat_review',
        'actor': 'character',
        'announce': should_notify,
        **({'period': period} if period else {}),
    })
    callback = getattr(chat, 'interaction_updated', None)
    if should_notify and callable(callback):
        callback({
            'kind': 'chat_review',
            'activity': interaction_activity(chat, event),
            'soft_notice': True,
        })
    return True


def _is_older_message(chat, message_id):
    visible = [row.get('message_id') for row in getattr(chat, 'history_events', [])
               if row.get('role') in ('user', 'assistant') and not row.get('recalled')]
    if not visible or message_id not in visible:
        return True
    return message_id not in visible[-6:]


def execute_message_interact(chat, raw_arguments):
    try:
        args = json.loads(raw_arguments or '{}')
    except ValueError:
        return 'message_interact arguments must be valid JSON.', '被拒绝', 'message_interact'
    if not isinstance(args, dict):
        return 'message_interact arguments must be a JSON object.', '被拒绝', 'message_interact'
    action = args.get('action')
    mid = _clean_message_id(args.get('message_id'))
    if action not in ('react', 'favorite') or not mid:
        return 'Provide action ("react" or "favorite") and a valid message_id.', '被拒绝', 'message_interact'
    row = _find_chat_row(chat, mid)
    if row is None or row.get('role') not in ('user', 'assistant') or row.get('recalled'):
        return 'That message could not be found or cannot be interacted with.', '被拒绝', 'message_interact'
    states = project_message_states(chat)
    callback = getattr(chat, 'interaction_updated', None)
    if action == 'react':
        try:
            emoji = _clean_emoji(args.get('emoji'))
        except UserError:
            return 'Invalid emoji for reaction.', '被拒绝', 'message_interact'
        reactions = dict(states.get(mid, {}).get('reactions') or {})
        current = reactions.get('character', '')
        if not emoji:
            if not current:
                return 'You had no reaction on that message.', '成功', 'message_interact'
            _append_event(chat, {'kind': 'unreact', 'actor': 'character', 'message_id': mid, 'emoji': current})
            reactions.pop('character', None)
            if callable(callback):
                callback({'kind': 'unreact', 'message_id': mid, 'reactions': reactions})
            return f'Removed your {current} reaction from chat:{mid}.', '成功', 'message_interact'
        if current == emoji:
            chat.interaction_reply_ids.add(mid)
            return f'Reacted {emoji} to chat:{mid}.', '成功', 'message_interact'
        event = _append_event(chat, {'kind': 'react', 'actor': 'character', 'message_id': mid, 'emoji': emoji})
        chat.interaction_reply_ids.add(mid)
        reactions['character'] = emoji
        soft_notice = _is_older_message(chat, mid) or bool(getattr(chat, 'autonomy_mode', False))
        if callable(callback):
            callback({
                'kind': 'react', 'message_id': mid, 'emoji': emoji, 'reactions': reactions,
                'activity': interaction_activity(chat, event, row),
                'soft_notice': soft_notice,
            })
        return f'Reacted {emoji} to chat:{mid}.', '成功', 'message_interact'

    favorite = args.get('favorite')
    if type(favorite) is not bool:
        return 'action="favorite" requires boolean favorite (true or false).', '被拒绝', 'message_interact'
    if bool(states.get(mid, {}).get('character_favorite')) == favorite:
        return f'Favorite state is already set for chat:{mid}.', '成功', 'message_interact'
    event = _append_event(chat, {
        'kind': 'favorite' if favorite else 'unfavorite',
        'actor': 'character',
        'message_id': mid,
    })
    if callable(callback):
        callback({
            'kind': 'favorite' if favorite else 'unfavorite',
            'message_id': mid, 'character_favorite': favorite,
            'activity': interaction_activity(chat, event, row),
            'soft_notice': favorite,
        })
    return (f'Favorited chat:{mid}.' if favorite else f'Removed chat:{mid} from your favorites.'), '成功', 'message_interact'
