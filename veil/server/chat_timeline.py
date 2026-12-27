"""Chat timeline restoration, message actions, archive search, and together summary."""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
import json
import re

from veil.brain.content_safety import safe_tool_activity_detail
from veil.chat import delivery as chat_delivery, interactions as chat_interactions
from veil.chat.attachment_utils import MEDIA_ID_PATTERN
from veil.chat.delivery import latest_read_message_id, latest_reply_message_id, unresolved_chat_notice
from veil.chat.reply_cadence import reconcile_reply_later
from veil.core.agent_types import ChatOutput, MESSAGE_ID_RE, UserError, identity_text, timeline_time
from veil.life.wallet import transfer_message_id
from veil.tools.recorded_tools import recorded_tool_name, recorded_target

REACTION_REPLY_WINDOW_SECONDS = 300
CARD_ACTIONS = {'create_transfer': 'transfer', 'create_gift': 'gift', 'card_receive': 'receive', 'card_accept': 'accept', 'card_decline': 'decline'}
MEMORY_KIND_LABELS = {
    'search': '搜索命中', 'feel': '情绪相关', 'context': '借上文命中', 'opening': '开场', 'rotation': '轮换选出',
    'random': '随机想起', 'association': '自然浮现', 'relevant': '相关记忆', 'followup': '追问延续',
}
MEDIA_WARNING = '消息已移除，但部分媒体文件或索引未能清理，请检查本机存储。'
OK_ACTION_RESULTS = frozenset({
    MEDIA_WARNING,
    '已开始重新生成。', '消息已删除。', '已删除所选消息。', '消息已撤回。', '消息已更新。',
    '已收藏消息。', '已取消收藏。', '虚拟卡片已发送。', '虚拟卡片状态已更新。',
})


class ChatAction:
    def __init__(self, action, payload):
        self.action, self.payload = action, payload


def _valid_id(value):
    return isinstance(value, str) and bool(MESSAGE_ID_RE.fullmatch(value))


def valid_message_action(body):
    if not isinstance(body, dict):
        return False
    action = body.get('action')
    if isinstance(action, str) and action in chat_interactions.RELATIONSHIP_ACTIONS:
        return chat_interactions.valid_relationship_action(body)
    if action in ('create_transfer', 'create_gift'):
        card, fields = body.get('card'), ({'amount', 'note'} if action == 'create_transfer' else {'icon', 'content'})
        return (set(body) == {'action', 'card'} and isinstance(card, dict) and set(card) == fields | {'client_id'}
                and all(isinstance(card[f], str) for f in fields) and isinstance(card['client_id'], str)
                and bool(re.fullmatch(r'[A-Za-z0-9_-]{8,64}', card['client_id'])))
    if action == 'delete' and 'media_id' in body:
        return set(body) == {'action', 'media_id'} and isinstance(mid := body['media_id'], str) and bool(MEDIA_ID_PATTERN.fullmatch(mid))
    if action == 'read' or (action == 'delete' and 'message_ids' in body):
        ids = body.get('message_ids')
        return set(body) == {'action', 'message_ids'} and isinstance(ids, list) and 1 <= len(ids) <= 100 and all(_valid_id(i) for i in ids)
    if action not in ('memory', 'heart', 'react', 'voice_state', 'delete', 'edit', 'favorite', 'recall', 'regenerate',
                      'card_receive', 'card_accept', 'card_decline') or not _valid_id(body.get('message_id')):
        return False
    base = {'action', 'message_id'}
    checks = {
        'react': lambda: set(body) == base | {'emoji'} and isinstance(body.get('emoji'), str) and len(body['emoji'].strip()) <= 16,
        'voice_state': lambda: set(body) == base | {'state'} and body.get('state') in ('transcript_viewed', 'played_partial', 'played_complete'),
        'edit': lambda: set(body) == base | {'content'} and isinstance(v := body.get('content'), str) and 0 < len(v) <= 12000 and bool(v.strip()),
        'favorite': lambda: set(body) == base | {'favorite'} and type(body.get('favorite')) is bool,
    }
    return checks[action]() if action in checks else set(body) == base


def post_message_action(hub, body):
    if not valid_message_action(body):
        return 400, {'ok': False, 'message': '无效的消息操作。'}
    action, mid = body.get('action'), body.get('message_id')
    if action in chat_interactions.RELATIONSHIP_ACTIONS:
        if hub.chat is None:
            return 409, {'ok': False}
        try:
            return 200, {'ok': True, 'relationship': chat_interactions.relationship_action(hub.chat, 'user', body)}
        except UserError as exc:
            return 400, {'ok': False, 'error': str(exc)}
    if action == 'delete' and (media_id := body.get('media_id')):
        try:
            with hub.media.lock:
                row = hub.media.info(media_id)
                if not row or row.get('kind') != 'voice' or row.get('request_id') != 'voice-' + media_id or row.get('delivery_pending'):
                    return 409, {'ok': False, 'message': '录音不是可删除的未发送草稿。'}
                if hub.chat:
                    with hub.chat.store.mutex:
                        chat_interactions.retire_submissions(hub.chat, voice_draft=media_id)
                hub.media.discard(media_id)
        except (OSError, UserError):
            if hub.media.info(media_id):
                return 503, {'ok': False, 'message': '录音没有删除，请稍后重试。'}
            hub.push('error', MEDIA_WARNING)
            result = MEDIA_WARNING
        else:
            result = '录音已删除。'
        hub.publish_removed([], draft_id=media_id)
        return 200, {'ok': True, 'message': result, 'action': action}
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
    if action in ('heart', 'memory'):
        try:
            if action == 'memory':
                items, kinds = message_memory(hub, mid)
                return 200, {'ok': True, 'items': items, 'kinds': kinds}
            if hub.chat is None or not isinstance(mid, str):
                raise UserError('当前消息不可用。')
            _, row = chat_interactions.message_record(hub.chat, mid, archive=True)
            if row.get('role') != 'assistant' or row.get('recalled') or chat_interactions.is_replaced_reply(hub.chat, row):
                raise UserError('这条消息没有可查看的心情。')
            res = {'ok': True, 'note': row.get('heart_note'), 'time': row.get('heart_note_time') or row.get('time'),
                   **({'idea': row['heart_idea']} if row.get('heart_idea') else {})}
            fu = row.get('heart_followup')
            later = (
                {k: fu[s] for k, s in (('note', 'heart_note'), ('idea', 'heart_idea')) if isinstance(fu.get(s), str)}
                if isinstance(fu, dict) else {}
            )
            if later:
                res['followup'] = {**later, 'time': fu.get('time')}
            return 200, res
        except UserError as exc:
            return 409, {'ok': False, 'message': str(exc)}
    result = message_action(
        hub, action, mid, message_ids=body.get('message_ids'), content=body.get('content'),
        favorite=body.get('favorite'), card=body.get('card'),
    )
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
        if hub.input_coordinator.has_action('request_reply'):
            return True
        queued = {'last_reply': latest_reply_message_id(hub.chat)} if hub.busy and not hub.autonomy_busy and hub.chat else {}
        hub.input_coordinator.enqueue(ChatAction('request_reply', queued))
        if hub.autonomy_busy:
            hub.background_state.request_interrupt()
        hub.busy = True
        return True


def timeline_attachments(hub, attachments):
    return [info for item in attachments or [] if isinstance(item, dict) if (info := hub.media.attachment_info(item.get('id')))]


def bubble_fields(hub, row):
    fields = {k: row[k] for k in ('message_id', 'request_id') if isinstance(row.get(k), str)}
    fields.update({k: row[k] for k in ('virtual_card', 'virtual_card_event') if isinstance(row.get(k), dict)})
    if row.get('input_message_ids'):
        fields['input_message_ids'] = row['input_message_ids']
    elif parent := row.get('regeneration_parent_message_id'):
        fields['input_message_ids'] = [parent]
    if row.get('autonomy_run_id'):
        fields['autonomous'] = True
    if row.get('delivery_rejected'):
        fields['delivery_rejected'] = row['delivery_rejected']
    if row.get('reply_to') and not row.get('recalled'):
        fields['reply_to'] = row['reply_to']
    if isinstance(row.get('memory_refs'), list) and row['memory_refs']:
        fields['memory_refs'] = row['memory_refs']
    if attachments := timeline_attachments(hub, row.get('attachments')):
        fields['attachments'] = attachments
    media = row.get('media')
    if row.get('role') == 'user':
        # Only legacy rows lack a message ID. A request can span several bubbles.
        mid = fields.get('message_id')
        if not media and not row.get('recalled') and (not mid or mid.startswith('legacy-')) and row.get('request_id'):
            media = hub.media.media_for_request(row['request_id'])
        if media and media.get('kind') == 'voice' and (updated := hub.media.info(media.get('id'))):
            media = {**media, **{k: updated[k] for k in ('transcript', 'transcription_error') if k in updated}}
    elif isinstance(media, dict):
        media = hub.media.register_voice_media(media)
    return {**fields, 'media': media} if media else fields


def project_timeline_quotes(chat, events):
    sources = chat_interactions.quote_sources(chat, events)
    result = []
    for event in events:
        if mid := event.get('reply_to'):
            role, text = sources.get(mid, (None, None))
            event = {**event, 'quote_text': text, 'quote_role': role}
        result.append(event)
    return result


def _offer_reaction_reply(hub, payload):
    with hub.cond:
        if not hub.ready or hub.chat_occupied or hub.stopping or hub.stopped or hub.is_user_composing():
            return
        last = next((r for r in reversed(hub.events) if r['kind'] in ('user', 'assistant') and r.get('message_id')), None)
        if (
            last and last['kind'] == 'assistant' and last['message_id'] == payload['message_id']
            and 0 <= timeline_time(payload['time']) - timeline_time(last['time']) <= REACTION_REPLY_WINDOW_SECONDS
        ):
            from veil.core.facts import wrap_untrusted_tool_data
            notice = wrap_untrusted_tool_data('chat_reaction', 'Chat reaction:', f"{payload['text']} [chat:{last['message_id']}]")
            hub.input_coordinator.enqueue(ChatAction('system_notice', (notice, (), (last['message_id'], payload['time'], payload['emoji']))))
            hub.busy = True


def publish_interaction_update(hub, chat, payload):
    kind, mid = payload.get('kind'), payload.get('message_id')
    if kind == 'user_activity':
        hub.push('interaction_activity', payload['text'], time=payload['time'], message_id=mid, optional_interaction=payload.get('optional_interaction', False),
                 **({k: payload[k] for k in ('pat_actor', 'pat_body')} if payload.get('pat_actor') else {}))
        if 'relationship' in payload:
            hub.push('relationship_updated', '', relationship=payload['relationship'])
        if payload.get('offer_reply'):
            _offer_reaction_reply(hub, payload)
        return
    if mid:
        if kind == 'heart':
            hub.push('message_updated', '', message_id=mid, has_heart=payload['has_heart'])
        elif kind in ('react', 'unreact'):
            hub.push('message_updated', '', message_id=mid, reactions=payload.get('reactions') or {})
        elif kind in ('favorite', 'unfavorite'):
            hub.push('message_updated', '', message_id=mid, character_favorite=bool(payload.get('character_favorite')),
                     character_favorite_note=payload.get('character_favorite_note', ''))
    if activity := payload.get('activity'):
        eid = hub.push('interaction_activity', **activity)
        if kind in ('favorite', 'react') and payload.get('soft_notice'):
            from veil.autonomy import phone_push
            phone_push.notify(chat.cfg, 'interaction', store=chat.store, body=activity['text'], view=(hub, eid))


def _heart_ids(chat, rows):
    heart_bubbles, heart_ids = {}, set()
    for row in rows:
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
    return heart_ids


def sync_footprints(hub):
    # The phone gateway writes in another process. Reuse the shared chat event poll.
    from veil.phone_activity import ACTIVITY_FILE
    chat = hub.chat
    if not chat or not getattr(chat, 'store', None):
        return
    path = chat.store.root / chat.cfg.id / ACTIVITY_FILE
    previous = getattr(hub, 'footprint_version', None)
    try:
        revision = f'{path.stat().st_mtime_ns}-{date.today()}'
    except FileNotFoundError:
        revision = ''
    except OSError:
        return
    cutoff = (getattr(chat, 'history_window', None) or {}).get('cutoff')
    version = (path, revision, cutoff)
    if version == previous:
        return revision
    groups = {g['bucket']: g for g in chat_interactions.footprint_notices(chat)} if revision else {}
    with hub.cond:
        if chat is not hub.chat or previous != getattr(hub, 'footprint_version', None):
            return
        old = {e['footprint_group']: e for e in hub.events
               if e['kind'] == 'interaction_activity' and e.get('footprint_group')}
        changed = {k for k in old.keys() | groups.keys() if old.get(k, {}).get('text') != groups.get(k, {}).get('content')}
        hub.events[:] = [e for e in hub.events if e.get('footprint_group') not in changed]
        for key in changed - groups.keys():
            hub.push('footprint_removed', '', footprint_group=key)
        for key, group in groups.items():
            if key in changed:
                hub.push('interaction_activity', group['content'], time=group['time'],
                         footprint_group=key)
        hub.footprint_version = version
    return revision


def restore_chat_timeline(hub, chat):
    from veil.tools.tools_agent import display_call

    chat.interaction_updated = lambda payload: publish_interaction_update(hub, chat, payload)
    records = chat_interactions.processing_records(chat)
    interaction_events = chat_interactions.read_interactions(chat, records)
    # An interrupted receipt can outlive the recent chat window.
    settled = {mid for event in interaction_events if (mid := transfer_message_id(event))}
    rows = chat.store.read_incremental(chat.path) if settled else ()
    for row in rows:
        mid = row.get('message_id')
        if mid not in settled or row.get('deleted'):
            continue
        card = row.get('virtual_card') or {}
        if card.get('wallet_linked') and card.get('status') == 'pending':
            try:
                chat_delivery.act_on_virtual_card(chat, card['recipient'], mid, 'receive')
            except (UserError, ValueError, OSError):
                hub.push('notice', '转账已入账，卡片回执未能保存。请检查存储后重启重试。')
    states, cutoff = chat_interactions.project_message_states(chat, interaction_events), getattr(chat, 'history_window', {}).get('cutoff', '')
    activities = [{'role': 'interaction_activity', **i}
                  for i in chat_interactions.recent_interaction_activity(chat, after=cutoff, include_character=True,
                                                                        interaction_events=interaction_events)]
    heart_ids = _heart_ids(chat, chat.history_events)
    visible = [row for row in chat.history_events if not row.get('recalled') and not row.get('delivery_rejected')]
    user_ids = {row['message_id'] for row in visible if row['role'] == 'user'}
    request_ids = {row['request_id'] for row in visible if row['role'] in ('user', 'assistant') and row.get('request_id')}
    traces = {}
    for row in chat.store.read_incremental(f'{chat.cfg.id}/tools.jsonl'):
        linked = user_ids.intersection(row.get('chat_message_ids') or ()) or (
            not row.get('autonomy_run_id') and row.get('source') != '自主活动' and row.get('request_id') in request_ids)
        if not linked or not row.get('call_id') or row.get('state') == '进行中':
            continue
        state, name = row.get('result_state') or row['state'], recorded_tool_name(row)
        if state == '成功' and name in ('bubble_up', 'stay_silent', 'reply_later', 'nudge'):
            continue
        summary = recorded_target(row, row.get('path')) or name
        text = display_call(chat.cfg, name, safe_tool_activity_detail(summary), state)
        traces[row['call_id']] = {'role': 'trace', 'content': text, 'time': row['time'],
                                  'request_id': row['request_id'], 'elapsed': row.get('chat_elapsed')}
    timeline = [*chat.history_events, *activities]
    for trace in traces.values():
        # Preserve existing ordering even when a tool result and its reply share one timestamp.
        before = next((i for i, row in enumerate(timeline) if row['role'] == 'assistant'
                       and row.get('request_id') == trace['request_id'] and timeline_time(row['time']) >= timeline_time(trace['time'])), len(timeline))
        timeline.insert(before, trace)
    for msg in sorted(timeline, key=lambda r: timeline_time(r['time'])):
        if msg['role'] == 'trace':
            hub.push('trace', msg['content'], trace='tool', time=msg['time'], request_id=msg['request_id'],
                     elapsed=msg['elapsed'], history=True)
            continue
        if msg['role'] == 'interaction_activity':
            hub.push('interaction_activity', history=True, **{k: v for k, v in msg.items() if k != 'role'})
            continue
        state = states.get(msg['message_id']) or {}
        hub.push(msg['role'], msg['content'], time=msg['time'], history=True, source=msg.get('source'), favorite=msg.get('favorite') is True,
                 **({'has_heart': True} if msg['message_id'] in heart_ids else {}),
                 **({'reactions': state['reactions']} if state.get('reactions') else {}),
                 **({'character_favorite': True, 'character_favorite_note': state.get('character_favorite_note', '')} if state.get('character_favorite') else {}),
                 **({'recalled': True} if msg.get('recalled') else {}),
                 **bubble_fields(hub, msg))
    if read_id := latest_read_message_id(chat, records):
        hub.push('message_read', '', message_id=read_id)
    if unresolved := unresolved_chat_notice(chat, records):
        hub.output(ChatOutput(unresolved[1], request_id=unresolved[0], is_error=True))
    reconcile_reply_later(chat, records)


def message_action(hub, action, message_id=None, *, message_ids=None, content=None, favorite=None, card=None):
    is_card = action in CARD_ACTIONS
    if hub.chat is None:
        return '当前聊天不可用。' if is_card else '无效的消息操作。'
    if not is_card:
        ids = message_ids if action == 'delete' and message_ids is not None else [message_id]
        if (
            action not in ('delete', 'recall', 'regenerate', 'edit', 'favorite')
            or not isinstance(ids, list) or not 1 <= len(ids) <= 100 or not all(_valid_id(i) for i in ids)
        ):
            return '无效的消息操作。'
    with hub.cond:
        if hub.stopping or hub.stopped:
            return 'Agent 服务已退出。'
        if hub.chat_occupied or hub.input_coordinator.submission_pending or hub.autonomy_busy:
            return identity_text('{character_name} 正在处理消息，请稍后再试。', getattr(hub.chat, 'cfg', None))
        hub.message_action_busy = True
    try:
        if is_card:
            from veil.life.virtual_cards import VirtualCardError, client_action_id
            try:
                if action in ('create_transfer', 'create_gift'):
                    if not isinstance(card, dict):
                        raise UserError('卡片内容无效。')
                    fields = {k: card[k] for k in ('amount', 'note', 'icon', 'content') if k in card}
                    row, created = chat_delivery.create_virtual_card(
                        hub.chat, 'user', CARD_ACTIONS[action], fields,
                        client_action_id=client_action_id(card.get('client_id')),
                    )
                    if created:
                        hub.push('user', row['content'], **bubble_fields(hub, row))
                    return '虚拟卡片已发送。'
                if not _valid_id(message_id):
                    return '无效的消息操作。'
                updated, event, text = chat_delivery.act_on_virtual_card(hub.chat, 'user', message_id, CARD_ACTIONS[action])
                hub.publish_virtual_card(message_id, updated, text)
                hub.push(event['role'], event['content'], message_id=event['message_id'], virtual_card_event=event['virtual_card_event'])
                return '虚拟卡片状态已更新。'
            except VirtualCardError as exc:
                return exc.zh
        if action == 'regenerate':
            request = chat_delivery.prepare_regeneration(hub.chat, message_id)
            with hub.cond:
                hub.input_coordinator.enqueue(ChatAction('regenerate', request))
                hub.busy = True
            return '已开始重新生成。'
        if action == 'delete':
            rows = chat_interactions.delete_messages(hub.chat, ids)
            warning = (getattr(hub.chat, 'message_removed', None) or hub.publish_removed)(rows)
            return warning or ('已删除所选消息。' if len(rows) > 1 else '消息已删除。')
        if action == 'edit':
            row = chat_interactions.edit_message(hub.chat, message_id, content)
            hub.publish_edit(row)
            return '消息已更新。'
        if action == 'favorite':
            row = chat_interactions.favorite_message(hub.chat, message_id, favorite)
            hub.push('message_updated', '', message_id=message_id, favorite=row['favorite'])
            return '已收藏消息。' if favorite else '已取消收藏。'
        row = chat_interactions.recall_message(hub.chat, message_id)
        return (getattr(hub.chat, 'message_recalled', None) or hub.publish_recalled)(row) or '消息已撤回。'
    except UserError as exc:
        return str(exc)
    except OSError:
        return '虚拟卡片未能安全保存，请保留数据后重试。' if is_card else '消息记录未能安全更新，请保留数据后重试。'
    finally:
        # A reply can start during a save. Release only the lock owned by this action.
        with hub.cond:
            hub.message_action_busy = False
            hub.cond.notify_all()


def message_memory(hub, message_id):
    if hub.chat is None or not isinstance(message_id, str):
        raise UserError('无效的消息。')
    _, row = chat_interactions.message_record(hub.chat, message_id, archive=True)
    if row.get('role') != 'assistant':
        raise UserError(identity_text('只有 {character_name} 的回复有记忆引用。', getattr(hub.chat, 'cfg', None)))
    refs = row.get('memory_refs') if isinstance(row.get('memory_refs'), list) else []
    items = list(dict.fromkeys(r for r in refs if _valid_id(r)))[:24]
    kinds = row.get('memory_ref_kinds') or {}
    return items, {k: MEMORY_KIND_LABELS[kinds[k]] for k in items if isinstance(kinds, dict) and kinds.get(k) in MEMORY_KIND_LABELS}


# ── Archive search & together summary ──

def _archive_rows(chat):
    return [r for r in chat_interactions.chat_rows(chat) if r.get('role') in ('user', 'assistant') and not r.get('recalled')]


def _row_day(row):
    try:
        return datetime.fromisoformat(row.get('time') or '').astimezone().date()
    except ValueError:
        return None


def _row_view(row, stars=None, attachment_info=None, heart_ids=()):
    result = {'id': row['message_id'], 'sender': row['role'], 'time': row.get('time'),
              'text': row.get('content') or '', 'favorite': bool(row.get('favorite')),
              'character_favorite': bool((stars or {}).get(row['message_id'], {}).get('character_favorite'))}
    state = (stars or {}).get(row['message_id'], {})
    if row['message_id'] in heart_ids:
        result['has_heart'] = True
    if state.get('reactions'):
        result['reactions'] = state['reactions']
    if state.get('character_favorite'):
        result['character_favorite_note'] = state.get('character_favorite_note', '')
    if row.get('delivery_rejected'):
        result['delivery_rejected'] = row['delivery_rejected']
    if row.get('reply_to'):
        result['reply_to'] = row['reply_to']
    if isinstance(media := row.get('media'), dict):
        # Public chat attachment metadata, never the local filesystem path.
        result['media'] = {k: media[k] for k in ('id', 'filename', 'kind', 'mime', 'name', 'duration', 'transcript') if k in media}
        if isinstance(media.get('album'), list):
            result['media']['album'] = [{k: item[k] for k in ('id', 'filename', 'kind', 'mime', 'name', 'duration', 'transcript') if k in item} for item in media['album'] if isinstance(item, dict)]
    result.update({k: row[k] for k in ('virtual_card', 'virtual_card_event') if isinstance(row.get(k), dict)})
    if attachment_info and isinstance(row.get('attachments'), list):
        result['attachments'] = [{k: info[k] for k in ('id','filename','mime','view','name','size','kind') if k in info}
                                 for item in row['attachments'] if isinstance(item, dict) and (info := attachment_info(item.get('id')))]
    return result


def _archive_kind(row):
    text = row.get('content') or ''
    media = row.get('media') or {}
    mime = media.get('mime') or ''
    if row.get('virtual_card') or row.get('virtual_card_event') or text.startswith(('[小决定]','[悄悄话]')):
        return 'keepsakes'
    if text.startswith('[表情包：') or media.get('kind') in ('image', 'voice', 'video') or mime.startswith(('image/', 'audio/', 'video/')):
        return 'media'
    if media or row.get('attachments'):
        return 'files'
    if re.search(r'https?://[^\s<>]+', text):
        return 'links'
    return 'text'


def archive_search(chat, query, attachment_info=None):
    if target := query.get('id', [''])[0]:
        rows = _archive_rows(chat)
        hearts = _heart_ids(chat, rows)
        stars = chat_interactions.project_message_states(chat)
        idx = next((i for i, r in enumerate(rows) if r['message_id'] == target), None)
        if idx is None:
            return 404, {'error': '这条消息已经不在聊天记录里。'}
        items = [_row_view(r, stars, attachment_info, hearts) for r in rows[max(0, idx - 5):idx + 6]]
        return 200, {'items': project_timeline_quotes(chat, items)}
    term, fav = query.get('q', [''])[0].strip().casefold(), query.get('favorites') == ['1']
    kind, sender = query.get('kind', [''])[0], query.get('sender', [''])[0]
    try:
        offset, day = max(0, int(query.get('offset', ['0'])[0])), date.fromisoformat(query['day'][0]) if 'day' in query else None
    except ValueError:
        return 400, {'error': '搜索条件不正确。'}
    if kind not in ('', 'all', 'media', 'files', 'links', 'keepsakes') or sender not in ('', 'user', 'assistant'):
        return 400, {'error': '搜索条件不正确。'}
    if not term and day is None and not fav and not kind:
        return 200, {'items': [], 'more': False}
    stars = chat_interactions.project_message_states(chat)
    def match(r):
        if day is not None and _row_day(r) != day or sender and r['role'] != sender:
            return False
        if kind and kind != 'all' and _archive_kind(r) != kind:
            return False
        if fav and not (r.get('favorite') or stars.get(r['message_id'], {}).get('character_favorite')):
            return False
        media = r.get('media') or {}
        fields = (r.get('content'), media.get('name'), media.get('transcript'), media.get('filename'))
        if not term or any(term in str(value or '').casefold() for value in fields):
            return True
        return any(term in str(item.get(key) or '').casefold()
                   for item in r.get('attachments') or () if isinstance(item, dict)
                   for key in ('name', 'filename'))
    rows = _archive_rows(chat)
    hearts = _heart_ids(chat, rows)
    matches = [r for r in reversed(rows) if match(r)]
    items = [_row_view(r, stars, attachment_info, hearts) for r in matches[offset:offset + 30]]
    return 200, {'items': project_timeline_quotes(chat, items),
                 'more': len(matches) > offset + 30, 'total': len(matches)}


def archive_together(chat, body=None):
    today, name = date.today(), f'{chat.cfg.id}/together.json'
    if body is not None:
        raw = body.get('since')
        try:
            start = date.fromisoformat(raw) if raw else None
            if not isinstance(raw, str) or (start and start > today):
                raise ValueError
        except (TypeError, ValueError):
            return 400, {'error': '请选择今天或更早的日期。'}
        chat.store.replace(name, {'since': start.isoformat() if start else ''})
        return 200, {'ok': True}
    try:
        saved = json.loads((chat.store.root / name).read_text(encoding='utf-8'))
    except FileNotFoundError:
        saved = {}
    since = date.fromisoformat(saved['since']) if saved.get('since') else None
    counts, voices, rows = Counter(), defaultdict(set), _archive_rows(chat)
    for r in rows:
        if not r.get('delivery_rejected') and (d := _row_day(r)) and d <= today:
            counts[d] += 1
            voices[d].add(r['role'])
    streak, cur = 0, today if len(voices[today]) == 2 else today - timedelta(days=1)
    while len(voices[cur]) == 2:
        streak, cur = streak + 1, cur - timedelta(days=1)
    keepsakes = [{'id': r['message_id'], 'text': r['content'][:140]} for r in reversed(rows) if r.get('favorite') and (r.get('content') or '').strip()][:8]
    return 200, {'since': since.isoformat() if since else '', 'today': today.isoformat(), 'keepsakes': keepsakes,
                 'days': (today - since).days + 1 if since else None, 'streak': streak, 'lit_today': len(voices[today]) == 2,
                 'activity': {d.isoformat(): c for d, c in counts.items() if (today - d).days < 364}}
