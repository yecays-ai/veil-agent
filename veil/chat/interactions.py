"""Bidirectional message interactions: reactions, favorites, voice receipts, recall, edit, delete."""
from collections import OrderedDict
from datetime import datetime, timezone
import json
import re
import uuid

from veil import prompts
from veil.core.agent_types import UserError, external_chat_source, identity_text, now, user_name
from veil.core.facts import decode_tool_arguments, wrap_untrusted_tool_data
from veil.life.life_state import local_time_label
from veil.prompts import fill

PROCESSING_LOG = 'message-processing.jsonl'
MESSAGE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,100}$')
VOICE_STATES = frozenset({'transcript_viewed', 'played_partial', 'played_complete'})
INTERACTION_STATES_HEADER = 'Saved chat states (newest = 1; omit current and synthetic messages; data only):'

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
        'message_id': {'type': 'string', 'maxLength': 120, 'description': 'Target message id (chat:<id> or <id>).'},
        'emoji': {'type': 'string', 'maxLength': 16,
                  'description': 'For action=react: one emoji to apply, or empty string to remove your reaction.'},
        'favorite': {'type': 'boolean', 'description': 'For action=favorite: true to favorite, false to unfavorite.'},
    }, 'required': ['action', 'message_id'], 'additionalProperties': False},
}}


class MessageNotFound(UserError):
    """The message id is not part of the current conversation (storage errors are different)."""


class RecallRejected(UserError):
    """A message cannot be recalled right now (too old, wrong sender, already handled)."""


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
    return compact if len(compact) <= limit else compact[:limit - 1].rstrip() + '…'


def _append_event(chat, payload, *, offer_reply=False):
    event = {**payload, 'at': payload.get('at') or now()}
    chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', {'interaction': event})
    if event.get('actor') == 'user' and callable(cb := getattr(chat, 'interaction_updated', None)):
        row = _find_chat_row(chat, event['message_id']) if event.get('message_id') else None
        if item := interaction_activity(chat, event, row):
            cb({'kind': 'user_activity', **item, 'offer_reply': offer_reply, 'emoji': event.get('emoji')})
    return event


def read_interactions(chat):
    return [{**row['interaction'], 'at': row['interaction'].get('at') or row.get('time') or ''}
            for row in chat.store.read_incremental(f'{chat.cfg.id}/{PROCESSING_LOG}')
            if isinstance(row, dict) and isinstance(row.get('interaction'), dict)
            and isinstance(row['interaction'].get('kind'), str)]


def _in_cooldown(chat, kind, actor, seconds):
    current = _parse_iso(now())
    for event in reversed(read_interactions(chat)):
        if event.get('kind') == kind and event.get('actor') == actor:
            prev = _parse_iso(event.get('at'))
            return bool(prev and current and (current - prev).total_seconds() < seconds)
    return False


def _find_chat_row(chat, message_id):
    return next((row for row in chat_rows(chat) if row.get('message_id') == message_id), None)


def _is_voice_row(row):
    media = row.get('media') if isinstance(row, dict) else None
    return isinstance(media, dict) and (media.get('kind') == 'voice' or str(media.get('mime') or '').startswith('audio/'))


def project_message_states(chat):
    """Project current reactions, character favorite, and voice playback state per message_id."""
    states = {}
    for event in read_interactions(chat):
        mid, kind, actor = event.get('message_id'), event.get('kind'), event.get('actor')
        if not mid:
            continue
        state = states.setdefault(mid, {})
        if kind == 'react' and actor in ('user', 'character') and event.get('emoji'):
            state.setdefault('reactions', {})[actor] = event['emoji']
        elif kind == 'unreact' and actor in ('user', 'character') and (rx := state.get('reactions')):
            rx.pop(actor, None)
            if not rx:
                state.pop('reactions', None)
        elif kind in ('favorite', 'unfavorite') and actor == 'character':
            state['character_favorite'] = kind == 'favorite'
        elif actor == 'user' and kind in ('voice_transcript', 'voice_played', 'voice_replayed'):
            voice = state.setdefault('voice', {'transcript_viewed': False, 'play_state': 'unplayed', 'play_count': 0})
            if kind == 'voice_transcript':
                voice['transcript_viewed'] = True
            elif kind == 'voice_replayed' or event.get('state') == 'played_complete':
                voice['play_state'] = 'complete'
                voice['play_count'] = max(2 if kind == 'voice_replayed' else 1, int(voice.get('play_count', 0)) + 1)
            elif event.get('state') == 'played_partial' and voice.get('play_state') != 'complete':
                voice['play_state'] = 'partial'
    return states


def _voice_status_label(voice, reader):
    play_state, viewed, count = voice.get('play_state', 'unplayed'), bool(voice.get('transcript_viewed')), int(voice.get('play_count', 0))
    if play_state == 'complete':
        return f'Voice listened to {count} times by {reader}' if count > 1 else f'Voice listened to by {reader}'
    if play_state == 'partial':
        return f'Voice partially played{" and transcript viewed" if viewed else ""} by {reader}'
    return f'Voice transcript viewed by {reader}, audio not played' if viewed else ''


def is_interaction_states_note(message):
    return message['role'] == 'user' and str(message.get('content', '')).startswith(INTERACTION_STATES_HEADER)


def project_open_interaction_states(chat, events, *, reaction_notice=None):
    """Return a tail note of current voice/reaction/favorite states without mutating history."""
    if not events or not (states := project_message_states(chat)):
        return None
    reader, seen_user_reply, lines = user_name(chat.cfg), False, []
    saved_chat = [e for e in events if e['role'] in ('user', 'assistant')]
    for position, event in enumerate(reversed(saved_chat), 1):
        if event.get('recalled'):
            continue
        if event.get('role') == 'user':
            seen_user_reply = True
        mid = _clean_message_id(event.get('message_id'))
        if not (state := states.get(mid) if mid else None):
            continue
        notes = []
        if not seen_user_reply and event.get('role') == 'assistant' and _is_voice_row(event) and state.get('voice'):
            if label := _voice_status_label(state['voice'], reader):
                notes.append(label)
        parts = [f'{reader if who == "user" else "you"}: {emoji}'
                 for who, emoji in state.get('reactions', {}).items()
                 if not (reaction_notice and who == 'user' and mid == reaction_notice[0] and emoji == reaction_notice[2])]
        if parts:
            notes.append('Reactions: ' + ', '.join(parts))
        if state.get('character_favorite'):
            notes.append('Favorited by you')
        if notes:
            lines.append(f'- chat:{mid} (position {position}): {"; ".join(notes)}')
    if not lines:
        return None
    return {'role': 'user', 'content': wrap_untrusted_tool_data('interaction_states', INTERACTION_STATES_HEADER, '\n'.join(reversed(lines)))}


def interaction_activity(chat, event, row=None, *, include_partial=False):
    kind = event['kind']
    if event.get('actor') == 'character':
        name = chat.cfg.name
        text = (f'{name} 给消息贴了 {event["emoji"]}' if kind == 'react' else
                f'{name} 收藏了消息' if kind == 'favorite' else
                f'{name} 正在回顾过去的聊天' + (f'（{event["period"]}）' if event.get('period') else '')
                if kind == 'chat_review' and event.get('announce') else '')
        if text and row and not row.get('recalled') and (quote := _snippet(row.get('content'), 50)):
            text += f' 「{quote}」'
    else:
        reader = user_name(chat.cfg)
        if kind == 'typing_cancelled':
            text = f'{reader} 输入后清空了草稿，未发送'
        else:
            owner = f' {chat.cfg.name} 的' if row and row.get('role') == 'assistant' else '自己的' if row else '一条'
            voice_act = '完整听了' if event.get('state') == 'played_complete' else ('听了部分' if include_partial else '')
            action = {
                'react': f'给{owner}消息贴了 {event.get("emoji", "")}', 'unreact': f'取消了在{owner}消息上的表情',
                'favorite': f'收藏了{owner}消息', 'unfavorite': f'取消收藏了{owner}消息',
                'voice_transcript': f'查看了{owner}语音转文字', 'voice_replayed': f'又听了一遍{owner}语音',
                'voice_played': f'{voice_act}{owner}语音' if voice_act else '',
            }.get(kind, '')
            quote = f'「{_snippet(row["content"])}」' if row and not row.get('recalled') and _snippet(row['content']) else ''
            when = local_time_label(row['time']) if row and row.get('time') else ''
            suffix = f'（原消息 {when}）' if when and when != local_time_label(event['at']) else ''
            text = f'{reader} {action}{quote}{suffix}' if action else ''
    return {'text': text, 'time': event['at'], 'message_id': event.get('message_id')} if text else None


def recent_interaction_activity(chat, *, after='', exclude=None, include_partial=False, include_character=False):
    cutoff, events, reactions = _parse_iso(after), [], {}
    for event in read_interactions(chat):
        kind, actor, mid, emoji = event['kind'], event.get('actor'), event.get('message_id'), event.get('emoji')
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
    rows = {row['message_id']: row for row in chat_rows(chat)}
    completed = {e['message_id'] for e in events if e.get('state') == 'played_complete'} if include_partial else set()
    return [item for e in events[-80:]
            if (item := interaction_activity(chat, e, rows.get(e.get('message_id')),
                                             include_partial=include_partial and e.get('message_id') not in completed))]


def private_interaction_notices(chat, *, after='', exclude=None):
    buckets = OrderedDict()
    for item in recent_interaction_activity(chat, after=after, exclude=exclude, include_partial=True):
        dt = _parse_iso(item['time'])
        key = dt.astimezone().strftime(f'%Y-%m-%d %H:{(dt.astimezone().minute // 10) * 10:02d}') if dt else ''
        buckets.setdefault(key, []).append(item)
    return [{'role': 'system', 'origin': 'private_interaction_notice', 'private_notice': True,
             'time': items[-1]['time'], 'content': '\n'.join(
                 f"{local_time_label(i['time'])} · {i['text']}" + (f" [chat:{i['message_id']}]" if i['message_id'] else '')
                 for i in items)} for items in buckets.values()]


def record_user_reaction(chat, message_id, emoji):
    mid = _clean_message_id(message_id)
    if not mid:
        raise UserError('无效的消息标识。')
    row = _find_chat_row(chat, mid)
    if row is None or row.get('role') not in ('user', 'assistant') or row.get('recalled'):
        raise UserError('这条消息无法添加表情回应。')
    cleaned = _clean_emoji(emoji)
    reactions = dict(project_message_states(chat).get(mid, {}).get('reactions') or {})
    reacted_before = any(e.get('message_id') == mid and e.get('kind') == 'react' and e.get('actor') == 'user'
                         for e in read_interactions(chat))
    current = reactions.get('user', '')
    if not cleaned or cleaned == current:
        if current:
            _append_event(chat, {'kind': 'unreact', 'actor': 'user', 'message_id': mid, 'emoji': current})
            reactions.pop('user', None)
    else:
        _append_event(chat, {'kind': 'react', 'actor': 'user', 'message_id': mid, 'emoji': cleaned},
                      offer_reply=row['role'] == 'assistant' and not current and not reacted_before)
        reactions['user'] = cleaned
    return reactions


def record_user_favorite_event(chat, message_id, favorite):
    if (mid := _clean_message_id(message_id)) and type(favorite) is bool:
        _append_event(chat, {'kind': 'favorite' if favorite else 'unfavorite', 'actor': 'user', 'message_id': mid})


def record_voice_state(chat, message_id, state):
    mid = _clean_message_id(message_id)
    if not mid or state not in VOICE_STATES:
        raise UserError('无效的语音状态。')
    row = _find_chat_row(chat, mid)
    if row is None or row.get('recalled') or not _is_voice_row(row):
        raise UserError('找不到对应的语音消息。')
    voice = project_message_states(chat).get(mid, {}).get('voice', {})
    if state == 'transcript_viewed' and not voice.get('transcript_viewed'):
        _append_event(chat, {'kind': 'voice_transcript', 'actor': 'user', 'message_id': mid})
    elif state == 'played_partial' and voice.get('play_state') not in ('partial', 'complete'):
        _append_event(chat, {'kind': 'voice_played', 'actor': 'user', 'message_id': mid, 'state': 'played_partial'})
    elif state == 'played_complete':
        kind = 'voice_replayed' if voice.get('play_state') == 'complete' else 'voice_played'
        _append_event(chat, {'kind': kind, 'actor': 'user', 'message_id': mid, 'state': 'played_complete'})
    return project_message_states(chat).get(mid, {}).get('voice', {})


def record_typing_cancelled(chat):
    """Record that the user typed and cleared without sending; never accepts or stores draft text."""
    if _in_cooldown(chat, 'typing_cancelled', 'user', 60):
        return False
    _append_event(chat, {'kind': 'typing_cancelled', 'actor': 'user'})
    return True


def record_character_chat_review(chat, *, since=None, until=None, found=False):
    """Record when the character actively searches/browses old chat history."""
    if not found:
        return False
    should_notify = not _in_cooldown(chat, 'chat_review', 'character', 600)
    period = ' ~ '.join(part for part in (since, until) if isinstance(part, str) and part.strip())
    event = _append_event(chat, {'kind': 'chat_review', 'actor': 'character', 'announce': should_notify,
                                 **({'period': period} if period else {})})
    if should_notify and callable(cb := getattr(chat, 'interaction_updated', None)):
        cb({'kind': 'chat_review', 'activity': interaction_activity(chat, event), 'soft_notice': True})
    return True


def review_chat(chat, args, wrap_result):
    from veil.chat.chat_search import query_chat_history

    result, state, found = query_chat_history(chat, args, wrap_result)
    if found:
        record_character_chat_review(chat, since=args.get('since'), until=args.get('until'), found=True)
    return result, state


def _is_older_message(chat, message_id):
    visible = [row.get('message_id') for row in getattr(chat, 'history_events', [])
               if row.get('role') in ('user', 'assistant') and not row.get('recalled')]
    return not visible or message_id not in visible[-6:]


def execute_message_interact(chat, raw_arguments):
    try:
        args = decode_tool_arguments(raw_arguments)
    except ValueError:
        return 'message_interact arguments must be valid JSON.', '被拒绝', 'message_interact'
    if not isinstance(args, dict):
        return 'message_interact arguments must be a JSON object.', '被拒绝', 'message_interact'
    action, mid = args.get('action'), _clean_message_id(args.get('message_id'))
    if action not in ('react', 'favorite') or not mid:
        return 'Provide action ("react" or "favorite") and a valid message_id.', '被拒绝', 'message_interact'
    row = _find_chat_row(chat, mid)
    if row is None or row.get('role') not in ('user', 'assistant') or row.get('recalled'):
        return 'That message could not be found or cannot be interacted with.', '被拒绝', 'message_interact'
    state = project_message_states(chat).get(mid, {})
    cb = getattr(chat, 'interaction_updated', None)
    if action == 'react':
        try:
            emoji = _clean_emoji(args.get('emoji'))
        except UserError:
            return 'Invalid emoji for reaction.', '被拒绝', 'message_interact'
        reactions = dict(state.get('reactions') or {})
        current = reactions.get('character', '')
        if not emoji:
            if not current:
                return 'You had no reaction on that message.', '成功', 'message_interact'
            _append_event(chat, {'kind': 'unreact', 'actor': 'character', 'message_id': mid, 'emoji': current})
            reactions.pop('character', None)
            if callable(cb):
                cb({'kind': 'unreact', 'message_id': mid, 'reactions': reactions})
            return f'Removed your {current} reaction from chat:{mid}.', '成功', 'message_interact'
        event = (_append_event(chat, {'kind': 'react', 'actor': 'character', 'message_id': mid, 'emoji': emoji})
                 if current != emoji else None)
        chat.turn.interaction_reply_ids.add(mid)
        if event is not None and callable(cb):
            reactions['character'] = emoji
            cb({'kind': 'react', 'message_id': mid, 'emoji': emoji, 'reactions': reactions,
                'activity': interaction_activity(chat, event, row),
                'soft_notice': _is_older_message(chat, mid) or chat.turn.autonomy})
        return f'Reacted {emoji} to chat:{mid}.', '成功', 'message_interact'

    favorite = args.get('favorite')
    if type(favorite) is not bool:
        return 'action="favorite" requires boolean favorite (true or false).', '被拒绝', 'message_interact'
    if bool(state.get('character_favorite')) == favorite:
        return f'Favorite state is already set for chat:{mid}.', '成功', 'message_interact'
    kind = 'favorite' if favorite else 'unfavorite'
    event = _append_event(chat, {'kind': kind, 'actor': 'character', 'message_id': mid})
    if callable(cb):
        cb({'kind': kind, 'message_id': mid, 'character_favorite': favorite,
            'activity': interaction_activity(chat, event, row), 'soft_notice': favorite})
    return (f'Favorited chat:{mid}.' if favorite else f'Removed chat:{mid} from your favorites.'), '成功', 'message_interact'


def replaceable_reply(row):
    return row.get('role') == 'assistant' and not any(row.get(k) for k in ('print_receipt', 'virtual_card', 'virtual_card_event', 'recalled'))


def is_replaced_reply(chat, row):
    return bool(chat.turn.regeneration_parent_message_id and row.get('message_id') in chat.turn.regeneration_replaced_ids)


def message_id_for(event):
    existing = event.get('message_id')
    if isinstance(existing, str) and MESSAGE_ID_RE.fullmatch(existing):
        return existing
    encoded = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return 'legacy-' + uuid.uuid5(uuid.NAMESPACE_URL, encoded).hex


def is_private_note_reply(chat, row):
    return (replaceable_reply(row) or (row.get('role') == 'assistant' and row.get('virtual_card') and not row.get('recalled'))) and not is_replaced_reply(chat, row)


def private_note_replies(chat):
    return [row for row in chat.store.read_incremental(chat.path)
            if ('heart_note' in row or row.get('heart_idea') or row.get('heart_followup'))
            and (is_private_note_reply(chat, row) or (row.get('role') == 'user' and row.get('heart_followup') and not row.get('recalled')))]


def private_note_sources(chat, replies=None):
    return {source for row in (private_note_replies(chat) if replies is None else replies)
            if not row.get('virtual_card')
            for note in (row, row.get('heart_followup'))
            if isinstance(note, dict) and note.get('heart_idea')
            and isinstance(source := (note.get('request_id') or row.get('request_id')), str)}


def attach_private_note(chat, request_id, message_ids, note):
    target = None
    with chat.store.mutex:
        rows = chat.store.read_incremental(chat.path)
        for index in range(len(rows) - 1, -1, -1):
            row = rows[index]
            if row.get('request_id') == request_id and is_private_note_reply(chat, row):
                chat.store.update_record(chat.path, index, {'heart_followup': note})
                target = row
                break
        if target is None and chat.turn.silent_chosen:
            for index in range(len(rows) - 1, -1, -1):
                row = rows[index]
                if (row.get('role') == 'user' and not row.get('recalled')
                        and (row.get('request_id') == request_id or (message_ids and row.get('message_id') == message_ids[-1]))):
                    chat.store.update_record(chat.path, index, {'heart_followup': {**note, 'request_id': request_id}})
                    return True
    if target is not None and callable(cb := getattr(chat, 'interaction_updated', None)):
        cb({'kind': 'heart', 'message_id': target.get('message_id'),
            'has_heart': bool(note['heart_note'] or target.get('heart_note') or target.get('heart_idea'))})
    return target is not None


def chat_rows(chat):
    return [{**row, 'message_id': message_id_for(row)} for row in chat.store.read(chat.path)]


def message_record(chat, message_id):
    if message_id not in {row.get('message_id') for row in chat.history_events}:
        raise MessageNotFound('这条消息不在当前对话中，请重新打开菜单后再试。')
    for index, row in enumerate(chat_rows(chat)):
        if row['message_id'] == message_id:
            return index, row
    raise MessageNotFound('找不到这条消息，请重新打开菜单后再试。')


def delete_messages(chat, message_ids):
    if (not isinstance(message_ids, list) or not message_ids
            or any(not isinstance(m, str) for m in message_ids) or len(set(message_ids)) != len(message_ids)):
        raise UserError('请选择有效的消息。')
    rows, visible, requested = chat_rows(chat), {r.get('message_id') for r in chat.history_events}, set(message_ids)
    selected = [(i, r) for i, r in enumerate(rows) if r['message_id'] in requested]
    if len(selected) != len(message_ids) or not (requested <= visible):
        raise UserError('所选消息不在当前对话中，请刷新后重试。')
    if any(r.get('role') not in ('user', 'assistant') for _, r in selected):
        raise UserError('这类消息不能删除。')
    removed = chat.store.remove_records(chat.path, [i for i, _ in selected])
    chat.history, chat.rounds = chat.recent()
    if any(r.get('role') == 'user' for r in removed) and callable(fn := getattr(getattr(chat, 'profile', None), 'reverify_relationship_evidence', None)):
        fn()
    return [{**r, 'message_id': message_id_for(r)} for r in removed]


def edit_message(chat, message_id, content):
    index, row = message_record(chat, message_id)
    if row.get('role') not in ('user', 'assistant') or row.get('recalled'):
        raise UserError('这条消息不能编辑。')
    if row.get('virtual_card') or row.get('virtual_card_event'):
        raise UserError('虚拟卡片不能编辑。')
    if not isinstance(content, str) or not content.strip() or len(content) > 12000:
        raise UserError('消息内容不能为空或超过 12,000 个字符。')
    if row.get('media'):
        raise UserError('图片和语音消息不能编辑。')
    chat.store.update_record(chat.path, index, {'content': content.strip()})
    chat.history, chat.rounds = chat.recent()
    return {**row, 'content': content.strip()}


def favorite_message(chat, message_id, favorite):
    index, row = message_record(chat, message_id)
    if row.get('role') not in ('user', 'assistant') or row.get('recalled'):
        raise UserError('这条消息不能收藏。')
    if type(favorite) is not bool:
        raise UserError('收藏状态无效。')
    chat.store.update_record(chat.path, index, {'favorite': favorite})
    return {**row, 'favorite': favorite}


def check_recallable(chat, message_id, role='user'):
    try:
        index, row = message_record(chat, message_id)
    except MessageNotFound as exc:
        request_id = chat.turn.recall_request_id
        current = next(((i, r) for i, r in enumerate(chat_rows(chat))
                        if r.get('message_id') == message_id and r.get('request_id') == request_id),
                       None) if role == 'assistant' and request_id else None
        if current is None:
            raise RecallRejected(str(exc)) from exc
        index, row = current
    if row.get('role') != role or role not in ('user', 'assistant') or row.get('recalled'):
        raise RecallRejected('这条消息不能撤回。')
    dt = _parse_iso(row.get('time'))
    if dt is None:
        raise RecallRejected('这条消息的发送时间无法确认，不能撤回。')
    if not (0 <= datetime.now(timezone.utc).timestamp() - dt.timestamp() <= 120):
        raise RecallRejected('消息只能在发送后两分钟内撤回。')
    if role == 'user' and any(e.get('role') == 'assistant' and e.get('request_id') == row.get('request_id') for e in chat_rows(chat)):
        raise RecallRejected(identity_text('{character_name} 已经处理了这条消息，不能再撤回。', chat.cfg))
    return index, row


def recall_message(chat, message_id, role='user'):
    _, row = check_recallable(chat, message_id, role)
    if role == 'assistant' and is_replaced_reply(chat, row):
        raise RecallRejected('This reply is being replaced, not withdrawn.')
    if row.get('source') == 'qq':
        if role != 'assistant':
            raise RecallRejected('请在原 QQ 会话撤回自己发到 QQ 的消息。')
        bridge = chat.mcp_services.channel('qq')
        if bridge is None:
            raise RecallRejected('原 QQ 账号未连接。')
        try:
            bridge.withdraw_main(message_id, row.get('qq_message_id'))
        except (OSError, ValueError, UserError) as exc:
            raise RecallRejected(f'QQ 撤回未确认：{exc}') from exc
    return finish_message_recall(chat, message_id, role, qq_message_id=row.get('qq_message_id')) or row


def finish_message_recall(chat, message_id, role, *, qq_message_id=None):
    with chat.store.mutex:
        match = next(((i, r) for i, r in enumerate(chat_rows(chat))
                      if r.get('message_id') == message_id and r.get('role') == role and not r.get('recalled')
                      and (qq_message_id is None or r.get('source') == 'qq' and r.get('qq_message_id') == qq_message_id)), None)
        if match is None:
            return None
        index, row = match
        chat.store.update_record(chat.path, index, {
            'message_id': message_id, 'content': '[Message recalled]', 'recalled': True,
            'media': None, 'attachments': [], 'capture_source': None,
            'virtual_card': None, 'virtual_card_event': None, 'reply_to': None,
        })
    chat.history, chat.rounds = chat.recent()
    return row


def recall_context(chat):
    now_ts = datetime.now(timezone.utc).timestamp()
    candidates = [r for r in reversed(chat.history_events)
                  if r.get('role') == 'assistant' and not r.get('recalled') and not is_replaced_reply(chat, r)
                  and (dt := _parse_iso(r.get('time'))) is not None and 0 <= now_ts - dt.timestamp() <= 120]
    if not candidates:
        return None
    lines = '\n'.join(f"- message_id={r['message_id']}: {r['content'][:300]}" for r in candidates)
    return ('Internal recall candidates for your recall_message tool only. Never show these IDs to the user. '
            'You may decide to retract your own eligible recent message without waiting for user approval. '
            'Use the tool only when you personally decide to withdraw that message.\n' + lines)


def memory_mode(memory):
    return 'native' if memory else False


def self_facts(cfg, budget, memory=False, capabilities=None, voice=False):
    """(stable, changing): stable prefix is cacheable; changing tail carries time and budget."""
    stamp = budget.clock()
    weekday = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')[datetime.fromisoformat(stamp).weekday()]
    tools_enabled = bool(cfg.tools and cfg.tools.get('enabled', True))
    stable = fill(identity_text(prompts.text('system.facts'), cfg), {
        'name': json.dumps(cfg.name, ensure_ascii=False),
        'provider': json.dumps(cfg.provider_name, ensure_ascii=False),
        'model': json.dumps(cfg.provider['model'], ensure_ascii=False),
        'rounds': str(cfg.history_rounds),
        'memory': (identity_text('Long-term memory: you decide what to save and call the hold tool yourself (the user need not say '
                                 '"remember"); relevant memories are also recalled automatically each turn; '
                                 '{user_name} can read, edit and delete them on the memory page. ', cfg)
                   if memory else 'You have no long-term memory; after restart you know only restored recent rounds. '),
        'tools': ('Current tool availability is described by the runtime capability block. ' if capabilities else
                  'Tools are enabled for this role, but the tool runtime is not available in this request; no tools can be called. '
                  if tools_enabled else 'You have no tools (cannot open files/folders or run scripts). '),
        'voice': 'You can speak in voice messages with send_message voice: true. ' if voice and capabilities else 'You have no voice. ',
        'capabilities': 'Your callable tools are the ones defined for this request; capability_history has the dated record of changes. ' if capabilities else '',
        'maintenance': '',
    })
    return stable, f'Local time: {stamp} ({weekday}).\n' + budget.context_line(stamp, cfg.id)


def build_self_description(cfg, budget, memory=False, capabilities=None, voice=False):
    stable, changing = self_facts(cfg, budget, memory, capabilities, voice)
    live = (getattr(capabilities, 'description', '') or '').strip() if capabilities else ''
    return stable + '\n' + ((live + '\n') if live else '') + changing


def read_receipts(chat):
    receipts = {}
    for row in chat.store.read_incremental(f'{chat.cfg.id}/{PROCESSING_LOG}'):
        for mid in row.get('viewed_message_ids', ()):
            receipts.setdefault(mid, row['time'])
    return receipts


def autonomy_message_note(message, facts):
    if message['role'] != 'assistant' or not message.get('autonomy_run_id') or message.get('recalled'):
        return ''
    if (fact := facts.get(message.get('message_id'))) is None:
        return ''
    last_user, wake_count = fact
    place = f", after: {message['autonomy_origin']}" if isinstance(message.get('autonomy_origin'), str) and message['autonomy_origin'] else ''
    channel = f" via {message['source'].upper()}" if external_chat_source(message.get('source')) else ''
    note = f'\n[p.s. you sent this on your own during an autonomous wake{channel}{place}'
    if last_user:
        note += (f'; she had not written since {local_time_label(last_user)}'
                 f'; you had woken and messaged her {wake_count} {"time" if wake_count == 1 else "times"} since')
    return note + ']'


def project_open_read_receipts(chat, history, events):
    receipts, reader = read_receipts(chat) if events else {}, user_name(chat.cfg)
    for event, message in reversed(list(zip(events, history))):
        if event.get('recalled'):
            continue
        if event.get('role') == 'user' or message.get('role') == 'user':
            break
        if event.get('role') == message.get('role') == 'assistant' and event.get('origin') == 'reply' and isinstance(message.get('content'), str):
            seen = receipts.get(event.get('message_id'))
            status = (f'Read by {reader} at {local_time_label(seen)}' if seen else
                      f"{event['source'].upper()} accepted; remote read status unknown" if external_chat_source(event.get('source')) else f'Unread by {reader}')
            message['content'] += f'\n[{status}]'


def record_read_receipts(chat, message_ids):
    if (not isinstance(message_ids, list) or not 1 <= len(message_ids) <= 100
            or any(not isinstance(mid, str) or not 1 <= len(mid) <= 100 for mid in message_ids)):
        raise UserError('无效的已读消息。')
    visible = {r.get('message_id') for r in chat.history_events
               if r.get('role') == 'assistant' and r.get('origin') == 'reply' and not r.get('recalled')}
    if new := (set(message_ids) & visible) - read_receipts(chat).keys():
        chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', {'viewed_message_ids': sorted(new)})
