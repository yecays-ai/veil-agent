"""Virtual allowance only. A single role-local interaction journal is the receipt and ledger."""
from decimal import Decimal
import json
import logging
import uuid

from veil.chat.interactions import PROCESSING_LOG, interaction_activity, publish_event, read_interactions
from veil.core.agent_types import ToolRejected, UserError, now

WALLET_TOOL = {'type': 'function', 'function': {
    'name': 'pocket',
    'description': 'View your virtual allowance or move it between pocket and savings, set a savings goal, record a virtual expense, gift or debt/credit. Debt and credit change the same signed pocket balance; savings goal shortfall includes any overdraft. No real money. Only the owner can reward, fine, edit or delete.',
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['view', 'save', 'withdraw', 'goal', 'gift', 'expense', 'owe', 'owed']},
        'amount_cents': {'type': 'integer', 'description': 'Positive amount in cents (100 = 1 yuan).'},
        'reason': {'type': 'string', 'maxLength': 240, 'description': 'Reason, or the goal name.'},
        'offset': {'type': 'integer', 'minimum': 0, 'description': 'View older receipts, starting with the newest 20.'},
    }, 'required': ['action'], 'additionalProperties': False},
}}

OWNER_ACTIONS = {'reward', 'fine', 'edit', 'delete'}
SHARED_ACTIONS = {'save', 'withdraw', 'goal', 'gift', 'expense', 'owe', 'owed'}
MAX_CENTS = 2**53 - 1
TRANSFER_PREFIX = 'transfer-'


def transfer_message_id(event):
    if event['kind'] == 'wallet' and event['action'] in ('reward', 'gift') and event['id'].startswith(TRANSFER_PREFIX):
        return event['id'][len(TRANSFER_PREFIX):]
    return None


def _rows(chat, events=None):
    return [event for event in (read_interactions(chat) if events is None else events) if event['kind'] == 'wallet']


def snapshot(chat, rows=None):
    if rows is None:
        rows = _rows(chat)
    receipts = {}
    for event in rows:
        action = event['action']
        if action == 'delete':
            receipts.pop(event['target_id'], None)
        elif action == 'edit':
            if target := receipts.get(event['target_id']):
                target.update(amount_cents=event['amount_cents'], reason=event['reason'], revision=event['id'])
        else:
            receipt = {**event, 'revision': event['id']}
            if transfer_message_id(event):
                receipt['is_transfer'] = True
            receipts[event['id']] = receipt
    state = {'pocket_cents': 0, 'savings_cents': 0, 'goal': None, 'transactions': list(receipts.values()), 'revision': len(rows)}
    for event in receipts.values():
        action, amount = event['action'], event['amount_cents']
        pocket, savings = {
            'reward': (amount, 0), 'fine': (-amount, 0), 'save': (-amount, amount),
            'withdraw': (amount, -amount), 'gift': (-amount, 0), 'expense': (-amount, 0),
            'owe': (-amount, 0), 'owed': (amount, 0),
        }.get(action, (0, 0))
        state['pocket_cents'] += pocket
        state['savings_cents'] += savings
        if action == 'goal':
            state['goal'] = {'amount_cents': amount, 'name': event['reason']}
    goal = state['goal']
    state['goal_remaining_cents'] = (max(0, goal['amount_cents'] - state['savings_cents'] + max(0, -state['pocket_cents']))
                                     if goal else None)
    return state


def mark_ledger_changed(chat):
    chat.ledger_revision = getattr(chat, 'ledger_revision', 0) + 1


def update(chat, args, *, actor, record_id=None):
    if not isinstance(args, dict):
        raise ToolRejected('Invalid wallet request.')
    action = args.get('action')
    if action == 'view':
        return snapshot(chat)
    if not isinstance(action, str) or action not in SHARED_ACTIONS | (OWNER_ACTIONS if actor == 'user' else set()):
        raise ToolRejected('Wallet action is unavailable. Only the owner can reward, fine, edit or delete.')
    event = {'kind': 'wallet', 'actor': actor, 'action': action, 'id': record_id or uuid.uuid4().hex}
    if action in ('edit', 'delete'):
        event.update(target_id=args.get('target_id'), target_revision=args.get('target_revision'))
    if action != 'delete':
        amount, reason = args.get('amount_cents'), args.get('reason')
        reason = reason.strip() if isinstance(reason, str) else ''
        if type(amount) is not int or not 0 < amount <= MAX_CENTS or len(reason) > 240:
            raise ToolRejected('Enter a positive amount in whole cents.')
        event.update(amount_cents=amount, reason=reason)
    with chat.store.mutex:
        rows = _rows(chat)
        if record_id and (previous := next((row for row in rows if row['id'] == record_id), None)):
            if any(previous.get(k) != v for k, v in event.items()):
                raise ToolRejected('This wallet request ID was already used.')
            return snapshot(chat, rows)
        if action == 'gift' and transfer_message_id(event):
            require_transfer_funds(chat, snapshot(chat, rows)['pocket_cents'], event['amount_cents'])
        target = None
        if action in ('edit', 'delete'):
            state = snapshot(chat, rows)
            target = next((row for row in state['transactions'] if row['id'] == event['target_id']), None)
            if not target or target['revision'] != event['target_revision']:
                raise ToolRejected('小票已变更，请重新打开后再操作。')
            if action == 'delete':
                event.update(amount_cents=target['amount_cents'], reason=target['reason'])
            elif all(event[k] == target[k] for k in ('amount_cents', 'reason')):
                return state
        underlying = target['action'] if target else action
        if action != 'delete' and underlying == 'goal' and not event['reason']:
            raise ToolRejected('A savings goal needs a name.')
        event['at'] = now()
        rows.append(event)
        state = snapshot(chat, rows)
        increasing_savings = underlying == 'save' and (not target or action == 'edit' and event['amount_cents'] > target['amount_cents'])
        if state['savings_cents'] < 0 or (increasing_savings and state['pocket_cents'] < 0):
            raise ToolRejected('Not enough virtual money in pocket or savings for this change.')
        if max(abs(state['pocket_cents']), state['savings_cents'], abs(state['pocket_cents'] + state['savings_cents'])) > MAX_CENTS:
            raise ToolRejected('Virtual balance is too large.')
        chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', {'interaction': event})
        mark_ledger_changed(chat)
        if action == 'reward' and actor == 'user' and not transfer_message_id(event):
            try:
                chat.user_notices.add(kind='wallet_reward', notice_id='wallet-' + event['id'])
            except (OSError, UserError) as exc:
                logging.getLogger(__name__).warning('Wallet saved but notice failed (%s)', type(exc).__name__)
                state['warning'] = '小票已保存，奖励通知未能同步。请勿重复记账。'
    publish_event(chat, event)
    return state


def reward_texts(chat, ids):
    """Resolve queued rewards from the current receipts, including edits and deletions."""
    with chat.store.mutex:
        return {'wallet-' + r['id']: interaction_activity(chat, r)['text']
                for r in snapshot(chat)['transactions']
                if r['action'] == 'reward' and 'wallet-' + r['id'] in ids}


def require_transfer_funds(chat, balance, amount):
    if balance >= amount:
        return
    event = {'kind': 'wallet_transfer_failed', 'actor': 'character', 'at': now(),
             'amount_cents': amount, 'available_cents': balance}
    chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', {'interaction': event})
    publish_event(chat, event)
    raise ToolRejected(f'余额不足 (insufficient pocket balance): ¥{Decimal(balance)/100:.2f}; requested ¥{Decimal(amount)/100:.2f}. No money was transferred.')


def check_transfer(chat, card):
    if card and card.get('type') == 'transfer' and card.get('recipient') == 'user':
        require_transfer_funds(chat, snapshot(chat)['pocket_cents'], int(Decimal(card['amount']) * 100))


def settle_transfer(chat, card, message_id, action):
    record_id = TRANSFER_PREFIX + message_id
    if action != 'receive':
        if any(event['id'] == record_id for event in _rows(chat)):
            raise ToolRejected('This transfer was already recorded. Receive it again to finish the receipt.')
        return
    incoming = card['recipient'] == 'character'
    update(chat, {'action': 'reward' if incoming else 'gift',
                  'amount_cents': int(Decimal(card['amount']) * 100),
                  'reason': card.get('note') or '聊天转账'},
           actor='user' if incoming else 'character', record_id=record_id)


def invoke(chat, args, record_id=None):
    offset = args.get('offset', 0) if isinstance(args, dict) else 0
    if type(offset) is not int or offset < 0:
        raise ToolRejected('Invalid wallet history offset.')
    result = update(chat, args, actor='character', record_id=record_id)
    history = result['transactions'][::-1]
    result.update(transactions=history[offset:offset+20], total=len(history),
                  next_offset=offset+20 if offset+20 < len(history) else None)
    return json.dumps(result, ensure_ascii=False), '成功', 'pocket'


def context_line(chat, events=None):
    state = snapshot(chat, _rows(chat, events))
    if not state['transactions']:
        return ''
    def money(cents):
        return f"{'-' if cents < 0 else ''}¥{abs(cents)//100}.{abs(cents)%100:02d}"
    return (f"Virtual wallet (not real money): pocket {money(state['pocket_cents'])}, "
            f"savings {money(state['savings_cents'])}. "
            "Open your self tool group and use pocket to see history or manage it.")
