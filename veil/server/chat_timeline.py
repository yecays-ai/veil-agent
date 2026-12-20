"""Restore the bounded chat timeline and message receipts at startup."""
import re
from datetime import datetime

from veil.chat.delivery import read_reply_later, failed_chat_batch, latest_reply_message_id
from veil.core.agent_types import ChatOutput, UserError, identity_text, timeline_time



REACTION_REPLY_WINDOW_SECONDS = 300


class ChatAction:
    def __init__(self, action, payload):
        self.action = action
        self.payload = payload


MESSAGE_ID = re.compile(r'[A-Za-z0-9_-]{1,100}')


def valid_message_action(body):
    if not isinstance(body, dict):
        return False
    action = body.get('action')
    if action in ('memory', 'heart'):
        item = body.get('message_id')
        return (set(body) == {'action', 'message_id'} and isinstance(item, str)
                and MESSAGE_ID.fullmatch(item) is not None)
    if action in ('create_transfer', 'create_gift'):
        card = body.get('card')
        if set(body) != {'action', 'card'} or not isinstance(card, dict):
            return False
        fields = {'amount', 'note'} if action == 'create_transfer' else {'icon', 'content'}
        return (set(card) == fields | {'client_id'}
                and all(isinstance(card[field], str) for field in fields)
                and isinstance(card['client_id'], str)
                and re.fullmatch(r'[A-Za-z0-9_-]{8,64}', card['client_id']) is not None)
    if action not in ('read', 'react', 'voice_state', 'delete', 'edit', 'favorite', 'recall', 'regenerate',
                       'card_receive', 'card_accept', 'card_decline'):
        return False
    if action == 'read' or (action == 'delete' and 'message_ids' in body):
        ids = body.get('message_ids')
        return (set(body) == {'action', 'message_ids'} and isinstance(ids, list)
                and 1 <= len(ids) <= 100
                and all(isinstance(item, str) and MESSAGE_ID.fullmatch(item) for item in ids))
    item = body.get('message_id')
    if not isinstance(item, str) or not MESSAGE_ID.fullmatch(item):
        return False
    fields = {'action', 'message_id'}
    if action == 'react':
        emoji = body.get('emoji')
        return (set(body) == fields | {'emoji'} and isinstance(emoji, str) and len(emoji.strip()) <= 16)
    if action == 'voice_state':
        return (set(body) == fields | {'state'}
                and body.get('state') in ('transcript_viewed', 'played_partial', 'played_complete'))
    if action == 'edit':
        value = body.get('content')
        return (set(body) == fields | {'content'} and isinstance(value, str)
                and 0 < len(value) <= 12000 and bool(value.strip()))
    if action == 'favorite':
        return set(body) == fields | {'favorite'} and type(body.get('favorite')) is bool
    return set(body) == fields


def post_message_action(handler, body):
    if not valid_message_action(body):
        handler._send(400, {'ok': False, 'message': '无效的消息操作。'})
        return
    action, message_id = body.get('action'), body.get('message_id')
    if action in ('read', 'react', 'voice_state'):
        if handler.hub.chat is None:
            handler._send(409, {'ok': False})
            return
        try:
            with handler.hub.cond:
                if action == 'read':
                    from veil.chat.interactions import record_read_receipts
                    record_read_receipts(handler.hub.chat, body.get('message_ids'))
                    extra = {}
                elif action == 'react':
                    from veil.chat.interactions import record_user_reaction
                    reactions = record_user_reaction(handler.hub.chat, message_id, body.get('emoji', ''))
                    handler.hub.push('message_updated', '', message_id=message_id, reactions=reactions)
                    extra = {'reactions': reactions}
                else:
                    from veil.chat.interactions import record_voice_state
                    voice = record_voice_state(handler.hub.chat, message_id, body.get('state'))
                    extra = {'voice': voice}
        except UserError as exc:
            handler._send(400, {'ok': False, 'error': str(exc)})
        except OSError:
            handler._send(503, {'ok': False, 'error': '互动状态未能保存。'})
        else:
            handler._send(200, {'ok': True, **extra})
        return
    if action == 'heart':
        try:
            chat = handler.hub.chat
            if chat is None or not isinstance(message_id, str):
                raise UserError('当前消息不可用。')
            _, row = chat.message_record(message_id)
            if row.get('role') != 'assistant' or row.get('recalled') or chat.is_replaced_reply(row):
                raise UserError('这条消息没有可查看的心情。')
        except UserError as exc:
            handler._send(409, {'ok': False, 'message': str(exc)})
        else:
            result = {'ok': True, 'note': row.get('heart_note'),
                      'time': row.get('heart_note_time') or row.get('time')}
            followup = row.get('heart_followup')
            if row.get('heart_idea'):
                result['idea'] = row['heart_idea']
            if isinstance(followup, dict):
                later = {key: followup[source] for key, source in (
                    ('note', 'heart_note'), ('idea', 'heart_idea')) if isinstance(followup.get(source), str)}
                if later:
                    result['followup'] = {**later, 'time': followup.get('time')}
            handler._send(200, result)
        return
    if action == 'memory':
        try:
            items, kinds = message_memory(handler.hub, message_id)
        except UserError as exc:
            handler._send(409, {'ok': False, 'message': str(exc)})
        else:
            handler._send(200, {'ok': True, 'items': items,
                             'kinds': kinds})
        return
    result = message_action(handler.hub, action, message_id, message_ids=body.get('message_ids'),
                                content=body.get('content'), favorite=body.get('favorite'),
                                card=body.get('card'))
    accepted = result in ('已开始重新生成。', '消息已删除。', '已删除所选消息。', '消息已撤回。',
                          '消息已更新。', '已收藏消息。', '已取消收藏。', '虚拟卡片已发送。',
                          '虚拟卡片状态已更新。')
    if accepted and action == 'favorite' and handler.hub.chat is not None:
        from veil.chat.interactions import record_user_favorite_event
        try:
            with handler.hub.cond:
                record_user_favorite_event(handler.hub.chat, message_id, body.get('favorite'))
        except OSError:
            pass
    handler._send(200 if accepted else 409,
               {'ok': accepted, 'message': result, 'action': action if accepted else None})
    return


def queue_request_reply(hub):
    with hub.cond:
        if hub.stopping or hub.stopped:
            return False
        with hub.inbox.mutex:
            if any(isinstance(item, ChatAction) and item.action == 'request_reply'
                   for item in hub.inbox.queue):
                return True
        queued = {}
        if hub.busy and not hub.autonomy_busy and hub.chat is not None:
            queued['last_reply'] = latest_reply_message_id(hub.chat)
        hub.inbox.put(ChatAction('request_reply', queued))
        if hub.autonomy_busy:
            hub.autonomy_interrupted.set()
        hub.busy = True
        return True


def _restore_unresolved(hub, chat):
    latest = next((row for row in reversed(chat.history_events) if row.get('role') == 'user'), None)
    if not latest or latest.get('recalled'):
        return
    request_id = latest.get('request_id') or latest['message_id']
    row = failed_chat_batch(chat, request_id)
    if not row:
        return
    if row['state'] == 'failed':
        reason = row.get('reason') or '上一轮未完成回复。'
    elif any(msg.get('role') == 'assistant' and msg.get('request_id') == request_id
             for msg in chat.history_events):
        reason = '上一轮生成时服务中断，已发出的消息保留。'
    else:
        reason = '上一轮回复在生成中被中断，没有完成。'
    hub.output(ChatOutput(reason, request_id=request_id, is_error=True))


def reconcile_reply_later(chat):
    """Settle reply-later rows left 'claimed' by a crash; silent, never replays a bubble."""
    path = f'{chat.cfg.id}/reply-later.json'
    try:
        saved = read_reply_later(chat)
    except UserError:
        return
    pending = saved.get('pending', [])
    rows = [row for row in pending if isinstance(row, dict) and row.get('state') == 'claimed']
    if not rows:
        return
    last = {}
    for record in chat.store.read(f'{chat.cfg.id}/message-processing.jsonl'):
        if isinstance(record, dict) and record.get('batch_id'):
            last[record['batch_id']] = record.get('state')
    stamp = datetime.now().astimezone().isoformat()
    for row in rows:
        batch = f'reply_later:{row.get("id")}'
        state = last.get(batch)
        if state not in ('replied', 'failed', 'silent', 'reply_later'):
            state = 'failed'
            chat.store.append(f'{chat.cfg.id}/message-processing.jsonl',
                              {'batch_id': batch, 'request_id': batch, 'state': state,
                               'at': stamp, 'reason': '进程中断，未完成投递'})
        row['state'] = state
        row['finished_at'] = stamp
    chat.store.replace(path, saved)


def timeline_attachments(hub, attachments):
    return [info for item in attachments or [] if isinstance(item, dict)
            if (info := hub.media.attachment_info(item.get('id')))]


def project_timeline_quotes(chat, events):
    references = {row['reply_to'] for row in events if row.get('reply_to')}
    if not references:
        return events
    sources = {row['message_id']: row.get('content', '')[:200] for row in chat._chat_rows()
               if row['message_id'] in references and row.get('role') == 'user' and not row.get('recalled')}
    return [{**row, 'quote_text': sources.get(row['reply_to'])} if row.get('reply_to') else row
            for row in events]


def _offer_reaction_reply(hub, payload):
    # One ordinary chat opportunity; when Lan is already speaking, let her message carry the reaction.
    with hub.cond:
        if not hub.ready or hub.busy or hub.stopping or hub.stopped or hub.is_user_composing():
            return
        last = next((row for row in reversed(hub.events)
                     if row['kind'] in ('user', 'assistant') and row.get('message_id')), None)
        if (last and last['kind'] == 'assistant' and last['message_id'] == payload['message_id']
                and 0 <= timeline_time(payload['time']) - timeline_time(last['time']) <= REACTION_REPLY_WINDOW_SECONDS):
            from veil.core.facts import wrap_untrusted_tool_data
            notice = wrap_untrusted_tool_data(
                'chat_reaction', 'Chat reaction:', f"{payload['text']} [chat:{last['message_id']}]")
            reaction = (last['message_id'], payload['time'], payload['emoji'])
            hub.inbox.put(ChatAction('system_notice', (notice, (), reaction)))
            hub.busy = True


def publish_interaction_update(hub, chat, payload):
    """Project interaction updates into the chat UI and send phone push when warranted."""
    kind = payload.get('kind')
    mid = payload.get('message_id')
    if kind == 'user_activity':
        hub.push('interaction_activity', payload['text'], time=payload['time'])
        if payload.get('offer_reply'):
            _offer_reaction_reply(hub, payload)
        return
    if kind == 'heart' and mid:
        hub.push('message_updated', '', message_id=mid, has_heart=payload['has_heart'])
    elif kind in ('react', 'unreact') and mid:
        hub.push('message_updated', '', message_id=mid, reactions=payload.get('reactions') or {})
    elif kind in ('favorite', 'unfavorite') and mid:
        hub.push('message_updated', '', message_id=mid,
                 character_favorite=bool(payload.get('character_favorite')))
    if activity := payload.get('activity'):
        event_id = hub.push('interaction_activity', **activity)
        if kind in ('favorite', 'react') and payload.get('soft_notice'):
            from veil.autonomy import phone_push
            phone_push.notify(chat.cfg, 'interaction', store=chat.store, body=activity['text'], view=(hub, event_id))


def restore_chat_timeline(hub, chat):
    from veil.chat.interactions import project_message_states, recent_interaction_activity
    chat.interaction_updated = lambda payload: publish_interaction_update(hub, chat, payload)
    states = project_message_states(chat)
    cutoff = getattr(chat, 'history_window', {}).get('cutoff', '')
    activities = [{'role': 'interaction_activity', 'content': item['text'], 'time': item['time']}
                  for item in recent_interaction_activity(chat, after=cutoff, include_character=True)]
    # Older split replies copied the same note to every bubble; mark only its last copy.
    heart_bubbles = {}
    for row in chat.history_events:
        if row.get('role') == 'assistant' and not row.get('recalled') and not chat.is_replaced_reply(row):
            if any(row.get(key) for key in ('heart_idea', 'heart_note')):
                # Idea-only legacy rows carried no note time.
                identity = ((row['request_id'], row.get('heart_note_time') or row.get('heart_idea'))
                            if row.get('request_id') else row['message_id'])
                heart_bubbles[identity] = row['message_id']
    heart_ids = set(heart_bubbles.values())
    for message in sorted([*chat.history_events, *activities], key=lambda row: timeline_time(row['time'])):
        if message['role'] == 'interaction_activity':
            hub.push('interaction_activity', message['content'], time=message['time'], history=True)
            continue
        media = message.get('media') or (hub.media.media_for_request(message.get('request_id'))
                                         if message['role'] == 'user' else None)
        if message['role'] == 'assistant' and isinstance(media, dict):
            media = hub.media.register_voice_media(media)
        attachments = timeline_attachments(hub, message.get('attachments'))
        state = states.get(message['message_id']) or {}

        hub.push(message['role'], message['content'], time=message['time'], history=True,
                 message_id=message['message_id'], request_id=message.get('request_id'), source=message.get('source'),
                 favorite=message.get('favorite') is True,
                 memory_refs=message.get('memory_refs', []),
                 **({'has_heart': True} if not message.get('recalled') and message['role'] == 'assistant'
                    and not chat.is_replaced_reply(message) and (message['message_id'] in heart_ids
                    or any((message.get('heart_followup') or {}).get(key) for key in ('heart_note', 'heart_idea'))) else {}),
                 **({'reactions': state['reactions']} if state.get('reactions') else {}),
                 **({'character_favorite': True} if state.get('character_favorite') else {}),
                 **({'attachments': attachments} if attachments else {}),
                 **({'recalled': True} if message.get('recalled') else
                    {'reply_to': message['reply_to']} if message.get('reply_to') else {}),
                 **({'media': media} if media else {}),
                 **({'virtual_card': message['virtual_card']} if isinstance(message.get('virtual_card'), dict) else {}),
                 **({'virtual_card_event': message['virtual_card_event']} if isinstance(message.get('virtual_card_event'), dict) else {}))
    processing = chat.store.read(f'{chat.cfg.id}/message-processing.jsonl')
    # A pending record can be left by a stopped process. Only the live chat loop
    # may announce processing; replay only durable read receipts.
    read_message_id = next((row.get('read_message_id') for row in reversed(processing)
                            if row.get('read_message_id')), None)
    if read_message_id and any(row.get('message_id') == read_message_id for row in chat.history_events):
        hub.push('message_read', '', message_id=read_message_id)
    _restore_unresolved(hub, chat)
    reconcile_reply_later(chat)


def message_action(hub, action, message_id=None, *, message_ids=None, content=None, favorite=None, card=None):
    card_actions = {
        'create_transfer': 'transfer', 'create_gift': 'gift',
        'card_receive': 'receive', 'card_accept': 'accept',
        'card_decline': 'decline',
    }
    if action in card_actions:
        from veil.life.virtual_cards import VirtualCardError, client_action_id
        if hub.chat is None:
            return '当前聊天不可用。'
        with hub.cond:
            if hub.stopping or hub.stopped:
                return 'Agent 服务已退出。'
            if hub.busy or hub.submission_pending or hub.autonomy_busy:
                return identity_text('{character_name} 正在处理消息，请稍后再试。', getattr(getattr(hub, 'chat', None), 'cfg', None))
            hub.busy = True
        try:
            if action in ('create_transfer', 'create_gift'):
                if not isinstance(card, dict):
                    raise UserError('卡片内容无效。')
                client_id = client_action_id(card.get('client_id'))
                fields = {key: card.get(key) for key in ('amount', 'note', 'icon', 'content') if key in card}
                row, created = hub.chat.create_virtual_card(
                    'user', card_actions[action], fields, client_action_id=client_id)
                if created:
                    hub.push('user', row['content'], message_id=row['message_id'],
                              virtual_card=row['virtual_card'])
                return '虚拟卡片已发送。'
            if not isinstance(message_id, str) or not MESSAGE_ID.fullmatch(message_id):
                return '无效的消息操作。'
            updated, event, content = hub.chat.act_on_virtual_card('user', message_id, card_actions[action])
            hub.push('message_updated', content, message_id=message_id, virtual_card=updated)
            hub.push(event['role'], event['content'], message_id=event['message_id'],
                      virtual_card_event=event['virtual_card_event'])
            return '虚拟卡片状态已更新。'
        except VirtualCardError as exc:
            return exc.zh
        except UserError as exc:
            return str(exc)
        except OSError:
            return '虚拟卡片未能安全保存，请保留数据后重试。'
        finally:
            with hub.cond:
                hub.busy = False
                hub.cond.notify_all()
    allowed = ('delete', 'recall', 'regenerate', 'edit', 'favorite')
    if action not in allowed or hub.chat is None:
        return '无效的消息操作。'
    ids = message_ids if action == 'delete' and message_ids is not None else [message_id]
    if (not isinstance(ids, list) or not ids or len(ids) > 100
            or any(not isinstance(item, str) or not MESSAGE_ID.fullmatch(item) for item in ids)):
        return '无效的消息操作。'
    with hub.cond:
        if hub.stopping or hub.stopped:
            return 'Agent 服务已退出。'
        if hub.busy or hub.submission_pending or hub.autonomy_busy:
            return identity_text('{character_name} 正在处理消息，请稍后再试。', getattr(getattr(hub, 'chat', None), 'cfg', None))
        hub.busy = True
    queued = False
    try:
        if action == 'regenerate':
            user, removed = hub.chat.prepare_regeneration(message_id)
            with hub.cond:
                hub.inbox.put(ChatAction('regenerate', {'user': user, 'remove_ids': removed}))
                queued = True
            return '已开始重新生成。'
        if action == 'delete':
            rows = hub.chat.delete_messages(ids)
            publish_removed = getattr(hub.chat, 'message_removed', None)
            if callable(publish_removed):
                publish_removed(rows)
            else:
                for row in rows:
                    hub.push('message_removed', '', message_id=row['message_id'])
                    try:
                        hub._remove_unreferenced_media([row.get('media'), *(row.get('attachments') or [])])
                    except (OSError, UserError):
                        pass
            return '已删除所选消息。' if len(rows) > 1 else '消息已删除。'
        if action == 'edit':
            row = hub.chat.edit_message(message_id, content)
            hub.push('message_updated', row['content'], message_id=message_id, edited=True, favorite=row.get('favorite', False))
            return '消息已更新。'
        if action == 'favorite':
            row = hub.chat.favorite_message(message_id, favorite)
            hub.push('message_updated', '', message_id=message_id, favorite=row['favorite'])
            return '已收藏消息。' if favorite else '已取消收藏。'
        row = hub.chat.recall_message(message_id)
        publish_recalled = getattr(hub.chat, 'message_recalled', None)
        if callable(publish_recalled):
            publish_recalled(row)
        else:
            hub.push('message_recalled', '[Message recalled]', message_id=message_id)
            try:
                hub._remove_unreferenced_media([row.get('media'), *(row.get('attachments') or [])])
            except (OSError, UserError):
                pass
        return '消息已撤回。'
    except UserError as exc:
        return str(exc)
    except OSError:
        return '消息记录未能安全更新，请保留数据后重试。'
    finally:
        if not queued:
            with hub.cond:
                hub.busy = False
                hub.cond.notify_all()

def message_memory(hub, message_id):
    if hub.chat is None or not isinstance(message_id, str):
        raise UserError('无效的消息。')
    _, row = hub.chat.message_record(message_id)
    if row.get('role') != 'assistant':
        raise UserError(identity_text('只有 {character_name} 的回复有记忆引用。', getattr(getattr(hub, 'chat', None), 'cfg', None)))
    refs = row.get('memory_refs', [])
    if not isinstance(refs, list):
        refs = []
    items = list(dict.fromkeys(ref for ref in refs
                              if isinstance(ref, str) and MESSAGE_ID.fullmatch(ref)))[:24]

    kinds = row.get('memory_ref_kinds') or {}
    return items, {key: MEMORY_KIND_LABELS[kinds[key]] for key in items
                   if isinstance(kinds, dict) and isinstance(kinds.get(key), str) and kinds[key] in MEMORY_KIND_LABELS}


MEMORY_KIND_LABELS = {'search': '搜索命中', 'feel': '情绪相关', 'context': '借上文命中',
                      'opening': '开场', 'rotation': '轮换选出', 'random': '随机想起',
                      'association': '自然浮现', 'relevant': '相关记忆', 'followup': '追问延续'}
