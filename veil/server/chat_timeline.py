"""Chat timeline restoration, message actions, archive search, and together summary."""
import json
import re
import uuid
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache

from veil import interaction
from veil.chat import message_actions, processing
from veil.chat.attachment_utils import MEDIA_ID_PATTERN
from veil.chat.reply_cadence import reconcile_reply_later
from veil.core.agent_types import (
    MESSAGE_ID_RE,
    ChatOutput,
    UserError,
    identity_text,
    is_shared_chat_message,
    timeline_time,
)
from veil.life import virtual_cards
from veil.life.wallet import transfer_message_id
from veil.tools.tool_activity import display_call
from veil.tools.tool_facts import tool_fact_rows

REACTION_REPLY_WINDOW_SECONDS = 300
CARD_ACTIONS = {'create_transfer': 'transfer', 'create_gift': 'gift', 'card_receive': 'receive', 'card_accept': 'accept', 'card_decline': 'decline'}
MEMORY_KIND_LABELS = {
    'search': '搜索命中', 'feel': '情绪相关', 'context': '借上文命中', 'opening': '开场', 'rotation': '轮换选出',
    'random': '随机想起', 'association': '自然浮现', 'relevant': '相关记忆', 'followup': '追问延续',
}
MEDIA_WARNING = '消息已移除，但部分媒体文件或索引未能清理，请检查本机存储。'


class ChatAction:
    def __init__(self, action, payload):
        self.action, self.payload = action, payload


def _valid_id(value):
    return isinstance(value, str) and bool(MESSAGE_ID_RE.fullmatch(value))


def valid_message_action(body):
    if not isinstance(body, dict):
        return False
    action = body.get('action')
    if action == 'clear_chat_css':
        return set(body) == {'action', 'expires_at'} and type(body['expires_at']) in (int, float)
    if isinstance(action, str) and action in interaction.RELATIONSHIP_ACTIONS:
        return interaction.valid_relationship_action(body)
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
        'edit': lambda: set(body) in (base | {'content'}, base | {'content', 'previous_content'})
                and isinstance(body.get('previous_content', ''), str)
                and isinstance(v := body['content'], str) and 0 < len(v) <= 12000 and bool(v.strip()),
        'favorite': lambda: set(body) == base | {'favorite'} and type(body.get('favorite')) is bool,
    }
    return checks[action]() if action in checks else set(body) == base


def post_message_action(hub, body):
    if not valid_message_action(body):
        return 400, {'ok': False, 'message': '无效的消息操作。'}
    action, mid = body.get('action'), body.get('message_id')
    if action == 'delete' and (media_id := body.get('media_id')):
        try:
            result = hub.discard_voice(media_id)
        except (OSError, UserError):
            return 503, {'ok': False, 'message': '录音没有删除，请稍后重试。'}
        if not result:
            return 409, {'ok': False, 'message': '录音不是可删除的未发送草稿。'}
        return 200, {'ok': True, 'message': result, 'action': action}
    chat = hub.chat
    if action in interaction.RELATIONSHIP_ACTIONS or action in ('clear_chat_css', 'read', 'react', 'favorite', 'voice_state'):
        if chat is None:
            return 409, {'ok': False}
        try:
            if action == 'clear_chat_css':
                return 200, {'ok': True, 'cleared': interaction.clear_chat_css(chat, body['expires_at'])}
            if action in interaction.RELATIONSHIP_ACTIONS:
                return 200, {'ok': True, 'relationship': interaction.relationship_action(chat, 'user', body)}
            with hub.cond:
                if action == 'read':
                    interaction.record_read_receipts(chat, body['message_ids'])
                    return 200, {'ok': True}
                if action == 'favorite':
                    favorite = interaction.record_user_favorite_event(chat, mid, body['favorite'])
                    return 200, {'ok': True, 'message': '已收藏消息。' if favorite else '已取消收藏。', 'action': action}
                if action == 'react':
                    return 200, {'ok': True, 'reactions': interaction.record_user_reaction(chat, mid, body['emoji'])}
                return 200, {'ok': True, 'voice': interaction.record_voice_state(chat, mid, body['state'])}
        except UserError as exc:
            if action in ('clear_chat_css', 'favorite'):
                return 409, {'ok': False, 'message': str(exc)}
            return 400, {'ok': False, 'error': str(exc)}
        except OSError:
            if action == 'clear_chat_css':
                return 503, {'ok': False, 'message': '互动通知保存失败，请重试。'}
            return 503, {'ok': False, 'error': '互动状态未能保存。'}
    if action in ('heart', 'memory'):
        try:
            if action == 'memory':
                items, kinds = message_memory(hub, mid)
                return 200, {'ok': True, 'items': items, 'kinds': kinds}
            if hub.chat is None:
                raise UserError('当前消息不可用。')
            _, row = message_actions.message_record(hub.chat, mid)
            if not processing.current_assistant_reply(hub.chat, row):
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
    try:
        result = _apply_message_action(hub, body)
    except UserError as exc:
        return 409, {'ok': False, 'message': str(exc), 'action': None}
    return 200, {'ok': True, 'message': result, 'action': action}


def queue_request_reply(hub):
    with hub.cond:
        if hub.stopping or hub.stopped:
            return False
        if hub.input_coordinator.has_action('request_reply'):
            return True
        queued = {'last_reply': processing.latest_reply_message_id(hub.chat)} if hub.busy and not hub.autonomy_busy and hub.chat else {}
        hub.input_coordinator.enqueue(ChatAction('request_reply', queued))
        if hub.autonomy_busy:
            hub.background_state.request_interrupt()
        hub.busy = True
        return True


def timeline_attachments(hub, attachments):
    return [info for item in attachments or [] if isinstance(item, dict) if (info := hub.media.attachment_info(item.get('id')))]


def _voice_status(media, lookup):
    if media and media.get('kind') == 'voice' and lookup and (updated := lookup(media.get('id'))):
        return {**media, **{k: updated[k] for k in ('transcript', 'transcription_error') if k in updated}}
    return media


def _message_fields(row, state, heart_ids):
    fields = {k: row[k] for k in ('virtual_card', 'virtual_card_event') if isinstance(row.get(k), dict)}
    if row.get('delivery_rejected'):
        fields['delivery_rejected'] = row['delivery_rejected']
    if row.get('reply_to') and not row.get('recalled'):
        fields['reply_to'] = row['reply_to']
    if row.get('message_id') in heart_ids:
        fields['has_heart'] = True
    if state.get('reactions'):
        fields['reactions'] = state['reactions']
    if voice := state.get('voice' if row.get('role') == 'assistant' else 'character_voice'):
        fields['voice_state'] = voice
    if state.get('character_favorite'):
        fields.update(character_favorite=True, character_favorite_note=state.get('character_favorite_note', ''))
    return fields


def bubble_fields(hub, row, *, state=None, heart_ids=()):
    fields = {k: row[k] for k in ('message_id', 'request_id', 'life_id') if isinstance(row.get(k), str)}
    fields.update(_message_fields(row, state or {}, heart_ids))
    if row.get('input_message_ids'):
        fields['input_message_ids'] = row['input_message_ids']
    elif parent := row.get('regeneration_parent_message_id'):
        fields['input_message_ids'] = [parent]
    if row.get('autonomy_run_id'):
        fields['autonomous'] = True
    if isinstance(row.get('memory_refs'), list) and row['memory_refs']:
        fields['memory_refs'] = row['memory_refs']
    if attachments := timeline_attachments(hub, row.get('attachments')):
        fields['attachments'] = attachments
    media = row.get('media')
    if row.get('role') == 'user':
        media = _voice_status(media, hub.media.info)
    elif isinstance(media, dict):
        media = hub.media.register_voice_media(media)
    return {**fields, 'media': media} if media else fields


def project_timeline_quotes(chat, events):
    sources = processing.quote_sources(chat, events)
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


def publish_interaction_update(hub, chat, event):
    kind, mid = event['kind'], event.get('message_id')
    if kind == 'heart':
        hub.push('message_updated', '', message_id=mid, has_heart=event['has_heart'])
        return
    with hub.cond:
        # Commit order and delivery order can differ. Resolve the source and state here, once.
        row = processing.find_chat_row(chat, mid) if mid else None
        if kind in interaction.MESSAGE_STATE_EVENTS and is_shared_chat_message(row):
            fields = interaction.current_message_update(chat, kind, event['actor'], mid)
            hub.push('message_updated', '', message_id=mid, **fields)
        activity = interaction.interaction_activity(chat, event, row)
        if activity:
            eid = hub.push('interaction_activity', **activity)
        if kind == 'relationship':
            hub.push('relationship_updated', '', relationship=interaction.relationship_state(chat))
    if activity and event.get('soft_notice'):
        from veil.autonomy import phone_push
        phone_push.notify(chat.cfg, 'interaction', store=chat.store, body=activity['text'], view=(hub, eid))
    if activity and event.get('offer_reply') and activity.get('message_id'):
        _offer_reaction_reply(hub, {**activity, 'emoji': event['emoji']})


def _heart_ids(chat, rows):
    heart_bubbles, heart_ids = {}, set()
    for row in rows:
        fu = row.get('heart_followup') or {}
        direct, delayed = row.get('heart_note') or row.get('heart_idea'), fu.get('heart_note') or fu.get('heart_idea')
        if not (direct or delayed) or not processing.current_assistant_reply(chat, row):
            continue
        mid = row['message_id']
        if delayed:
            heart_ids.add(mid)
        if direct:
            heart_bubbles[(row['request_id'], row.get('heart_note_time') or row.get('heart_idea')) if row.get('request_id') else mid] = mid
    heart_ids.update(heart_bubbles.values())
    return heart_ids


def restore_chat_timeline(hub, chat, *, unsent=()):
    chat.interaction_updated = lambda payload: publish_interaction_update(hub, chat, payload)
    interaction_events = interaction.read_interactions(chat)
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
                virtual_cards.act_on_virtual_card(chat, card['recipient'], mid, 'receive')
            except (UserError, ValueError, OSError):
                hub.push('notice', '转账已入账，卡片回执未能保存。请检查存储后重启重试。')
    visible = [row for row in chat.history_events if is_shared_chat_message(row)]
    targets = {r['message_id'] for r in chat.history_events if r.get('message_id') and not r.get('recalled')}
    states = interaction.project_message_states(chat, interaction_events, targets=targets)
    cutoff = getattr(chat, 'history_window', {}).get('cutoff', '')
    activities = [{'role': 'interaction_activity', **i}
                  for i in interaction.recent_interaction_activity(chat, after=cutoff,
                                                                        interaction_events=interaction_events)]
    heart_ids = _heart_ids(chat, chat.history_events)
    user_ids = {row['message_id'] for row in visible if row['role'] == 'user'}
    request_ids = {row['request_id'] for row in visible if row['role'] in ('user', 'assistant') and row.get('request_id')}
    traces = []
    linked = (row for row in chat.store.read_incremental(f'{chat.cfg.id}/tools.jsonl')
              if row.get('call_id') and (user_ids.intersection(row.get('chat_message_ids') or ()) or (
                  not row.get('autonomy_run_id') and row.get('source') != '自主活动' and row.get('request_id') in request_ids)))
    for row, orphaned in tool_fact_rows(linked):
        if orphaned or not (text := display_call(chat.cfg, row, history=True)):
            continue
        traces.append({'role': 'trace', 'content': text, 'time': row['time'],
                       'request_id': row['request_id'], 'elapsed': row.get('chat_elapsed')})
    timeline = [*chat.history_events, *activities, *unsent]
    for trace in traces:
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
        state = states.get(msg['message_id'], {})
        hub.push(msg['role'], msg['content'], time=msg['time'], history=True, source=msg.get('source'), favorite=state.get('favorite', False),
                 **({'recalled': True} if msg.get('recalled') else {}),
                 **bubble_fields(hub, msg, state=state, heart_ids=heart_ids))
    batches = processing.processing_batches(chat)
    if read_id := processing.latest_read_message_id(chat, batches):
        hub.push('message_read', '', message_id=read_id)
    if unresolved := processing.unresolved_chat_notice(chat, batches):
        hub.output(ChatOutput(unresolved[1], request_id=unresolved[0], is_error=True))
    reconcile_reply_later(chat, batches)


def _apply_message_action(hub, body):
    action, message_id = body['action'], body.get('message_id')
    is_card = action in CARD_ACTIONS
    if hub.chat is None:
        raise UserError('当前聊天不可用。' if is_card else '无效的消息操作。')
    with hub.cond:
        if hub.stopping or hub.stopped:
            raise UserError('Agent 服务已退出。')
        if hub.chat_occupied or hub.input_coordinator.submission_pending or hub.autonomy_busy:
            raise UserError(identity_text('{character_name} 正在处理消息，请稍后再试。', hub.chat.cfg))
        hub.message_action_busy = True
    try:
        if is_card:
            from veil.life.virtual_cards import VirtualCardError
            try:
                if action in ('create_transfer', 'create_gift'):
                    card = body['card']
                    fields = {k: card[k] for k in ('amount', 'note', 'icon', 'content') if k in card}
                    row, created = virtual_cards.create_virtual_card(
                        hub.chat, 'user', CARD_ACTIONS[action], fields,
                        client_action_id=card.get('client_id'),
                    )
                    if created:
                        hub.push('user', row['content'], **bubble_fields(hub, row))
                    return '虚拟卡片已发送。'
                updated, event, text = virtual_cards.act_on_virtual_card(hub.chat, 'user', message_id, CARD_ACTIONS[action])
                hub.publish_virtual_card(message_id, updated, text)
                hub.push(event['role'], event['content'], message_id=event['message_id'], virtual_card_event=event['virtual_card_event'])
                return '虚拟卡片状态已更新。'
            except VirtualCardError as exc:
                raise UserError(exc.zh) from exc
        if action == 'regenerate':
            request = processing.prepare_regeneration(hub.chat, message_id)
            with hub.cond:
                hub.input_coordinator.enqueue(ChatAction('regenerate', request))
                hub.busy = True
            return '已开始重新生成。'
        if action == 'delete':
            ids = body.get('message_ids', [message_id])
            inputs = hub.input_coordinator
            if len(ids) == 1 and (mid := ids[0]) in inputs.retryable:
                with hub.cond, hub.chat.store.mutex:
                    if inputs.submission_pending or mid not in inputs.retryable:
                        raise UserError('消息正在发送，请稍后再试。')
                    rows = message_actions.retire_submissions(hub.chat, unsent_id=mid)
                    inputs.accept(mid, inputs.retryable[mid])
            else:
                rows = message_actions.delete_messages(hub.chat, ids)
            warning = (getattr(hub.chat, 'message_removed', None) or hub.publish_removed)(rows)
            return warning or ('已删除所选消息。' if len(rows) > 1 else '消息已删除。')
        if action == 'edit':
            row = message_actions.edit_message(hub.chat, message_id, body['content'], body.get('previous_content'))
            hub.publish_edit(row)
            return '消息已更新。'
        if action == 'recall':
            row = message_actions.recall_message(hub.chat, message_id)
            return (getattr(hub.chat, 'message_recalled', None) or hub.publish_recalled)(row) or '消息已撤回。'
        raise UserError('无效的消息操作。')
    except OSError as exc:
        raise UserError('虚拟卡片未能安全保存，请保留数据后重试。' if is_card else '消息记录未能安全更新，请保留数据后重试。') from exc
    finally:
        # A reply can start during a save. Release only the lock owned by this action.
        with hub.cond:
            hub.message_action_busy = False
            hub.cond.notify_all()


def message_memory(hub, message_id):
    if hub.chat is None or not isinstance(message_id, str):
        raise UserError('无效的消息。')
    _, row = message_actions.message_record(hub.chat, message_id)
    if row.get('role') != 'assistant':
        raise UserError(identity_text('只有 {character_name} 的回复有记忆引用。', getattr(hub.chat, 'cfg', None)))
    refs = row.get('memory_refs') if isinstance(row.get('memory_refs'), list) else []
    items = list(dict.fromkeys(r for r in refs if _valid_id(r)))[:24]
    kinds = row.get('memory_ref_kinds') or {}
    return items, {k: MEMORY_KIND_LABELS[kinds[k]] for k in items if isinstance(kinds, dict) and kinds.get(k) in MEMORY_KIND_LABELS}


# ── Archive search & together summary ──

def _row_day(row):
    try:
        return datetime.fromisoformat(row.get('time') or '').astimezone().date()
    except ValueError:
        return None


def _row_view(row, state, attachment_info, heart_ids):
    result = {'id': row['message_id'], 'sender': row['role'], 'time': row.get('time'),
              'text': row.get('content') or '', 'favorite': bool(state.get('favorite')), 'character_favorite': False}
    result.update(_message_fields(row, state, heart_ids))
    if isinstance(media := row.get('media'), dict):
        # Public chat attachment metadata, never the local filesystem path.
        keys = ('id', 'filename', 'kind', 'mime', 'name', 'duration', 'transcript')
        result['media'] = {k: media[k] for k in keys if k in media}
        if isinstance(media.get('album'), list):
            result['media']['album'] = [{k: item[k] for k in keys if k in item} for item in media['album'] if isinstance(item, dict)]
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


def _archive_view(chat, voice_revision):
    # Scope the query index to the Store generation. Rewrites discard it with the old rows.
    with chat.store.mutex:
        ledger, tail = chat.store.incremental_state(chat.path)
        receipts = processing.receipt_index(chat)
        ledger = ledger or {'rows': [], 'offset': 0}
        key = (ledger['offset'], tail, receipts.generation if receipts.interactions else None,
               len(receipts.interactions), voice_revision, chat.turn.regeneration_replaced_ids)
        if ledger.get('archive_key') == key:
            return ledger['archive']
        ledger['archive_build_key'] = key
        source = ledger['rows'] + tail
        events = receipts.interactions.copy()

    rows = [r if _valid_id(r.get('message_id')) else processing.chat_event(r) for r in source
            if r.get('role') in ('user', 'assistant') and not (r.get('print_receipt') or r.get('recalled') or r.get('deleted'))]
    positions = {r['message_id']: i for i, r in enumerate(rows)}
    states = interaction.project_message_states(chat, events)
    hearts = _heart_ids(chat, rows)
    lookup = getattr(chat, 'voice_info', None)

    @lru_cache(maxsize=4)
    def select(term, day, kind, sender, favorites):
        def matches(row):
            if sender and row['role'] != sender or day and _row_day(row) != day:
                return False
            if kind and kind != 'all' and _archive_kind(row) != kind:
                return False
            if favorites:
                state = states.get(row['message_id'], {})
                if not (state.get('favorite') or state.get('character_favorite')):
                    return False
            if not term:
                return True
            media = row.get('media') or {}
            if row['role'] == 'user' and media.get('kind') == 'voice':
                media = _voice_status(media, lookup)
            fields = (row.get('content'), media.get('name'), media.get('transcript'), media.get('filename'))
            return any(term in str(value or '').casefold() for value in fields) or any(
                term in str(item.get(k) or '').casefold()
                for item in row.get('attachments') or () if isinstance(item, dict) for k in ('name', 'filename'))

        return [r for r in reversed(rows) if matches(r)]

    view = rows, positions, states, hearts, select, uuid.uuid4().hex
    with chat.store.mutex:
        if ledger.get('archive_key') == key:
            return ledger['archive']
        if ledger.get('archive_build_key') == key:
            ledger['archive_key'], ledger['archive'] = key, view
        return view


def archive_search(chat, query, attachment_info=None, *, voice_revision=0):
    target = query.get('id', [''])[0]
    term, fav = query.get('q', [''])[0].strip().casefold(), query.get('favorites') == ['1']
    kind, sender = query.get('kind', [''])[0], query.get('sender', [''])[0]
    try:
        offset = max(0, int(query.get('offset', ['0'])[0]))
        limit = min(300, max(1, int(query.get('limit', ['30'])[0])))
        day = date.fromisoformat(query['day'][0]) if 'day' in query else None
    except ValueError:
        return 400, {'error': '搜索条件不正确。'}
    if kind not in ('', 'all', 'media', 'files', 'links', 'keepsakes') or sender not in ('', 'user', 'assistant'):
        return 400, {'error': '搜索条件不正确。'}
    if not (target or term or day or fav or kind):
        return 200, {'items': [], 'more': False}

    rows, positions, states, hearts, select, revision = _archive_view(chat, voice_revision)
    if target:
        if (idx := positions.get(target)) is None:
            return 404, {'error': '这条消息已经不在聊天记录里。'}
        page, result = rows[max(0, idx - 5):idx + 6], {}
    else:
        matches = select(term, day, kind, sender, fav)
        page = matches[offset:offset + limit]
        result = {'more': len(matches) > offset + limit, 'total': len(matches), 'revision': revision}
    items = []
    for row in page:
        if row['role'] == 'user' and row.get('media'):
            row = {**row, 'media': _voice_status(row['media'], getattr(chat, 'voice_info', None))}
        items.append(_row_view(row, states.get(row['message_id'], {}), attachment_info, hearts))
    return 200, {**result, 'items': project_timeline_quotes(chat, items)}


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
        since = start.isoformat() if start else ''
        chat.store.replace(name, {'since': since})
        return 200, {'ok': True, 'since': since, 'days': (today - start).days + 1 if start else None}
    try:
        saved = json.loads((chat.store.root / name).read_text(encoding='utf-8'))
    except FileNotFoundError:
        saved = {}
    since = date.fromisoformat(saved['since']) if saved.get('since') else None
    with chat.store.mutex:
        ledger, extra = chat.store.incremental_state(chat.path)
        ledger = ledger or {'rows': []}
        start, days = ledger['together'] if not extra and 'together' in ledger else (0, defaultdict(Counter))
        for r in ledger['rows'][start:] + extra:
            if r.get('role') in ('assistant', 'user') and not r.get('print_receipt') and is_shared_chat_message(r) and (d := _row_day(r)):
                days[d][r['role']] += 1
        if not extra:
            ledger['together'] = len(ledger['rows']), days
        lit = len(days.get(today, ())) == 2
        streak, cur = 0, today if lit else today - timedelta(days=1)
        while len(days.get(cur, ())) == 2:
            streak, cur = streak + 1, cur - timedelta(days=1)
        activity = {d.isoformat(): sum(c.values()) for d, c in days.items() if 0 <= (today - d).days < 364}
    return 200, {'since': since.isoformat() if since else '', 'today': today.isoformat(),
                 'days': (today - since).days + 1 if since else None, 'streak': streak, 'lit_today': lit,
                 'activity': activity}
