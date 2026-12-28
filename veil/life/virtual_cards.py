"""Virtual transfers and gifts, ported from the VEIL phone chat.

A card is a chat gesture. New transfers settle virtual allowance, never real money. Either person can
send one. Only the recipient can receive or decline a pending card.
"""

import json
import re
import unicodedata
import uuid
from contextlib import suppress
from decimal import Decimal, InvalidOperation

from veil import prompts
from veil.chat import interactions as chat_interactions
from veil.core.agent_types import (
    SavedBubble, UserError, character_can_read_chat, identity_fields, now, semantic_role, user_name,
)
from veil.core.facts import decode_tool_arguments
from veil.life import wallet
from veil.system.ledger_recovery import saving


class VirtualCardError(ValueError):
    def __init__(self, zh, en):
        super().__init__(en)
        self.zh = zh
        self.en = en


AMOUNT_LIMIT = Decimal('1000000000000')
NOTE_LIMIT = 240
ICON_LIMIT = 24
GIFT_LIMIT = 500
CLIENT_ACTION_RE = re.compile(r'^[A-Za-z0-9_-]{8,64}$')
MESSAGE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,100}$')
_CONTROL = dict.fromkeys(map(ord, '\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069'), None)

TRANSFER_STATUS = {
    'pending': '待接收',
    'received': '已接收',
    'declined': '已拒绝',
    'returned': '已退回',
}
GIFT_STATUS = {
    'pending': '待收下',
    'accepted': '已收下',
    'declined': '已退回',
}
GIFT_ACTIONS = frozenset({'accept', 'decline'})


def _clean(value, limit):
    if not isinstance(value, str):
        return ''
    text = value.translate(_CONTROL)
    text = ''.join(ch if unicodedata.category(ch)[0] != 'C' else ' ' for ch in text)
    return re.sub(r'\s+', ' ', text).strip()[:limit]


def normalize_amount(value):
    if isinstance(value, bool) or value is None:
        raise VirtualCardError('金额无效。', 'The amount is invalid.')
    try:
        if isinstance(value, str):
            raw = value.strip()
            if not re.fullmatch(r'(?:0|[1-9]\d{0,12})(?:\.\d{1,2})?', raw):
                raise InvalidOperation
            number = Decimal(raw)
        elif isinstance(value, (int, float)):
            number = Decimal(str(value))
        else:
            raise InvalidOperation
        if not number.is_finite():
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        raise VirtualCardError('金额无效。', 'The amount is invalid.') from None
    if number <= 0 or number > AMOUNT_LIMIT:
        raise VirtualCardError('金额需要大于 0，且不超过 1,000,000,000,000。',
                                'Enter an amount greater than 0 and no more than 1,000,000,000,000.')
    if number != number.quantize(Decimal('0.01')):
        raise VirtualCardError('转账金额最多保留两位小数。', 'Use at most two decimal places for a transfer.')
    return f'{number:.2f}'


def normalize_note(value):
    if value is None:
        return ''
    if not isinstance(value, str):
        raise VirtualCardError('留言必须是文字。', 'The transfer note must be text.')
    note = _clean(value, NOTE_LIMIT + 1)
    if len(note) > NOTE_LIMIT:
        raise VirtualCardError('留言请控制在 240 个字以内。', 'The transfer note must be at most 240 characters.')
    return note


def normalize_icon(value):
    if value is None or value == '':
        value = '🎁'
    if not isinstance(value, str):
        raise VirtualCardError('请选一个礼物图标。', 'Choose a gift icon.')
    icon = _clean(value, ICON_LIMIT + 1)
    if not icon or len(icon) > ICON_LIMIT:
        raise VirtualCardError('礼物图标请控制在 1 到 24 个字。', 'A gift icon must contain 1–24 characters.')
    return icon


def normalize_gift(value):
    if not isinstance(value, str):
        raise VirtualCardError('礼物内容请写成文字。', 'Gift content must be text.')
    content = _clean(value, GIFT_LIMIT + 1)
    if not content or len(content) > GIFT_LIMIT:
        raise VirtualCardError('礼物内容请填写 1 至 500 个字。', 'Gift content must contain 1–500 characters.')
    return content


def _client_action_id(value):
    if not isinstance(value, str) or not CLIENT_ACTION_RE.fullmatch(value):
        return None
    return value


def _person(actor, user_name, character_name):
    return user_name if semantic_role(actor) == 'user' else character_name


def build_card(kind, fields, sender):
    sender = semantic_role(sender)
    if sender not in ('user', 'character'):
        raise VirtualCardError('发送方无效。', 'The sender is invalid.')
    if not isinstance(fields, dict):
        raise VirtualCardError('卡片内容无效。', 'The card payload is invalid.')
    recipient = 'character' if sender == 'user' else 'user'
    if kind == 'transfer':
        return {
            'type': 'transfer',
            'wallet_linked': True,
            'amount': normalize_amount(fields.get('amount')),
            'note': normalize_note(fields.get('note', '')),
            'sender': sender,
            'recipient': recipient,
            'status': 'pending',
        }
    if kind == 'gift':
        return {
            'type': 'gift',
            'icon': normalize_icon(fields.get('icon')),
            'content': normalize_gift(fields.get('content')),
            'sender': sender,
            'recipient': recipient,
            'status': 'pending',
        }
    raise VirtualCardError('卡片类型无效。', 'The card type is invalid.')


def can_apply(card, actor, action):
    if (not isinstance(card, dict) or semantic_role(actor) not in ('user', 'character')
            or semantic_role(actor) != semantic_role(card.get('recipient'))):
        return False
    if card.get('type') == 'transfer':
        if card.get('status') == 'pending':
            return action in ('receive', 'decline')
        return False
    if card.get('type') == 'gift':
        return card.get('status') == 'pending' and action in GIFT_ACTIONS
    return False


def next_status(card, action):
    if not can_apply(card, card.get('recipient'), action):
        raise VirtualCardError('现在不能这样处理这张卡片。', 'This card action is not available.')
    if card['type'] == 'transfer':
        return {'receive': 'received', 'decline': 'declined'}[action]
    return 'accepted' if action == 'accept' else 'declined'


def card_text(card, message_id, user_name, character_name):
    sender = _person(card['sender'], user_name, character_name)
    recipient = _person(card['recipient'], user_name, character_name)
    if card['type'] == 'transfer':
        status = TRANSFER_STATUS[card['status']]
        note = card.get('note') or '无留言'
        return (f'[VEIL虚拟转账 {message_id}] {sender} 发给 {recipient} ¥{card["amount"]}；'
                f'状态：{status}；留言：{note}。'
                + ('接收时记入虚拟钱包，不涉及真实资金。' if card.get('wallet_linked') else '这是聊天里的虚拟互动，不是真实转账、余额或支付。'))
    status = GIFT_STATUS[card['status']]
    quoted = json.dumps(card['content'], ensure_ascii=False)
    return (f'[VEIL虚拟礼物 {message_id}] {sender} 发给 {recipient} {card["icon"]} {quoted}；'
            f'状态：{status}。这是聊天里的虚拟礼物，不是真实购买、送达或物品。')


def event_text(card, message_id, action, actor, user_name, character_name):
    name = _person(actor, user_name, character_name)
    if card['type'] == 'transfer':
        verb = {'receive': '收下了', 'decline': '拒绝了', 'return': '退回了'}[action]
        note = card.get('note') or '无留言'
        return (f'[VEIL转账结果 {message_id}] {name}{verb} ¥{card["amount"]}；留言：{note}。'
                + ('接收后已记入虚拟钱包，没有真实资金变动。' if card.get('wallet_linked') and action == 'receive'
                   else '没有真实资金变动。'))
    verb = '收下了' if action == 'accept' else '退回了'
    quoted = json.dumps(card['content'], ensure_ascii=False)
    return (f'[VEIL礼物结果 {message_id}] {name}{verb} {card["icon"]} {quoted}。'
            '只改变这张虚拟礼物的状态，没有真实物品。')


def event_payload(card, message_id, action, actor):
    payload = {
        'card_id': message_id,
        'type': card['type'],
        'action': action,
        'actor': semantic_role(actor),
    }
    for key in ('amount', 'note', 'icon', 'content'):
        if key in card:
            payload[key] = card[key]
    return payload


def virtual_card_context(chat):
    user = user_name(chat.cfg)
    lines = []
    for row in chat.history_events:
        if not character_can_read_chat(row):
            continue
        card = row.get('virtual_card')
        message_id = row.get('message_id')
        if not isinstance(card, dict) or not isinstance(message_id, str) or semantic_role(card.get('recipient')) != 'character':
            continue
        if card.get('type') == 'transfer' and card.get('status') == 'pending':
            lines.append(f'- message_id={message_id} transfer ¥{card.get("amount")} from {user}, '
                         f'note: {card.get("note") or "none"}. You may card_action receive or decline.')
        elif card.get('type') == 'gift' and card.get('status') == 'pending':
            lines.append(f'- message_id={message_id} gift {card.get("icon") or ""} '
                         f'{card.get("content") or ""} from {user}. You may card_action accept or decline.')
    if not lines:
        return None
    return prompts.fill(prompts.text('chat.virtual_cards'), {
        'character_name': chat.cfg.name, 'cards': '\n'.join(lines),
    })


CARD_ACTION = {'type': 'function', 'function': {
    'name': 'card_action',
    'description': 'Receive or decline a pending virtual card sent to you.',
    'parameters': {'type': 'object', 'properties': {
        'message_id': {'type': 'string', 'minLength': 1, 'maxLength': 100},
        'action': {'type': 'string', 'enum': ['receive', 'decline', 'accept']},
    }, 'required': ['message_id', 'action'], 'additionalProperties': False},
}}


def card_fields(chat, card, message_id):
    wallet.check_transfer(chat, card)
    return {'virtual_card': card, 'content': card_text(card, message_id, user_name(chat.cfg), chat.cfg.name)}


def create_virtual_card(chat, sender, kind, fields, client_action_id=None):
    card, cid = build_card(kind, fields, sender), _client_action_id(client_action_id)
    if cid and (existing := next((r for r in reversed(chat.store.read_incremental(chat.path))
                                  if r.get('client_action_id') == cid and isinstance(r.get('virtual_card'), dict)), None)):
        if any(identity_fields(existing['virtual_card']).get(k) != v for k, v in card.items() if k not in ('status', 'wallet_linked')):
            raise VirtualCardError('这次重试的卡片内容变了，请重新发送。', 'This retry has different card content.')
        return existing, False
    mid = uuid.uuid4().hex
    is_char = semantic_role(sender) == 'character'
    row = {'role': 'assistant' if is_char else 'user', 'origin': 'reply' if is_char else 'card',
           'message_id': mid, **card_fields(chat, card, mid)}
    if cid:
        row['client_action_id'] = cid
    with chat.store.mutex:
        if chat_interactions.relationship_state(chat)['user' if is_char else 'character']['blocked']:
            row['delivery_rejected'] = 'blocked'
        chat.store.append(chat.path, row)
    with suppress(UserError):
        chat.history, chat.rounds = chat.recent()
    return row, True


def act_on_virtual_card(chat, actor, message_id, action):
    if not isinstance(message_id, str) or not MESSAGE_ID_RE.fullmatch(message_id):
        raise VirtualCardError('无效的消息。', 'The message id is invalid.')
    if not isinstance(action, str):
        raise VirtualCardError('这个操作无效。', 'This card action is invalid.')
    with chat.store.mutex:
        index, row = chat_interactions.message_record(chat, message_id, archive=True)
        if not isinstance(card := row.get('virtual_card'), dict) or card.get('type') not in ('transfer', 'gift'):
            raise VirtualCardError('找不到这张虚拟卡片。', 'That virtual card was not found.')
        if row.get('delivery_rejected'):
            raise VirtualCardError('该消息被拒收，不能领取卡片。', 'This card was rejected and cannot be received.')
        if not can_apply(card, actor, action):
            if semantic_role(card.get('sender')) == semantic_role(actor) and semantic_role(card.get('recipient')) != semantic_role(actor):
                raise VirtualCardError('这张卡片要等对方处理。', 'This card is addressed to the other person.')
            raise VirtualCardError('现在不能这样处理这张卡片。', 'This card can no longer be changed that way.')
        if card.get('wallet_linked'):
            # The stable receipt ID makes a retry after a failed chat write idempotent.
            wallet.settle_transfer(chat, identity_fields(card), message_id, action)
        updated = {**identity_fields(card), 'status': next_status(card, action)}
        content, is_char = card_text(updated, message_id, user_name(chat.cfg), chat.cfg.name), semantic_role(actor) == 'character'
        event = {'role': 'assistant' if is_char else 'user', 'message_id': uuid.uuid4().hex, 'time': now(),
                 'content': event_text(updated, message_id, action, actor, user_name(chat.cfg), chat.cfg.name),
                 'origin': 'reply' if is_char else 'card', 'virtual_card_event': event_payload(updated, message_id, action, actor)}
        try:
            chat.store.update_record(chat.path, index, {'virtual_card': updated, 'content': content}, append=event)
        except (OSError, UserError) as exc:
            if card.get('wallet_linked') and action == 'receive':
                raise UserError('转账已入账，卡片状态未同步。可再次接收原卡片补齐回执，不会重复入账。') from exc
            raise
    with suppress(UserError):
        chat.history, chat.rounds = chat.recent()
    return updated, event, content


def card_action(chat, arguments):
    try:
        args = decode_tool_arguments(arguments)
    except (ValueError, TypeError):
        args = None
    if not isinstance(args, dict) or set(args) != {'message_id', 'action'} or not all(isinstance(args.get(k), str) for k in ('message_id', 'action')):
        return 'card_action needs a message_id and an action. Nothing was changed.', '被拒绝', 'card_action'
    try:
        with saving():
            updated, event, content = act_on_virtual_card(chat, 'assistant', args['message_id'], args['action'])
    except VirtualCardError as exc:
        return f'{exc.en} Nothing was changed.', '被拒绝', 'card_action'
    except UserError as exc:
        return str(exc), '被拒绝', 'card_action'
    if callable(cb := getattr(chat, 'virtual_card_changed', None)):
        cb(args['message_id'], updated, content)
    output = chat.bg.on_message if chat.turn.autonomy and chat.bg else chat.output
    (output or chat.output)(SavedBubble(chat.cfg.name, event))
    return (
        f'Updated the virtual card {args["message_id"]} with {args["action"]}. '
        f'Result message_id={event["message_id"]}. No real money or property moved.'
    ), '成功', 'card_action'
