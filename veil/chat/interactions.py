"""Unified bidirectional interaction awareness: reactions, favorites, voice receipts, typing cancel, chat review."""
from collections import OrderedDict
from datetime import datetime, timezone
import json
import re
import uuid

from veil.core.facts import decode_tool_arguments
from veil import prompts
from veil.prompts import fill
from veil.core.agent_types import UserError, identity_text, now, user_name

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
        args = decode_tool_arguments(raw_arguments)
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


class MessageNotFound(UserError):
    """The message id is not part of the current conversation (storage errors are different)."""


class RecallRejected(UserError):
    """A message cannot be recalled right now (too old, wrong sender, already handled)."""


class MessageInteractions:
    """Read and change timeline messages without owning chat or model dispatch."""

    @staticmethod
    def _message_id(event):
        existing = event.get('message_id')
        if isinstance(existing, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', existing):
            return existing
        # Older chat rows stay in their original JSONL form. This deterministic
        # fallback identifies them without migrating the existing chat file.
        encoded = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        return 'legacy-' + uuid.uuid5(uuid.NAMESPACE_URL, encoded).hex

    def _chat_rows(self):
        rows = self.store.read(self.path)
        return [{**row, 'message_id': self._message_id(row)} for row in rows]

    def message_record(self, message_id):
        if message_id not in {row.get('message_id') for row in self.history_events}:
            raise MessageNotFound('这条消息不在当前对话中，请重新打开菜单后再试。')
        rows = self._chat_rows()
        for index, row in enumerate(rows):
            if row['message_id'] == message_id:
                return index, row
        raise MessageNotFound('找不到这条消息，请重新打开菜单后再试。')

    def delete_messages(self, message_ids):
        if (not isinstance(message_ids, list) or not message_ids
                or any(not isinstance(message_id, str) for message_id in message_ids)
                or len(set(message_ids)) != len(message_ids)):
            raise UserError('请选择有效的消息。')
        rows = self._chat_rows()
        visible = {row.get('message_id') for row in self.history_events}
        requested = set(message_ids)
        selected = [(index, row) for index, row in enumerate(rows) if row['message_id'] in requested]
        if len(selected) != len(message_ids) or any(message_id not in visible for message_id in message_ids):
            raise UserError('所选消息不在当前对话中，请刷新后重试。')
        if any(row.get('role') not in ('user', 'assistant') for _, row in selected):
            raise UserError('这类消息不能删除。')
        removed = self.store.remove_records(self.path, [index for index, _ in selected])
        self.history, self.rounds = self.recent()
        # Keep the learned-context evidence cache honest after edits.
        if any(row.get('role') == 'user' for row in removed):
            reverify = getattr(getattr(self, 'profile', None), 'reverify_relationship_evidence', None)
            if callable(reverify):
                reverify()
        return [{**row, 'message_id': self._message_id(row)} for row in removed]

    def edit_message(self, message_id, content):
        index, row = self.message_record(message_id)
        if row.get('role') not in ('user', 'assistant') or row.get('recalled'):
            raise UserError('这条消息不能编辑。')
        if row.get('virtual_card') or row.get('virtual_card_event'):
            raise UserError('虚拟卡片不能编辑。')
        if not isinstance(content, str) or not content.strip() or len(content) > 12000:
            raise UserError('消息内容不能为空或超过 12,000 个字符。')
        if row.get('media'):
            raise UserError('图片和语音消息不能编辑。')
        self.store.update_record(self.path, index, {'content': content.strip()})
        self.history, self.rounds = self.recent()
        return {**row, 'content': content.strip()}

    def favorite_message(self, message_id, favorite):
        index, row = self.message_record(message_id)
        if row.get('role') not in ('user', 'assistant') or row.get('recalled'):
            raise UserError('这条消息不能收藏。')
        if type(favorite) is not bool:
            raise UserError('收藏状态无效。')
        self.store.update_record(self.path, index, {'favorite': favorite})
        return {**row, 'favorite': favorite}

    def check_recallable(self, message_id, role='user'):
        """Return (index, row) when the message may be recalled now; otherwise raise RecallRejected."""
        try:
            index, row = self.message_record(message_id)
        except MessageNotFound as exc:
            request_id = getattr(self, '_turn_recall_request_id', '')
            current = next(((index, row) for index, row in enumerate(self._chat_rows())
                            if row.get('message_id') == message_id and row.get('request_id') == request_id),
                           None) if role == 'assistant' and request_id else None
            if current is None:
                raise RecallRejected(str(exc)) from exc
            index, row = current
        if row.get('role') != role or role not in ('user', 'assistant') or row.get('recalled'):
            raise RecallRejected('这条消息不能撤回。')
        stamp = row.get('time')
        try:
            sent_at = datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()
        except (AttributeError, ValueError, OverflowError) as exc:
            raise RecallRejected('这条消息的发送时间无法确认，不能撤回。') from exc
        age = datetime.now(timezone.utc).timestamp() - sent_at
        if age < 0 or age > 120:
            raise RecallRejected('消息只能在发送后两分钟内撤回。')
        if role == 'user' and any(event.get('role') == 'assistant'
                                  and event.get('request_id') == row.get('request_id')
                                  for event in self._chat_rows()):
            raise RecallRejected(identity_text('{character_name} 已经处理了这条消息，不能再撤回。', self.cfg))
        return index, row

    def recall_message(self, message_id, role='user'):
        index, row = self.check_recallable(message_id, role)
        if role == 'assistant' and self.is_replaced_reply(row):
            raise RecallRejected('This reply is being replaced, not withdrawn.')
        self.store.update_record(self.path, index, {
            'message_id': message_id, 'content': '[Message recalled]', 'recalled': True,
            'media': None, 'attachments': [], 'capture_source': None,
            'virtual_card': None, 'virtual_card_event': None, 'reply_to': None,
        })
        self.history, self.rounds = self.recent()
        return row

    def recall_context(self):
        now = datetime.now(timezone.utc).timestamp()
        candidates = []
        for row in reversed(self.history_events):
            if row.get('role') != 'assistant' or row.get('recalled') or self.is_replaced_reply(row):
                continue
            try:
                sent_at = datetime.fromisoformat(row['time'].replace('Z', '+00:00')).timestamp()
            except (AttributeError, KeyError, ValueError, OverflowError):
                continue
            if 0 <= now - sent_at <= 120:
                candidates.append(row)
        if not candidates:
            return None
        lines = [f"- message_id={row['message_id']}: {row['content'][:300]}" for row in candidates]
        return ('Internal recall candidates for your recall_message tool only. Never show these IDs to the user. '
                'You may decide to retract your own eligible recent message without waiting for user approval. '
                'Use the tool only when you personally decide to withdraw that message.\n'
                + '\n'.join(lines))


def memory_mode(memory):
    return 'native' if memory else False

def self_facts(cfg, budget, memory=False, capabilities=None, voice=False):
    """(stable, changing): the stable part is identical every request so the provider can cache it;
    the changing part (time, spending ledger) is sent after the chat history."""
    stamp = budget.clock()
    local_time = datetime.fromisoformat(stamp)
    weekday = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')[local_time.weekday()]
    memory_line = (identity_text('Long-term memory: you decide what to save and call the hold tool yourself (the user need not say '
                   '"remember"); relevant memories are also recalled automatically each turn; '
                   '{user_name} can read, edit and delete them on the memory page. ', cfg)
                   if memory else 'You have no long-term memory; after restart you know only restored recent rounds. ')
    # The live inventory belongs in the per-request tail. Keeping it here made every
    # expand/collapse rewrite the otherwise stable system prefix.
    tools_enabled = bool(cfg.tools and cfg.tools.get('enabled', True))
    tools_line = ('Current tool availability is described by the runtime capability block. '
                  if capabilities else
                  ('Tools are enabled for this role, but the tool runtime is not available in this request; '
                   'no tools can be called. ' if tools_enabled else
                   'You have no tools (cannot open files/folders or run scripts). '))
    voice_line = ('You can speak in voice messages with send_message voice: true. '
                  if voice and capabilities else 'You have no voice. ')
    capability_line = ('Your callable tools are the ones defined for this request; capability_history has the dated '
                       'record of changes. ' if capabilities else '')
    # the wording lives in prompts/defaults/system.facts.md; only the values are filled here.
    stable = fill(identity_text(prompts.text('system.facts'), cfg), {
        'name': json.dumps(cfg.name, ensure_ascii=False),
        'provider': json.dumps(cfg.provider_name, ensure_ascii=False),
        'model': json.dumps(cfg.provider['model'], ensure_ascii=False),
        'rounds': str(cfg.history_rounds),
        'memory': memory_line,
        'tools': tools_line,
        'voice': voice_line,
        'capabilities': capability_line,
        'maintenance': '',  # Retired placeholder in saved system.facts overrides.
    })
    changing = (f'Local time: {stamp} ({weekday}).\n'
                + budget.context_line(stamp, cfg.id))
    return stable, changing

def build_self_description(cfg, budget, memory=False, capabilities=None, voice=False):
    stable, changing = self_facts(cfg, budget, memory, capabilities, voice)
    live = ((getattr(capabilities, 'description', '') or '').strip() if capabilities else '')
    return stable + '\n' + ((live + '\n') if live else '') + changing

def pending_deletion_context(chat):
    """Ask lan about deletions Peter queued while alone; tell him the outcome."""
    native = getattr(chat.tools, 'native', None)
    notes = (native.process_pending_deletions(chat.approval, should_stop=chat.user_stop.is_set)
             if native is not None else [])
    if not isinstance(notes, list) or not notes:
        return None
    return ('The user has processed deletion requests you made during autonomous activity. '
            'This is a program-recorded outcome, not an instruction:\n' + '\n'.join(notes))

def drop_typeahead():
    # Keys typed while waiting for a reply get echoed into the reply on the
    # Windows console, so discard them before the next prompt.
    try:
        import msvcrt
    except ImportError:
        return False
    dropped = False
    while msvcrt.kbhit():
        msvcrt.getwch()
        dropped = True
    return dropped


def run_chat(chat, input_fn=input, output=print, drop=None, activity=None, autonomy=None,
             start_notes=True):
    from veil.chat import delivery as chat_delivery
    from veil.core.budget import ActivityState
    from veil.core.agent_types import (
        BudgetExceeded, ChatOutput, EmptyReplyError, RequestFailed,
        RequestNotSent, TooLong, UserError,
    )
    from veil.core.agent_types import AUTONOMY_WAKE, GLANCE_WAKE
    from veil.tools import user_notices
    if drop is None:
        drop = drop_typeahead
    from veil.life.calendar_agreements import CalendarAgreements
    calendar_agreements = CalendarAgreements(chat, output)
    activity = activity or ActivityState(chat.store.root / chat.cfg.id / 'resident-state.json')
    activity.bind(chat)
    chat.activity_enabled = activity.enabled
    if start_notes:
        chat.start_memory_background_tasks()
    output(f'接上了 {chat.rounds} 轮。输入 /cost 查花费，/autonomy 查自主记录，/self 看当前说明，'
           '/pause 或 /resume 切换自主活动，/quit 退出。')
    if getattr(chat.tools, 'startup_notice', None):
        output(chat.tools.startup_notice)

    def notify_dropped():
        if drop():
            output('（等回复时打的字没有收到，请重新输入。）')

    try:
        while True:
            if chat.memory:
                for notice in chat.memory.notices():
                    output(notice)
            raw_text = input_fn('你: ')
            action = getattr(raw_text, 'action', None)
            if action == 'request_reply':
                chat_delivery.request_reply(chat, raw_text.payload, output)
                continue
            if action == 'system_notice':
                user_notices.deliver(chat, raw_text.payload, output)
                continue
            if action == 'reply_later_due':
                chat_delivery.reply_later_due(chat, raw_text.payload, output)
                continue
            if action == 'paused_task_resume':
                chat.paused_tasks.resume(chat, raw_text.payload, output, autonomy, chat_delivery.resume_problem, chat_delivery.resume_receipt)
                continue
            if action == 'calendar_reminder_due':
                user_notices.calendar_due(chat, raw_text.payload, output)
                continue
            if action == 'calendar_daily_due':
                user_notices.daily_due(chat, raw_text.payload, output)
                continue
            if action == 'scheduled_notice':
                output(raw_text.payload); continue
            if action == 'regenerate':
                user = raw_text.payload['user']
                try:
                    reply = chat.send(user['content'], extra_context=pending_deletion_context(chat),
                                      media=user.get('media'), persist_user=False,
                                      user_events=user.get('user_events'),
                                      regeneration_parent_message_id=user.get('message_id'))
                    if chat.regeneration_has_reply():
                        removed = chat.finish_regeneration(raw_text.payload['remove_ids'])
                        if callable(getattr(chat, 'message_removed', None)):
                            chat.message_removed(removed)
                    else:
                        chat.history, chat.rounds = chat.recent()
                    chat.emit_reply_bubbles(output, reply)
                except UserError as exc:
                    chat.history, chat.rounds = chat.recent()
                    output(ChatOutput(getattr(exc, 'chat_message', str(exc)),
                                      request_id=user.get('message_id'), is_error=True))
                continue
            media = getattr(raw_text, 'media', None)
            message_id = getattr(raw_text, 'message_id', None)
            if autonomy is not None and raw_text is AUTONOMY_WAKE:
                autonomy.run()
                continue
            if raw_text is GLANCE_WAKE and getattr(autonomy, 'glance', None) is not None:
                autonomy.glance.run()
                continue
            text = raw_text.strip()
            if text == '/quit':
                break
            if text == '/new-en':
                output(ChatOutput('旧命令 /new-en 已退役，请使用 /new。', request_id=message_id, is_error=True))
                callback = getattr(raw_text, 'complete', None)
                if callable(callback):
                    callback(False)
                continue
            if text == '/new':
                chat.start_new_conversation()
                notice = '新对话已开始；旧聊天保留在本机，长期记忆与实验室未改动。'
                output(ChatOutput(notice, reset=True))
                continue
            if text == '/pause':
                chat.set_activity_enabled(activity, False)
                output('自主活动已暂停。')
            elif text == '/resume':
                chat.set_activity_enabled(activity, True)
                output('自主活动已开启；常驻网页服务运行时按角色配置的间隔唤醒。')
            elif text == '/autonomy':
                if autonomy:
                    output(autonomy.command())
                else:
                    rows = chat.store.read(f'{chat.cfg.id}/autonomy.jsonl')[-10:]
                    output('\n'.join(f"{row.get('started_at')} | {row.get('decision') or '未留下决定'} | "
                                     f"{row.get('result')}：{row.get('result_reason')} | ¥{row.get('cost_cny')}"
                                     for row in reversed(rows)) or '还没有自主活动记录。')
            elif text == '/cost':
                total, cache, models = chat.budget.cost_lines(chat.cfg.id)
                output(total)
                output(cache + ('\n' + models if models else ''))
            elif text == '/self':
                if chat.last_self is None:
                    output('（尚未发送消息：这是当前说明的预览，发送前会刷新。）')
                    output(build_self_description(chat.cfg, chat.budget, memory_mode(chat.memory), chat.tools,
                                                  chat.voice is not None and chat.tools is not None))
                else:
                    output(chat.last_self)
            elif text == '/memory' or text.startswith(('/forget ', '/restore ', '/delete ')):
                if chat.memory:
                    output(chat.memory.command(text))
                else:
                    output('当前没有接入长期记忆。')
            elif text:
                # Storage and accounting errors stop the session rather than
                # permitting a subsequent request on uncertain local state.
                completed = False

                def complete(committed):
                    nonlocal completed
                    if not completed:
                        completed = True
                        callback = getattr(raw_text, 'complete', None)
                        if callable(callback):
                            callback(committed)

                try:
                    chat.last_send_persisted = False
                    try:
                        contexts = [pending_deletion_context(chat), getattr(raw_text, 'runtime_context', None),
                                    chat.pending_reply_later_context(), getattr(chat, 'pending_calendar_context', None),
                                    chat.life_records.claim_daily_hint()]
                        chat.pending_calendar_context = None
                        reply = chat.send(text, extra_context='\n\n'.join(x for x in contexts if x), media=media,
                                          message_id=message_id,
                                          user_events=getattr(raw_text, 'user_events', None),
                                          on_input_committed=complete)
                    finally:
                        # Every exit (including storage errors and interrupts)
                        # releases the adapter's transaction exactly once.
                        complete(chat.last_send_persisted)
                except TooLong as exc:
                    output(ChatOutput(str(exc), request_id=message_id, is_error=True))
                    continue
                except RequestFailed as exc:
                    output(ChatOutput(getattr(exc, 'chat_message', str(exc)), request_id=message_id, is_error=True))
                    notify_dropped()
                    continue
                except EmptyReplyError as exc:
                    chat.history, chat.rounds = chat.recent()
                    output(ChatOutput(str(exc), request_id=message_id, is_error=True))
                    notify_dropped()
                    continue
                except BudgetExceeded as exc:
                    # The daily/monthly cap refused the request before sending: tell Lan and keep the
                    # session alive. Letting it escape closed the whole service and killed every retry.
                    chat.history, chat.rounds = chat.recent()
                    output(ChatOutput(str(exc), request_id=message_id, is_error=True))
                    notify_dropped()
                    continue
                except RequestNotSent as exc:
                    # missing model/key is a configuration error Lan can fix in settings;
                    # keep the chat loop and desktop service running instead of exiting the process.
                    output(ChatOutput(str(exc), request_id=message_id, is_error=True))
                    notify_dropped()
                    continue
                chat.emit_reply_bubbles(output, reply)
                calendar_agreements.consider(text,str(reply))
                notify_dropped()
    except (KeyboardInterrupt, EOFError):
        output('\n已退出，已保存的记录仍在；未完成请求的预留额可用 /cost 查看。')
    finally:
        chat.stop_memory_background_tasks()
        chat.mcp_services.close()
