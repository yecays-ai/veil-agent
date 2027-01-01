"""Role-local shared real ledger. Virtual allowance and API costs are separate."""
import hashlib
import json
import logging
import sqlite3
from calendar import monthrange
from collections import Counter
from contextlib import closing
from datetime import date, datetime
from heapq import nlargest
from uuid import uuid4

from veil.core.agent_types import MEMBER_IDS, MEMBER_ROLES, ToolRejected, UserError
from veil.core.facts import stable_hash
from veil.life.wallet import mark_ledger_changed, snapshot

DEFAULT_CATEGORIES = [
    dict(id=i, label=l, type=t, iconId=icon, barColor=color, tintBg=f'bg-[{bg}]')
    for i, l, t, icon, color, bg in [
        ('takeout','餐饮外卖','expense','bowl','#5B9A8E','#FAF0EC'),
        ('daily','日常开销','expense','tote','#5B7FA3','#F5EFE6'),
        ('entertainment','休闲约会','expense','ticket','#C8645E','#FAEEEE'),
        ('transport','交通出行','expense','metro','#C49A62','#EEF3F7'),
        ('api_ai','Api/ai','expense','gem','#95779E','#F6EEF2'),
        ('allowance','零花钱','expense','gift','#C8645E','#FAEEEE'),
        ('allowance_return','零花钱返还','income','gift','#4E8A74','#EDF5F0'),
        ('photo_income','摄影稿费','income','camera','#4E8A74','#EDF5F0'),
        ('side_income','约稿副业','income','pen','#C96F53','#FAF1E9'),
    ]
]
DEFAULT_PREFS = dict(bookName='我们的账本', homeHeadline='一起记下生活',
                     monthStartDay=1, allowComments=True, walletPrefs={m: {'monthlyBudget_cents': 0} for m in MEMBER_ROLES})
TABLES = ('accounts','categories','transactions')
ACTION_TABLE = {
    'save_account': 'accounts', 'delete_account': 'accounts',
    'save_category': 'categories', 'delete_category': 'categories',
    'add_transaction': 'transactions', 'edit_transaction': 'transactions', 'delete_transaction': 'transactions',
}
TRANSFER_TYPES = {'allowance': 'expense', 'allowance_return': 'income'}
DEFAULT_ACCOUNT = dict(id='alipay', name='支付宝', kind='alipay', subtitle='聊天转账默认账户', accentColor='#537391', opening_cents=0)


def require(condition, message='Invalid bookkeeping data.'):
    if not condition:
        raise ToolRejected(message)


def cents(value, positive=False):
    require(type(value) is int and abs(value) <= 2**53-1 and (not positive or value > 0))
    return value


def string(value, length=None):
    require(isinstance(value, str) and (length is None or len(value) <= length))
    return value


def dump(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def signed_amount(row):
    return row['amount_cents'] * (1 if row['type'] == 'income' else -1)


def transaction_order(row):
    return row['dateKey'], row['timeLabel'], row['id']


def get_state(db, wallet):
    rows = {}
    for table in TABLES:
        order = '' if table == 'transactions' else ' ORDER BY id'
        rows[table] = [json.loads(data) for data, in db.execute(f'SELECT data FROM {table}' + order)]
    rows['prefs'] = json.loads(db.execute('SELECT data FROM prefs').fetchone()[0])
    rows['prefs'].setdefault('allowComments', True)
    rows['wallet'] = wallet
    alipay = next(a for a in rows['accounts'] if a['id'] == DEFAULT_ACCOUNT['id'])
    # Project settled transfers once from their wallet receipts, before deriving account balances.
    for row in wallet['transactions']:
        if row.get('is_transfer'):
            category = 'allowance' if row['action'] == 'reward' else 'allowance_return'
            stamp = datetime.fromisoformat(row['at']).astimezone()
            rows['transactions'].append({
                'id': 'wallet-transfer:' + row['id'], 'linkedReceiptId': row['id'],
                'title': row['reason'] or '零花钱转账', 'category': category,
                'memberId': MEMBER_IDS['user'], 'type': TRANSFER_TYPES[category], 'amount_cents': row['amount_cents'],
                'dateKey': stamp.date().isoformat(), 'timeLabel': stamp.strftime('%H:%M'),
                'note': '聊天转账 · 零花钱', 'accountId': alipay['id'], 'accountName': alipay['name'], 'isShared': False,
            })
    recalculate_balances(rows)
    return rows


def recalculate_balances(rows):
    accounts = {a['id']: a for a in rows['accounts']}
    for a in accounts.values():
        a['balance_cents'] = a['opening_cents']
    totals = Counter()
    for t in rows['transactions']:
        totals[t['type']] += t['amount_cents']
        if a := accounts.get(t.get('accountId')):
            a['balance_cents'] += signed_amount(t)
    cents(sum(cents(a['balance_cents']) for a in accounts.values()))
    cents(totals['income'])
    cents(totals['expense'])


def save(db, table, item):
    db.execute(f'INSERT INTO {table} VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
               (item['id'], dump(item)))


def validate_entity(table, data, state, current, *, importing=False):
    item = {'id': string(data.get('id') or uuid4().hex, 120)}
    require(not item['id'].startswith('wallet-transfer:'), 'Edit this receipt in the virtual wallet.')
    if table == 'accounts':
        item.update(name=string(data.get('name')), subtitle=string(data.get('subtitle', '')),
                    kind=string(data.get('kind', 'cash')), accentColor=string(data.get('accentColor', '#5B9A8E'), 60))
        require(item['name'].strip() and item['kind'] in ('bank','wechat','alipay','cash'))
        require(item['id'] != DEFAULT_ACCOUNT['id'] or item['kind'] == 'alipay', 'The default transfer account must be Alipay.')
        if importing:
            item['opening_cents'] = cents(data.get('opening_cents'))
        elif current and 'balance_cents' not in data:
            item['opening_cents'] = current['opening_cents']
        else:
            delta = current['balance_cents'] - current['opening_cents'] if current else 0
            item['opening_cents'] = cents(cents(data.get('balance_cents')) - delta)
    elif table == 'categories':
        for key in ('label','type','iconId','barColor','tintBg'):
            item[key] = string(data.get(key, ''))
        require(item['label'].strip() and item['type'] in ('expense','income'))
        require(item['type'] == TRANSFER_TYPES.get(item['id'], item['type']), 'Cannot change the transfer category type.')
        require(not any(t.get('category') == item['id'] and t['type'] != item['type'] for t in state['transactions']),
                'Category type is in use.')
    else:
        # Removing a comment is independent of whether the original account still exists.
        if not importing and current and current.get('comment') and data == {**current, 'comment': ''}:
            return {k: v for k, v in current.items() if k != 'comment'}
        for key in ('title','category','memberId','type','dateKey','timeLabel','note'):
            item[key] = string(data.get(key, ''))
        require(item['title'].strip() and isinstance(item['memberId'], str) and item['memberId'] in MEMBER_ROLES and
                item['type'] in ('expense','income'))
        try:
            day = date.fromisoformat(item['dateKey'])
            clock = datetime.strptime(item['timeLabel'], '%H:%M')
        except ValueError:
            raise ToolRejected('Use a valid dateKey (YYYY-MM-DD) and timeLabel (HH:MM).') from None
        require(day.isoformat() == item['dateKey'] and clock.strftime('%H:%M') == item['timeLabel'],
                'Use dateKey YYYY-MM-DD and timeLabel HH:MM.')
        item['amount_cents'] = cents(data.get('amount_cents'), positive=True)
        require(type(data.get('isShared', False)) is bool)
        item['isShared'] = data.get('isShared', False)
        item['accountId'] = data.get('accountId') or None
        require(importing or item['accountId'], 'Choose an account.')
        if item['accountId']:
            string(item['accountId'],120)
            account = next((a for a in state['accounts'] if a['id'] == item['accountId']),None)
            require(account is not None or importing, 'Unknown account.')
            if importing:
                item['accountName'] = string(data.get('accountName') or (account or {}).get('name',''))
                if account is None:
                    item['accountId'] = None
            elif current and current.get('accountId') == item['accountId']:
                item['accountName'] = current.get('accountName') or account['name']
            else:
                item['accountName'] = account['name']
        else:
            item['accountName'] = string(data.get('accountName',''))
        comment = (data if importing else current or {}).get('comment')
        if comment is not None and (importing or data.get('comment') != ''):
            item['comment'] = string(comment)
        matching = [c['id'] for c in state['categories'] if c['type'] == item['type']]
        require(item['category'] in matching,
                'Choose a matching category. Valid IDs: ' + ', '.join(matching))
    return item


def merge_prefs(existing, data, *, expected):
    require(isinstance(data, dict) and not set(data) - set(DEFAULT_PREFS))
    result = {**existing}
    for key in ('bookName','homeHeadline'):
        if key in data:
            result[key] = string(data[key])
    if 'allowComments' in data:
        require(type(data['allowComments']) is bool)
        result['allowComments'] = data['allowComments']
    if 'monthStartDay' in data:
        require(type(data['monthStartDay']) is int and 1 <= data['monthStartDay'] <= 31)
        result['monthStartDay'] = data['monthStartDay']
    if 'walletPrefs' in data:
        require(isinstance(data['walletPrefs'], dict) and not set(data['walletPrefs']) - MEMBER_ROLES.keys())
        result['walletPrefs'] = {**existing['walletPrefs']}
        for member, fields in data['walletPrefs'].items():
            require(isinstance(fields,dict) and not set(fields) - {'monthlyBudget_cents','background'})
            previous = existing['walletPrefs'][member]
            if 'monthlyBudget_cents' in fields and expected is not None:
                require(type(expected.get(member)) is int and expected[member] == previous['monthlyBudget_cents'],
                        '本月预算已变更，请重新打开后再操作。')
            p = {**previous, **fields}
            require(cents(p['monthlyBudget_cents']) >= 0)
            if 'background' in p:
                bg = p['background']
                require(isinstance(bg,dict) and isinstance(bg.get('id'),str) and len(dump(bg)) <= 2_000_000)
                if 'imageUrl' in bg:
                    require(isinstance(bg['imageUrl'], str) and bg['imageUrl'].startswith(
                        ('data:image/jpeg;base64,','data:image/png;base64,','data:image/webp;base64,')))
                else:
                    require(set(bg) == {'id'})
            result['walletPrefs'][member] = p
    return result


def import_data(data, state):
    require(isinstance(data, dict) and all(isinstance(data.get(k), list) for k in TABLES))
    # Only a pristine ledger has placeholders that a backup may replace.
    restore = (not state['transactions'] and state['prefs'] in (DEFAULT_PREFS, {**DEFAULT_PREFS, 'homeHeadline': '柴米油盐，外加一只蜘蛛'})
               and state['accounts'] == [{**DEFAULT_ACCOUNT, 'balance_cents': 0}]
               and state['categories'] == sorted(DEFAULT_CATEGORIES, key=lambda c: c['id']))
    result = {k: [dict(x) for x in state[k]] for k in TABLES}
    if restore:
        result['categories'] = [c for c in result['categories'] if c['id'] in TRANSFER_TYPES]
    calibration = None
    for table in TABLES:
        by_id = {r['id']: r for r in result[table]}
        placeholders = set(by_id) if restore else set()
        for row in data[table]:
            require(isinstance(row, dict) and row.get('id'))
            item = validate_entity(table, row, result, None, importing=True)
            old = by_id.get(item['id'])
            if item['id'] in placeholders:
                placeholders.remove(item['id'])
                old.update(item)
                if table == 'accounts' and 'balance_cents' in row:
                    calibration = cents(row['balance_cents'])
            elif old:
                # A fresh restore folds excluded chat transfers into Alipay's opening balance.
                if (not restore and table == 'accounts' and item['id'] == DEFAULT_ACCOUNT['id']
                        and item['opening_cents'] != old['opening_cents'] and data.get('linkedAllowance')):
                    calibration = cents(row.get('balance_cents'))
                    item['opening_cents'] = old['opening_cents']
                require(all(old.get(k) == value for k, value in item.items()), 'Import conflicts with existing entry.')
            else:
                if table == 'accounts':
                    item['balance_cents'] = item['opening_cents']
                result[table].append(item)
                by_id[item['id']] = item
    if calibration is not None:
        account = next(a for a in result['accounts'] if a['id'] == DEFAULT_ACCOUNT['id'])
        imported = {t['id'] for t in data['transactions']}
        delta = sum(signed_amount(t) for t in result['transactions']
                    if t['id'] in imported and t.get('accountId') == account['id'])
        opening = cents(calibration - delta)
        require(restore or opening == account['opening_cents'], 'Import conflicts with existing entry.')
        account['opening_cents'] = opening
    result['prefs'] = merge_prefs(state['prefs'], data.get('prefs', {}), expected=None)
    return result, restore


def linked_transaction(chat, key):
    path = chat.store.root / chat.cfg.id / 'bookkeeping.sqlite3'
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        row = db.execute('SELECT data FROM transactions WHERE id=?', (key,)).fetchone()
        if row:
            tx = json.loads(row[0])
            return {'title': tx['title'], 'date': tx['dateKey'], 'commented': bool(tx.get('comment'))}


def execute(chat, body=None, *, actor='user', record_id=None):
    path = chat.store.root / chat.cfg.id / 'bookkeeping.sqlite3'
    path.parent.mkdir(parents=True, exist_ok=True)
    notice = None

    def receipt(rows):
        if actor == 'user':
            rows['transactions'].sort(key=transaction_order, reverse=True)
            rows['ledger_revision'] = getattr(chat, 'ledger_revision', 0)
        return rows

    with chat.store.mutex, closing(sqlite3.connect(path)) as db, db:
        for table in TABLES:
            db.execute(f'CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS prefs (data TEXT NOT NULL)')
        if not db.execute('SELECT 1 FROM prefs').fetchone():
            db.execute('INSERT INTO prefs VALUES (?)', (dump(DEFAULT_PREFS),))
            for category in DEFAULT_CATEGORIES:
                save(db,'categories', category)
        if not db.execute('SELECT 1 FROM accounts WHERE id=?', (DEFAULT_ACCOUNT['id'],)).fetchone():
            save(db, 'accounts', DEFAULT_ACCOUNT)
        wallet = snapshot(chat)
        require(body is None or isinstance(body, dict))
        action = body.get('action') if body is not None else 'view'
        require(isinstance(action, str))
        try:
            state = get_state(db, wallet)
        except ToolRejected as exc:
            raise UserError('Stored bookkeeping balances are invalid; keep the data folder intact.') from exc
        data = body.get('data', {}) if body else {}
        if actor != 'user':
            require(action in ('add_transaction','view','comment'), 'Only the owner may edit bookkeeping settings or history.')
        if action == 'view':
            return receipt(state)
        if action == 'comment':
            require(actor == 'character' and state['prefs']['allowComments'], 'Ledger comments are off.')
            ident = string(body.get('id'), 120)
            item = next((t for t in state['transactions'] if t['id'] == ident), None)
            require(item and not item.get('linkedReceiptId'), 'Choose an existing real transaction.')
            require(not item.get('comment'), 'Already commented.')
            require(chat.turn.ledger_seen.get(ident) == stable_hash(item),
                    'Read this transaction with ledger(view, id) first. It may have changed.')
            text = string(body.get('comment')).strip()
            require(text, 'Give a non-empty comment.')
            item['comment'] = text
            save(db, 'transactions', item)
        elif action in ('import_preview','import_commit'):
            state['transactions'].sort(key=transaction_order, reverse=True)
            merged, restore = import_data(data, state)
            token = hashlib.sha256(dump([state,data]).encode()).hexdigest()
            if action == 'import_preview':
                counts = {k: len({r['id'] for r in merged[k]} - {r['id'] for r in state[k]}) for k in TABLES}
                return dict(token=token, restore=restore, counts=counts)
            require(body.get('token') == token, 'Ledger changed. Preview import again.')
            if not restore and all(len(merged[k]) == len(state[k]) for k in TABLES):
                return receipt(state)
            if restore:
                db.execute('DELETE FROM categories')
            # A merge only appends rows. Never write back existing rows or wallet projections.
            for table in TABLES:
                start = 0 if restore else len(state[table])
                for item in merged[table][start:]:
                    save(db, table, {k: v for k, v in item.items() if k != 'balance_cents'})
            if restore:
                db.execute('UPDATE prefs SET data=?', (dump(merged['prefs']),))
            state = get_state(db, wallet)
        elif action == 'save_prefs':
            expected = body.get('expected', {})
            require(isinstance(expected, dict))
            prefs = merge_prefs(state['prefs'], data, expected=expected)
            if prefs == state['prefs']:
                return receipt(state)
            db.execute('UPDATE prefs SET data=?', (dump(prefs),))
            state['prefs'] = prefs
        else:
            table = ACTION_TABLE.get(action)
            require(table is not None, 'Unknown bookkeeping action.')
            require(isinstance(data, dict))
            deleting = action.startswith('delete_')
            if record_id:
                data = {**data, 'id': record_id}
            ident = string(body.get('id'), 120) if deleting else data.get('id')
            current = next((row for row in state[table] if row['id'] == ident), None)
            if 'expected' in body:
                expected = body['expected']
                # An account rename keeps the current balance even after new transactions.
                if action == 'save_account' and 'balance_cents' not in data and current and isinstance(expected, dict):
                    expected = {**expected, 'balance_cents': current['balance_cents']}
                require(current == expected, '这条记录已变更，请重新打开后再操作。')

            if deleting:
                require(not ident.startswith('wallet-transfer:'), 'Edit this receipt in the virtual wallet.')
                if current is None:
                    return receipt(state)
                if table == 'accounts':
                    require(ident != DEFAULT_ACCOUNT['id'], 'This item is used by chat transfers.')
                    for tx in state['transactions']:
                        if tx.get('accountId') == ident:
                            tx['accountId'] = None
                            save(db, 'transactions', tx)
                elif table == 'categories':
                    require(ident not in TRANSFER_TYPES, 'This item is used by chat transfers.')
                    require(not any(t['category'] == ident for t in state['transactions']), 'This item is used by transactions.')
                db.execute(f'DELETE FROM {table} WHERE id=?', (ident,))
            else:
                if action == 'add_transaction' and not data.get('accountId'):
                    data = {**data, 'accountId': DEFAULT_ACCOUNT['id']}
                item = validate_entity(table, data, state, current)
                if action == 'edit_transaction':
                    require(current is not None, 'Transaction no longer exists.')
                if item == current:
                    return receipt(state)
                if action == 'add_transaction':
                    require(current is None, 'Transaction ID already exists.')
                save(db, table, item)
            if table == 'transactions':
                notice = current if deleting else item
            if current is not None:
                state[table].remove(current)
            if not deleting:
                state[table].append(item)
            if table != 'transactions':
                state[table].sort(key=lambda row: row['id'])
            recalculate_balances(state)
        db.commit()
        mark_ledger_changed(chat)
        result = receipt(state)
    if notice:
        from veil.interaction import _append_event
        try:
            _append_event(chat, {'kind': 'bookkeeping', 'actor': actor, 'action': action, 'transaction_id': notice['id'],
                                 **{key: notice[key] for key in ('memberId', 'type', 'amount_cents', 'title')}})
        except Exception as exc:  # The ledger has already committed.
            logging.getLogger(__name__).warning('Bookkeeping saved but its notice failed (%s)', type(exc).__name__)
            result['warning'] = '账本已保存，聊天动态未能同步。请勿重复记账。'
    return result


TRANSACTION_FIELDS = ['title','memberId','type','amount_cents','dateKey','timeLabel','category']
BOOKKEEPING_TOOL = {'type':'function','function':{
    'name':'ledger','description':'Shared ledger. View or comment once by id. Filters affect history/totals, not current budgets. Known real amounts only. No virtual allowance or API fees.',
    'parameters':{'type':'object','properties':{
        'action':{'type':'string','enum':['view','add_transaction','comment']},
        'memberId':{'type':'string','enum':list(MEMBER_IDS)},
        'id':{'type':'string','maxLength':120}, 'comment':{'type':'string'},
        'month':{'type':'string','description':'YYYY-MM or current.'},
        'offset':{'type':'integer','minimum':0},
        'data':{'type':'object','description':'Required for add_transaction.','properties':{
            'title':{'type':'string'},'memberId':{'type':'string','enum':list(MEMBER_IDS)},
            'type':{'type':'string','enum':['expense','income']},'category':{'type':'string'},
            'amount_cents':{'type':'integer'},'dateKey':{'type':'string'},'timeLabel':{'type':'string'},
            'note':{'type':'string'},'accountId':{'type':'string','description':'Default Alipay.'},
            'isShared':{'type':'boolean'},
        },'required':TRANSACTION_FIELDS,
        'additionalProperties':False},
    },'required':['action'],'additionalProperties':False}
}}


def period_start(year, month, start_day):
    return date(year, month, min(start_day, monthrange(year, month)[1]))


def period_key(key, start_day):
    day = date.fromisoformat(key)
    if day >= period_start(day.year, day.month, start_day):
        return key[:7]
    return f'{day.year - (day.month == 1):04d}-{day.month - 1 or 12:02d}'


def period_keys(state):
    start, today = state['prefs']['monthStartDay'], date.today()
    current = period_key(today.isoformat(), start)
    year, month = map(int, current.split('-'))
    begin = period_start(year, month, start)
    end = period_start(year + (month == 12), month % 12 + 1, start)
    dates = {row['dateKey'] for row in state['transactions']}
    return {'current': current, 'start': begin.isoformat(), 'end': end.isoformat(), 'daysLeft': (end - today).days,
            **{key: period_key(key, start) for key in dates}}


def invoke(chat, args, record_id):
    if isinstance(args, dict):
        args = dict(args)
        if isinstance(args.get('data'), dict):
            args['data'] = dict(args['data'])
        for item in (args, args.get('data')):
            if isinstance(item, dict) and isinstance(member := item.get('memberId'), str):
                item['memberId'] = MEMBER_IDS.get(member, member)

    def model_row(row):
        return {**row, 'memberId': MEMBER_ROLES[row['memberId']]}

    if isinstance(args, dict) and args.get('action') == 'add_transaction':
        data = args.get('data')
        require(isinstance(data, dict), 'add_transaction requires a data object.')
        missing = [key for key in TRANSACTION_FIELDS if key not in data]
        if missing:
            raise ToolRejected('Missing fields in data: ' + ', '.join(missing))
        record_id = record_id or uuid4().hex
    result = execute(chat, args, actor='character', record_id=record_id)
    result.pop('wallet')
    if args['action'] == 'comment' or (args['action'] == 'view' and 'id' in args):
        tx = next((t for t in result['transactions'] if t['id'] == args['id']), None)
        require(tx, 'Transaction no longer exists.')
        chat.turn.ledger_seen[tx['id']] = stable_hash(tx)
        return dump({'transaction': model_row(tx)}), '成功', 'ledger'
    if args['action'] == 'add_transaction':
        receipt = next((row for row in result['transactions'] if row['id'] == record_id), None)
        if receipt is None:
            raise RuntimeError('Transaction receipt unavailable.')
        chat.turn.ledger_seen[record_id] = stable_hash(receipt)
        response = {'transaction': model_row(receipt)}
        if 'warning' in result:
            response['warning'] = result['warning']
        return dump(response), '成功', 'ledger'
    member, month, offset = args.get('memberId'), args.get('month'), args.get('offset', 0)
    require((member is None or isinstance(member, str) and member in MEMBER_ROLES) and type(offset) is int and offset >= 0)
    prefs = result.pop('prefs')
    result['allowComments'] = prefs['allowComments']
    start_day = prefs['monthStartDay']

    current = period_key(date.today().isoformat(), start_day)
    month = current if month == 'current' else month
    if month is not None:
        try:
            first = date.fromisoformat(month + '-01')
        except (TypeError, ValueError):
            raise ToolRejected('Use YYYY-MM or current for month.') from None
        require(first.isoformat()[:7] == month, 'Use YYYY-MM or current for month.')
    matches = []
    current_spent = Counter()
    income = expense = 0
    for row in result['transactions']:
        if member and row['memberId'] != member:
            continue
        row_month = period_key(row['dateKey'], start_day)
        if row_month == current and row['type'] == 'expense':
            current_spent[row['memberId']] += row['amount_cents']
        if month and row_month != month:
            continue
        matches.append(row)
        if row['type'] == 'income':
            income += row['amount_cents']
        elif row['type'] == 'expense':
            expense += row['amount_cents']
    budgets = {}
    for who in (member,) if member else MEMBER_ROLES:
        budget = prefs['walletPrefs'][who]['monthlyBudget_cents']
        budgets[MEMBER_ROLES[who]] = {'budget_cents': budget or None, 'remaining_cents': budget - current_spent[who] if budget else None}
    result['summary'] = {'memberId': MEMBER_ROLES.get(member), 'month': month or None, 'current_month': current, 'month_start_day': start_day,
                         'income_cents': income, 'expense_cents': expense, 'net_cents': income-expense,
                         'real_accounts_total_balance_cents': sum(a['balance_cents'] for a in result['accounts']),
                         'current_month_budgets': budgets}
    result['transactions'] = nlargest(offset + 20, matches, key=transaction_order)[offset:]
    chat.turn.ledger_seen.update((tx['id'], stable_hash(tx)) for tx in result['transactions'])
    result['transactions'] = [model_row(tx) for tx in result['transactions']]
    result['total'] = total = len(matches)
    result['next_offset'] = offset + 20 if offset + 20 < total else None
    return dump(result), '成功', 'ledger'
