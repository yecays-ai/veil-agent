"""Restore the bounded chat timeline and handle message actions."""
import re

from veil.chat import delivery as chat_delivery, interactions as chat_interactions
from veil.chat.delivery import (
    latest_read_message_id, latest_reply_message_id, reconcile_reply_later, unresolved_chat_notice,
)
from veil.core.agent_types import ChatOutput, UserError, identity_text, timeline_time

REACTION_REPLY_WINDOW_SECONDS = 300
MESSAGE_ID = re.compile(r'[A-Za-z0-9_-]{1,100}')
CARD_ACTIONS = {'create_transfer': 'transfer', 'create_gift': 'gift', 'card_receive': 'receive', 'card_accept': 'accept', 'card_decline': 'decline'}
MEMORY_KIND_LABELS = {
    'search': '搜索命中', 'feel': '情绪相关', 'context': '借上文命中', 'opening': '开场', 'rotation': '轮换选出',
    'random': '随机想起', 'association': '自然浮现', 'relevant': '相关记忆', 'followup': '追问延续',
}
OK_ACTION_RESULTS = frozenset({
    '已开始重新生成。', '消息已删除。', '已删除所选消息。', '消息已撤回。', '消息已更新。',
    '已收藏消息。', '已取消收藏。', '虚拟卡片已发送。', '虚拟卡片状态已更新。',
})


class ChatAction:
    def __init__(self, action, payload):
        self.action, self.payload = action, payload


def valid_message_action(body):
    if not isinstance(body, dict):
        return False
    action = body.get('action')
    if action in ('create_transfer', 'create_gift'):
        card = body.get('card')
        if set(body) != {'action', 'card'} or not isinstance(card, dict):
            return False
        fields = {'amount', 'note'} if action == 'create_transfer' else {'icon', 'content'}
        return (set(card) == fields | {'client_id'} and all(isinstance(card[f], str) for f in fields)
                and isinstance(card['client_id'], str) and bool(re.fullmatch(r'[A-Za-z0-9_-]{8,64}', card['client_id'])))
    if action == 'read' or (action == 'delete' and 'message_ids' in body):
        ids = body.get('message_ids')
        return (set(body) == {'action', 'message_ids'} and isinstance(ids, list) and 1 <= len(ids) <= 100
                and all(isinstance(i, str) and MESSAGE_ID.fullmatch(i) for i in ids))
    if action not in ('memory', 'heart', 'react', 'voice_state', 'delete', 'edit', 'favorite', 'recall', 'regenerate',
                      'card_receive', 'card_accept', 'card_decline'):
        return False
    mid = body.get('message_id')
    if not isinstance(mid, str) or not MESSAGE_ID.fullmatch(mid):
        return False
    base = {'action', 'message_id'}
    if action == 'react':
        return set(body) == base | {'emoji'} and isinstance(body.get('emoji'), str) and len(body['emoji'].strip()) <= 16
    if action == 'voice_state':
        return set(body) == base | {'state'} and body.get('state') in ('transcript_viewed', 'played_partial', 'played_complete')
    if action == 'edit':
        v = body.get('content')
        return set(body) == base | {'content'} and isinstance(v, str) and 0 < len(v) <= 12000 and bool(v.strip())
    if action == 'favorite':
        return set(body) == base | {'favorite'} and type(body.get('favorite')) is bool
    return set(body) == base


def post_message_action(hub, body):
    if not valid_message_action(body):
        return 400, {'ok': False, 'message': '无效的消息操作。'}
    action, mid = body.get('action'), body.get('message_id')
    if action in ('read', 'react', 'voice_state'):
        if hub.chat is None:
            return 409, {'ok': False}
        try:
            with hub.cond:
                if action == 'read':
                    chat_interactions.record_read_receipts(hub.chat, body.get('message_ids'))
                    return 200, {'ok': True}
                if action == 'react':
                    reactions = chat_interactions.record_user_reaction(hub.chat, mid, body.get('emoji', ''))
                    hub.push('message_updated', '', message_id=mid, reactions=reactions)
                    return 200, {'ok': True, 'reactions': reactions}
                return 200, {'ok': True, 'voice': chat_interactions.record_voice_state(hub.chat, mid, body.get('state'))}
        except UserError as exc:
            return 400, {'ok': False, 'error': str(exc)}
        except OSError:
            return 503, {'ok': False, 'error': '互动状态未能保存。'}
    if action == 'heart':
        try:
            if hub.chat is None or not isinstance(mid, str):
                raise UserError('当前消息不可用。')
            _, row = chat_interactions.message_record(hub.chat, mid)
            if row.get('role') != 'assistant' or row.get('recalled') or chat_interactions.is_replaced_reply(hub.chat, row):
                raise UserError('这条消息没有可查看的心情。')
        except UserError as exc:
            return 409, {'ok': False, 'message': str(exc)}
        res = {'ok': True, 'note': row.get('heart_note'), 'time': row.get('heart_note_time') or row.get('time'),
               **({'idea': row['heart_idea']} if row.get('heart_idea') else {})}
        if isinstance(fu := row.get('heart_followup'), dict):
            later = {k: fu[s] for k, s in (('note', 'heart_note'), ('idea', 'heart_idea')) if isinstance(fu.get(s), str)}
            if later:
                res['followup'] = {**later, 'time': fu.get('time')}
        return 200, res
    if action == 'memory':
        try:
            items, kinds = message_memory(hub, mid)
            return 200, {'ok': True, 'items': items, 'kinds': kinds}
        except UserError as exc:
            return 409, {'ok': False, 'message': str(exc)}
    result = message_action(hub, action, mid, message_ids=body.get('message_ids'),
                            content=body.get('content'), favorite=body.get('favorite'), card=body.get('card'))
    accepted = result in OK_ACTION_RESULTS
    if accepted and action == 'favorite' and hub.chat is not None:
        try:
            with hub.cond:
                chat_interactions.record_user_favorite_event(hub.chat, mid, body.get('favorite'))
        except OSError:
            pass
    return (200 if accepted else 409), {'ok': accepted, 'message': result, 'action': action if accepted else None}


def queue_request_reply(hub):
    with hub.cond:
        if hub.stopping or hub.stopped:
            return False
        with hub.inbox.mutex:
            if any(isinstance(i, ChatAction) and i.action == 'request_reply' for i in hub.inbox.queue):
                return True
        queued = {'last_reply': latest_reply_message_id(hub.chat)} if hub.busy and not hub.autonomy_busy and hub.chat else {}
        hub.inbox.put(ChatAction('request_reply', queued))
        if hub.autonomy_busy:
            hub.autonomy_interrupted.set()
        hub.busy = True
        return True


def timeline_attachments(hub, attachments):
    return [info for item in attachments or [] if isinstance(item, dict) if (info := hub.media.attachment_info(item.get('id')))]


def bubble_fields(hub, row):
    fields = {k: row[k] for k in ('message_id', 'request_id') if isinstance(row.get(k), str)}
    for k in ('virtual_card', 'virtual_card_event'):
        if isinstance(row.get(k), dict):
            fields[k] = row[k]
    if row.get('reply_to') and not row.get('recalled'):
        fields['reply_to'] = row['reply_to']
    if isinstance(row.get('memory_refs'), list) and row['memory_refs']:
        fields['memory_refs'] = row['memory_refs']
    if attachments := timeline_attachments(hub, row.get('attachments')):
        fields['attachments'] = attachments
    media = row.get('media')
    media = (media or hub.media.media_for_request(row.get('request_id'))) if row.get('role') == 'user' else (
        hub.media.register_voice_media(media) if isinstance(media, dict) else media)
    if media:
        fields['media'] = media
    return fields


def project_timeline_quotes(chat, events):
    refs = {r['reply_to'] for r in events if r.get('reply_to')}
    if not refs:
        return events
    sources = {r['message_id']: r.get('content', '')[:200] for r in chat_interactions.chat_rows(chat)
               if r['message_id'] in refs and r.get('role') == 'user' and not r.get('recalled')}
    return [{**r, 'quote_text': sources.get(r['reply_to'])} if r.get('reply_to') else r for r in events]


def _offer_reaction_reply(hub, payload):
    with hub.cond:
        if not hub.ready or hub.busy or hub.stopping or hub.stopped or hub.is_user_composing():
            return
        last = next((r for r in reversed(hub.events) if r['kind'] in ('user', 'assistant') and r.get('message_id')), None)
        if (last and last['kind'] == 'assistant' and last['message_id'] == payload['message_id']
                and 0 <= timeline_time(payload['time']) - timeline_time(last['time']) <= REACTION_REPLY_WINDOW_SECONDS):
            from veil.core.facts import wrap_untrusted_tool_data
            notice = wrap_untrusted_tool_data('chat_reaction', 'Chat reaction:', f"{payload['text']} [chat:{last['message_id']}]")
            hub.inbox.put(ChatAction('system_notice', (notice, (), (last['message_id'], payload['time'], payload['emoji']))))
            hub.busy = True


def publish_interaction_update(hub, chat, payload):
    kind, mid = payload.get('kind'), payload.get('message_id')
    if kind == 'user_activity':
        hub.push('interaction_activity', payload['text'], time=payload['time'])
        if payload.get('offer_reply'):
            _offer_reaction_reply(hub, payload)
        return
    if mid:
        if kind == 'heart':
            hub.push('message_updated', '', message_id=mid, has_heart=payload['has_heart'])
        elif kind in ('react', 'unreact'):
            hub.push('message_updated', '', message_id=mid, reactions=payload.get('reactions') or {})
        elif kind in ('favorite', 'unfavorite'):
            hub.push('message_updated', '', message_id=mid, character_favorite=bool(payload.get('character_favorite')))
    if activity := payload.get('activity'):
        event_id = hub.push('interaction_activity', **activity)
        if kind in ('favorite', 'react') and payload.get('soft_notice'):
            from veil.autonomy import phone_push
            phone_push.notify(chat.cfg, 'interaction', store=chat.store, body=activity['text'], view=(hub, event_id))


def restore_chat_timeline(hub, chat):
    chat.interaction_updated = lambda payload: publish_interaction_update(hub, chat, payload)
    states = chat_interactions.project_message_states(chat)
    cutoff = getattr(chat, 'history_window', {}).get('cutoff', '')
    activities = [{'role': 'interaction_activity', 'content': i['text'], 'time': i['time']}
                  for i in chat_interactions.recent_interaction_activity(chat, after=cutoff, include_character=True)]
    heart_bubbles, heart_ids = {}, set()
    for row in chat.history_events:
        fu = row.get('heart_followup') or {}
        direct, delayed = row.get('heart_note') or row.get('heart_idea'), fu.get('heart_note') or fu.get('heart_idea')
        if not (direct or delayed) or row.get('role') != 'assistant' or row.get('recalled') or chat_interactions.is_replaced_reply(chat, row):
            continue
        mid = row['message_id']
        if delayed:
            heart_ids.add(mid)
        if direct:
            heart_bubbles[(row['request_id'], row.get('heart_note_time') or row.get('heart_idea')) if row.get('request_id') else mid] = mid
    heart_ids.update(heart_bubbles.values())
    for msg in sorted([*chat.history_events, *activities], key=lambda r: timeline_time(r['time'])):
        if msg['role'] == 'interaction_activity':
            hub.push('interaction_activity', msg['content'], time=msg['time'], history=True)
            continue
        state = states.get(msg['message_id']) or {}
        hub.push(msg['role'], msg['content'], time=msg['time'], history=True,
                 source=msg.get('source'), favorite=msg.get('favorite') is True,
                 **({'has_heart': True} if msg['message_id'] in heart_ids else {}),
                 **({'reactions': state['reactions']} if state.get('reactions') else {}),
                 **({'character_favorite': True} if state.get('character_favorite') else {}),
                 **({'recalled': True} if msg.get('recalled') else {}),
                 **bubble_fields(hub, msg))
    if read_id := latest_read_message_id(chat):
        hub.push('message_read', '', message_id=read_id)
    if unresolved := unresolved_chat_notice(chat):
        hub.output(ChatOutput(unresolved[1], request_id=unresolved[0], is_error=True))
    reconcile_reply_later(chat)


def message_action(hub, action, message_id=None, *, message_ids=None, content=None, favorite=None, card=None):
    is_card = action in CARD_ACTIONS
    if hub.chat is None:
        return '当前聊天不可用。' if is_card else '无效的消息操作。'
    if not is_card:
        if action not in ('delete', 'recall', 'regenerate', 'edit', 'favorite'):
            return '无效的消息操作。'
        ids = message_ids if action == 'delete' and message_ids is not None else [message_id]
        if not isinstance(ids, list) or not ids or len(ids) > 100 or any(not isinstance(i, str) or not MESSAGE_ID.fullmatch(i) for i in ids):
            return '无效的消息操作。'
    with hub.cond:
        if hub.stopping or hub.stopped:
            return 'Agent 服务已退出。'
        if hub.busy or hub.submission_pending or hub.autonomy_busy:
            return identity_text('{character_name} 正在处理消息，请稍后再试。', getattr(hub.chat, 'cfg', None))
        hub.busy = True
    queued = False
    try:
        if is_card:
            from veil.life.virtual_cards import VirtualCardError, client_action_id
            try:
                if action in ('create_transfer', 'create_gift'):
                    if not isinstance(card, dict):
                        raise UserError('卡片内容无效。')
                    fields = {k: card[k] for k in ('amount', 'note', 'icon', 'content') if k in card}
                    row, created = chat_delivery.create_virtual_card(
                        hub.chat, 'user', CARD_ACTIONS[action], fields, client_action_id=client_action_id(card.get('client_id')))
                    if created:
                        hub.push('user', row['content'], message_id=row['message_id'], virtual_card=row['virtual_card'])
                    return '虚拟卡片已发送。'
                if not isinstance(message_id, str) or not MESSAGE_ID.fullmatch(message_id):
                    return '无效的消息操作。'
                updated, event, text = chat_delivery.act_on_virtual_card(hub.chat, 'user', message_id, CARD_ACTIONS[action])
                hub.push('message_updated', text, message_id=message_id, virtual_card=updated)
                hub.push(event['role'], event['content'], message_id=event['message_id'], virtual_card_event=event['virtual_card_event'])
                return '虚拟卡片状态已更新。'
            except VirtualCardError as exc:
                return exc.zh
        if action == 'regenerate':
            user, removed = chat_delivery.prepare_regeneration(hub.chat, message_id)
            with hub.cond:
                hub.inbox.put(ChatAction('regenerate', {'user': user, 'remove_ids': removed}))
                queued = True
            return '已开始重新生成。'
        if action == 'delete':
            rows = chat_interactions.delete_messages(hub.chat, ids)
            (getattr(hub.chat, 'message_removed', None) or hub.publish_removed)(rows)
            return '已删除所选消息。' if len(rows) > 1 else '消息已删除。'
        if action == 'edit':
            row = chat_interactions.edit_message(hub.chat, message_id, content)
            hub.push('message_updated', row['content'], message_id=message_id, edited=True, favorite=row.get('favorite', False))
            return '消息已更新。'
        if action == 'favorite':
            row = chat_interactions.favorite_message(hub.chat, message_id, favorite)
            hub.push('message_updated', '', message_id=message_id, favorite=row['favorite'])
            return '已收藏消息。' if favorite else '已取消收藏。'
        row = chat_interactions.recall_message(hub.chat, message_id)
        (getattr(hub.chat, 'message_recalled', None) or hub.publish_recalled)(row)
        return '消息已撤回。'
    except UserError as exc:
        return str(exc)
    except OSError:
        return '虚拟卡片未能安全保存，请保留数据后重试。' if is_card else '消息记录未能安全更新，请保留数据后重试。'
    finally:
        if not queued:
            with hub.cond:
                hub.busy = False
                hub.cond.notify_all()


def message_memory(hub, message_id):
    if hub.chat is None or not isinstance(message_id, str):
        raise UserError('无效的消息。')
    _, row = chat_interactions.message_record(hub.chat, message_id)
    if row.get('role') != 'assistant':
        raise UserError(identity_text('只有 {character_name} 的回复有记忆引用。', getattr(hub.chat, 'cfg', None)))
    refs = row.get('memory_refs') if isinstance(row.get('memory_refs'), list) else []
    items = list(dict.fromkeys(r for r in refs if isinstance(r, str) and MESSAGE_ID.fullmatch(r)))[:24]
    kinds = row.get('memory_ref_kinds') or {}
    return items, {k: MEMORY_KIND_LABELS[kinds[k]] for k in items
                   if isinstance(kinds, dict) and isinstance(kinds.get(k), str) and kinds[k] in MEMORY_KIND_LABELS}
