"""Virtual allowance only. A single role-local interaction journal is the receipt and ledger."""
import json
import uuid

from veil.chat.interactions import PROCESSING_LOG, publish_event, read_interactions
from veil.core.agent_types import UserError, now

WALLET_TOOL = {'type': 'function', 'function': {
    'name': 'wallet',
    'description': 'View your virtual allowance or move it between pocket and savings, set a savings goal, record a virtual expense, gift or IOU. Pocket balance can go negative. No real money. Only the owner can reward or fine.',
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['view', 'save', 'withdraw', 'goal', 'gift', 'expense', 'owe', 'owed']},
        'amount_cents': {'type': 'integer', 'description': 'Positive amount in cents (100 = 1 yuan).'},
        'reason': {'type': 'string', 'maxLength': 240, 'description': 'Reason, or the goal name.'},
        'offset': {'type': 'integer', 'minimum': 0, 'description': 'View older receipts, starting with the newest 20.'},
    }, 'required': ['action'], 'additionalProperties': False},
}}

OWNER_ACTIONS = {'reward', 'fine'}
SHARED_ACTIONS = {'save', 'withdraw', 'goal', 'gift', 'expense', 'owe', 'owed'}
MAX_CENTS = 2**53 - 1


def _apply(state, event):
    action, amount = event['action'], event['amount_cents']
    pocket, savings = {
        'reward': (amount, 0), 'fine': (-amount, 0), 'save': (-amount, amount),
        'withdraw': (amount, -amount), 'gift': (-amount, 0), 'expense': (-amount, 0),
    }.get(action, (0, 0))
    state['pocket_cents'] += pocket
    state['savings_cents'] += savings
    if action == 'goal':
        state['goal'] = {'amount_cents': amount, 'name': event['reason']}
    if action in ('owe', 'owed'):
        state['iou_cents'] += amount if action == 'owed' else -amount


def snapshot(chat, events=None):
    state = {'pocket_cents': 0, 'savings_cents': 0, 'iou_cents': 0, 'goal': None, 'transactions': []}
    for event in (read_interactions(chat) if events is None else events):
        if event['kind'] == 'wallet':
            _apply(state, event)
            state['transactions'].append(event)
    return state


def update(chat, args, *, actor, record_id=None):
    if not isinstance(args, dict):
        raise UserError('Invalid wallet request.')
    action = args.get('action')
    if action == 'view':
        return snapshot(chat)
    if not isinstance(action, str) or action not in SHARED_ACTIONS | (OWNER_ACTIONS if actor == 'user' else set()):
        raise UserError('Wallet action is unavailable. Only the owner can reward or fine.')
    amount, reason = args.get('amount_cents'), args.get('reason')
    reason = reason.strip() if isinstance(reason, str) else ''
    if type(amount) is not int or not 0 < amount <= MAX_CENTS or not 0 < len(reason) <= 240:
        raise UserError('Enter a positive amount in whole cents and a reason.')
    event = {'kind': 'wallet', 'actor': actor, 'action': action,
             'amount_cents': amount, 'reason': reason, 'id': record_id or uuid.uuid4().hex}
    with chat.store.mutex:
        state = snapshot(chat)
        if record_id and (previous := next((row for row in state['transactions'] if row['id'] == record_id), None)):
            if any(previous[k] != event[k] for k in ('actor', 'action', 'amount_cents', 'reason')):
                raise UserError('This wallet request ID was already used.')
            return state
        _apply(state, event)
        if state['savings_cents'] < 0 or (action == 'save' and state['pocket_cents'] < 0):
            raise UserError('Not enough virtual money to move into or out of savings.')
        if max(abs(state['pocket_cents']), state['savings_cents'], abs(state['iou_cents']), abs(state['pocket_cents'] + state['savings_cents'])) > MAX_CENTS:
            raise UserError('Virtual balance is too large.')
        event['at'] = now()
        chat.store.append(f'{chat.cfg.id}/{PROCESSING_LOG}', {'interaction': event})
        state['transactions'].append(event)
    publish_event(chat, event)
    return state


def invoke(chat, args, record_id=None):
    offset = args.get('offset', 0) if isinstance(args, dict) else 0
    if type(offset) is not int or offset < 0:
        raise UserError('Invalid wallet history offset.')
    result = update(chat, args, actor='character', record_id=record_id)
    history = result['transactions'][::-1]
    result.update(transactions=history[offset:offset+20], total=len(history),
                  next_offset=offset+20 if offset+20 < len(history) else None)
    return json.dumps(result, ensure_ascii=False), '成功', 'wallet'


def context_line(chat, events=None):
    state = snapshot(chat, events)
    if not state['transactions']:
        return ''
    def money(cents):
        return f"{'-' if cents < 0 else ''}¥{abs(cents)//100}.{abs(cents)%100:02d}"
    return (f"Virtual wallet (not real money): pocket {money(state['pocket_cents'])}, "
            f"savings {money(state['savings_cents'])}, net IOU {money(state['iou_cents'])}. "
            "Open your self tool group and use wallet to see history or manage it.")
