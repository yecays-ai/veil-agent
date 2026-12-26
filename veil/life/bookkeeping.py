"""Role-local shared real ledger. Virtual allowance and API costs are separate."""
import hashlib
import json
import logging
import sqlite3
from contextlib import closing
from datetime import date, datetime
from uuid import uuid4

from veil.core.agent_types import ToolRejected, UserError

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
DEFAULT_PREFS = dict(bookName='我们的账本', homeHeadline='柴米油盐，外加一只蜘蛛',
                     monthStartDay=1, walletPrefs={m: {'monthlyBudget_cents': 0} for m in ('lan','peter')})
TABLES = ('accounts','categories','transactions')
TRANSFER_TYPES = {'allowance': 'expense', 'allowance_return': 'income'}
DEFAULT_ACCOUNT = dict(id='alipay', name='支付宝', kind='alipay', subtitle='聊天转账默认账户', accentColor='#537391', opening_cents=0)


def require(condition, message='Invalid bookkeeping data.'):
    if not condition:
        raise ToolRejected(message)


def cents(value, positive=False):
    require(type(value) is int and abs(value) <= 2**53-1 and (not positive or value > 0))
    return value


def string(value, length=240):
    require(isinstance(value, str) and len(value) <= length)
    return value


def dump(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def signed_amount(row):
    return row['amount_cents'] * (1 if row['type'] == 'income' else -1)


def get_state(db, wallet):
    rows = {table: [json.loads(r[0]) for r in db.execute(f'SELECT data FROM {table} ORDER BY id')] for table in TABLES}
    rows['prefs'] = json.loads(db.execute('SELECT data FROM prefs').fetchone()[0])
    rows['wallet'] = wallet
    accounts = {a['id']: a for a in rows['accounts']}
    alipay = accounts[DEFAULT_ACCOUNT['id']]
    # Project settled transfers once from their wallet receipts, before deriving account balances.
    for row in wallet['transactions']:
        if row['id'].startswith('transfer-') and row['action'] in ('reward','gift'):
            category = 'allowance' if row['action'] == 'reward' else 'allowance_return'
            stamp = datetime.fromisoformat(row['at']).astimezone()
            rows['transactions'].append({
                'id': 'wallet-transfer:' + row['id'], 'linkedReceiptId': row['id'],
                'title': row['reason'] or '零花钱转账', 'category': category,
                'memberId': 'lan', 'type': TRANSFER_TYPES[category], 'amount_cents': row['amount_cents'],
                'dateKey': stamp.date().isoformat(), 'timeLabel': stamp.strftime('%H:%M'),
                'note': '聊天转账 · 零花钱', 'accountId': alipay['id'], 'accountName': alipay['name'], 'isShared': False,
            })
    for a in accounts.values():
        a['balance_cents'] = a['opening_cents']
    for t in rows['transactions']:
        if a := accounts.get(t.get('accountId')):
            a['balance_cents'] += signed_amount(t)
    for a in accounts.values():
        cents(a['balance_cents'])
    cents(sum(a['balance_cents'] for a in accounts.values()))
    for kind in ('income','expense'):
        cents(sum(t['amount_cents'] for t in rows['transactions'] if t['type'] == kind))
    rows['transactions'].sort(key=lambda t: (t['dateKey'], t['timeLabel'], t['id']), reverse=True)
    return rows


def save(db, table, item):
    db.execute(f'INSERT INTO {table} VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
               (item['id'], dump(item)))


def validate_entity(table, data, state, *, importing=False):
    require(isinstance(data, dict))
    item = {'id': string(data.get('id') or uuid4().hex, 120)}
    require(not item['id'].startswith('wallet-transfer:'), 'Edit this receipt in the virtual wallet.')
    if table == 'accounts':
        item.update(name=string(data.get('name')), subtitle=string(data.get('subtitle', '')),
                    kind=string(data.get('kind', 'cash')), accentColor=string(data.get('accentColor', '#5B9A8E'), 60))
        require(item['name'].strip() and item['kind'] in ('bank','wechat','alipay','cash'))
        require(item['id'] != DEFAULT_ACCOUNT['id'] or item['kind'] == 'alipay', 'The default transfer account must be Alipay.')
        old = next((a for a in state['accounts'] if a['id'] == item['id']), None)
        if importing:
            item['opening_cents'] = cents(data.get('opening_cents'))
        elif old and 'balance_cents' not in data:
            item['opening_cents'] = old['opening_cents']
        else:
            delta = old['balance_cents'] - old['opening_cents'] if old else 0
            item['opening_cents'] = cents(cents(data.get('balance_cents')) - delta)
    elif table == 'categories':
        for key in ('label','type','iconId','barColor','tintBg'):
            item[key] = string(data.get(key, ''))
        require(item['label'].strip() and item['type'] in ('expense','income'))
        require(item['type'] == TRANSFER_TYPES.get(item['id'], item['type']), 'Cannot change the transfer category type.')
        require(not any(t.get('category') == item['id'] and t['type'] != item['type'] for t in state['transactions']),
                'Category type is in use.')
    else:
        for key in ('title','category','memberId','type','dateKey','timeLabel','note'):
            item[key] = string(data.get(key, ''))
        require(item['title'].strip() and item['memberId'] in ('lan','peter') and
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
            previous = next((t for t in state['transactions'] if t['id'] == item['id']),None)
            require(account is not None or importing,
                    'Unknown account.')
            if importing:
                item['accountName'] = string(data.get('accountName') or (account or {}).get('name',''))
                if account is None:
                    item['accountId'] = None
            elif previous and previous.get('accountId') == item['accountId']:
                item['accountName'] = previous.get('accountName') or (account or {}).get('name','')
            else:
                item['accountName'] = (account or {}).get('name','')
        else:
            item['accountName'] = string(data.get('accountName',''))
        matching = [c['id'] for c in state['categories'] if c['type'] == item['type']]
        require(item['category'] in matching,
                'Choose a matching category. Valid IDs: ' + ', '.join(matching))
    return item


def merge_prefs(existing, data):
    require(isinstance(data, dict) and not set(data) - set(DEFAULT_PREFS))
    result = {**existing}
    for key in ('bookName','homeHeadline'):
        if key in data:
            result[key] = string(data[key])
    if 'monthStartDay' in data:
        require(type(data['monthStartDay']) is int and 1 <= data['monthStartDay'] <= 28)
        result['monthStartDay'] = data['monthStartDay']
    if 'walletPrefs' in data:
        require(isinstance(data['walletPrefs'], dict) and not set(data['walletPrefs']) - {'lan','peter'})
        result['walletPrefs'] = {**existing['walletPrefs']}
        for member, fields in data['walletPrefs'].items():
            require(isinstance(fields,dict) and not set(fields) - {'monthlyBudget_cents','background'})
            p = {**result['walletPrefs'][member], **fields}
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
    restore = (not state['transactions'] and state['prefs'] == DEFAULT_PREFS
               and state['accounts'] == [{**DEFAULT_ACCOUNT, 'balance_cents': 0}]
               and state['categories'] == sorted(DEFAULT_CATEGORIES, key=lambda c: c['id']))
    result = {k: [dict(x) for x in state[k]] for k in TABLES}
    if restore:
        result['categories'] = [c for c in result['categories'] if c['id'] in TRANSFER_TYPES]
    calibration = None
    for table in TABLES:
        placeholders = {r['id'] for r in result[table]} if restore else set()
        for row in data[table]:
            require(isinstance(row, dict) and row.get('id'))
            item = validate_entity(table, row, result, importing=True)
            old = next((r for r in result[table] if r['id'] == item['id']), None)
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
                require({k: old[k] for k in item} == item, 'Import conflicts with existing entry.')
            else:
                if table == 'accounts':
                    item['balance_cents'] = item['opening_cents']
                result[table].append(item)
    if calibration is not None:
        account = next(a for a in result['accounts'] if a['id'] == DEFAULT_ACCOUNT['id'])
        imported = {t['id'] for t in data['transactions']}
        delta = sum(signed_amount(t) for t in result['transactions']
                    if t['id'] in imported and t.get('accountId') == account['id'])
        opening = cents(calibration - delta)
        require(restore or opening == account['opening_cents'], 'Import conflicts with existing entry.')
        account['opening_cents'] = opening
    result['prefs'] = merge_prefs(state['prefs'], data.get('prefs', {}))
    return result, restore


def execute(chat, body=None, *, actor='user', record_id=None):
    path = chat.store.root / chat.cfg.id / 'bookkeeping.sqlite3'
    path.parent.mkdir(parents=True, exist_ok=True)
    notice = None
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
        from veil.life.wallet import snapshot
        wallet = snapshot(chat)
        try:
            state = get_state(db, wallet)
        except ToolRejected as exc:
            raise UserError('Stored bookkeeping balances are invalid; keep the data folder intact.') from exc
        if body is None:
            return state
        require(isinstance(body,dict))
        action, data = body.get('action'), body.get('data', {})
        if actor != 'user':
            require(action in ('add_transaction','view'), 'Only the owner may edit bookkeeping settings or history.')
        if action == 'view':
            return state
        if 'expected' in body and action in ('save_account', 'delete_account', 'edit_transaction', 'delete_transaction'):
            require(isinstance(data, dict))
            table = 'accounts' if action.endswith('_account') else 'transactions'
            ident = body.get('id') if action.startswith('delete_') else data.get('id')
            current = next((row for row in state[table] if row['id'] == ident), None)
            expected = body['expected']
            # A rename preserves the opening balance even when new transactions have arrived.
            if action == 'save_account' and 'balance_cents' not in data and current and isinstance(expected, dict):
                expected = {**expected, 'balance_cents': current['balance_cents']}
            require(current == expected, '这条记录已变更，请重新打开后再操作。')
        if action in ('import_preview','import_commit'):
            merged, restore = import_data(data, state)
            token = hashlib.sha256(dump([state,data]).encode()).hexdigest()
            if action == 'import_preview':
                counts = {k: len({r['id'] for r in merged[k]} - {r['id'] for r in state[k]}) for k in TABLES}
                return dict(token=token, restore=restore, counts=counts)
            require(body.get('token') == token, 'Ledger changed. Preview import again.')
            if restore:
                db.execute('DELETE FROM categories')
            # A merge only appends rows. Never write back existing rows or wallet projections.
            for table in TABLES:
                start = 0 if restore else len(state[table])
                for item in merged[table][start:]:
                    save(db, table, {k: v for k, v in item.items() if k != 'balance_cents'})
            if restore:
                db.execute('UPDATE prefs SET data=?', (dump(merged['prefs']),))
        elif action == 'save_prefs':
            db.execute('UPDATE prefs SET data=?',(dump(merge_prefs(state['prefs'],data)),))
        elif action in ('add_transaction','edit_transaction','save_account','save_category'):
            table = {'save_category':'categories','save_account':'accounts'}.get(action,'transactions')
            require(isinstance(data,dict))
            if record_id:
                data={**data,'id':record_id}
            if action == 'add_transaction' and not data.get('accountId'):
                data = {**data, 'accountId': DEFAULT_ACCOUNT['id']}
            item=validate_entity(table,data,state)
            old=next((r for r in state[table] if r['id']==item['id']),None)
            if action == 'edit_transaction':
                require(old is not None, 'Transaction no longer exists.')
            if action == 'add_transaction' and old:
                require(old==item, 'Transaction ID already exists.')
            save(db,table,item)
            if table == 'transactions' and item != old:
                notice = item
        elif action in ('delete_transaction','delete_account','delete_category'):
            table = {'delete_transaction':'transactions','delete_account':'accounts','delete_category':'categories'}[action]
            ident=string(body.get('id'),120)
            require(not ident.startswith('wallet-transfer:'), 'Edit this receipt in the virtual wallet.')
            require(not (table == 'categories' and ident in TRANSFER_TYPES or table == 'accounts' and ident == DEFAULT_ACCOUNT['id']), 'This item is used by chat transfers.')
            if table == 'accounts':
                for t in state['transactions']:
                    if t.get('accountId') == ident:
                        save(db, 'transactions', {**t, 'accountId': None})
            elif table == 'categories':
                require(not any(t['category']==ident for t in state['transactions']), 'This item is used by transactions.')
            if table == 'transactions':
                notice = next((t for t in state['transactions'] if t['id'] == ident), None)
            db.execute(f'DELETE FROM {table} WHERE id=?',(ident,))
        else:
            raise ToolRejected('Unknown bookkeeping action.')
        result = get_state(db, wallet)
    if notice:
        from veil.chat.interactions import _append_event
        try:
            _append_event(chat, {'kind': 'bookkeeping', 'actor': actor, 'action': action,
                                 **{key: notice[key] for key in ('memberId', 'type', 'amount_cents', 'title')}})
        except Exception as exc:  # The ledger has already committed.
            logging.getLogger(__name__).warning('Bookkeeping saved but its notice failed (%s)', type(exc).__name__)
    return result


BOOKKEEPING_TOOL = {'type':'function','function':{
    'name':'ledger','description':'View the shared real ledger, complete filtered totals, account balances and current billing-cycle budgets, or record a real transaction for the user (memberId lan) or the current character (memberId peter) when the expense or income actually occurred and its amount is known. Never enter virtual allowance or API usage here; those have their own tools/accounting.',
    'parameters':{'type':'object','properties':{
        'action':{'type':'string','enum':['view','add_transaction']},
        'memberId':{'type':'string','enum':['lan','peter']},
        'month':{'type':'string','description':'Filter view by billing cycle YYYY-MM or current. Omit for all history.'},
        'offset':{'type':'integer','minimum':0},
        'data':{'type':'object','properties':{
            'title':{'type':'string'},'memberId':{'type':'string','enum':['lan','peter']},
            'type':{'type':'string','enum':['expense','income']},'category':{'type':'string'},
            'amount_cents':{'type':'integer'},'dateKey':{'type':'string'},'timeLabel':{'type':'string'},
            'note':{'type':'string'},'accountId':{'type':'string','description':'Actual payment account ID; defaults to Alipay if omitted.'},
            'isShared':{'type':'boolean'},
        },'required':['title','memberId','type','amount_cents','dateKey','timeLabel','category'],
        'additionalProperties':False},
    },'required':['action'],'additionalProperties':False}
}}


def invoke(chat, args, record_id):
    if isinstance(args, dict) and args.get('action') == 'add_transaction' and not record_id:
        record_id = uuid4().hex
    result = execute(chat, args, actor='character', record_id=record_id)
    result.pop('wallet')
    if args['action'] == 'add_transaction':
        receipt = next((row for row in result['transactions'] if row['id'] == record_id), None)
        if receipt is None:
            raise RuntimeError('Transaction receipt unavailable.')
        return dump({'transaction': receipt}), '成功', 'ledger'
    member, month, offset = args.get('memberId'), args.get('month'), args.get('offset', 0)
    require(member in (None, 'lan', 'peter') and type(offset) is int and offset >= 0)
    prefs = result.pop('prefs')
    start_day = prefs['monthStartDay']

    def period_key(key):
        year, month_number, day = map(int, key.split('-'))
        if day < start_day:
            year -= month_number == 1
            month_number = month_number - 1 or 12
        return f'{year:04d}-{month_number:02d}'

    current = period_key(date.today().isoformat())
    month = current if month == 'current' else month
    if month is not None:
        try:
            first = date.fromisoformat(month + '-01')
        except (TypeError, ValueError):
            raise ToolRejected('Use YYYY-MM or current for month.') from None
        require(first.isoformat()[:7] == month, 'Use YYYY-MM or current for month.')
    rows = [r for r in result['transactions'] if (not member or r['memberId'] == member)
            and (not month or period_key(r['dateKey']) == month)]
    income = sum(r['amount_cents'] for r in rows if r['type'] == 'income')
    expense = sum(r['amount_cents'] for r in rows if r['type'] == 'expense')
    budgets = {}
    for who in (member,) if member else ('lan', 'peter'):
        budget = prefs['walletPrefs'][who]['monthlyBudget_cents'] if month == current else 0
        budgets[who] = {'budget_cents': budget or None,
                        'remaining_cents': budget - sum(r['amount_cents'] for r in rows if r['type'] == 'expense' and r['memberId'] == who) if budget else None}
    result['summary'] = {'memberId': member, 'month': month or None, 'current_month': current, 'month_start_day': start_day,
                         'income_cents': income, 'expense_cents': expense, 'net_cents': income-expense,
                         'real_accounts_total_balance_cents': sum(a['balance_cents'] for a in result['accounts']),
                         'current_month_budgets': budgets}
    result['transactions'] = rows[offset:offset+20]
    result['total'] = len(rows)
    result['next_offset'] = offset+20 if offset+20 < len(rows) else None
    return dump(result), '成功', 'ledger'
