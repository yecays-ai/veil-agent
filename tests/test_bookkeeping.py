"""The shared ledger through the authenticated HTTP and registered tool surfaces."""
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from tests import test_web as web
from tests.chat_fixture import _call, _model_script, _text_message, _tool_message
from veil.chat.tool_dispatch import _execute_tool_call
from veil.chat.tool_schemas import tool_schemas
from veil.core.veil_agent import Budget, Chat


class BookkeepingTests(unittest.TestCase):
    def setUp(self):
        self.fixture = web.WebTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        f.hub.chat = Chat(replace(f.cfg,tools={"enabled":True,"max_steps":3}), f.store, Budget(f.store), f.model, output=f.hub.output)
        f.hub.ready = True

    def api(self, action=None, data=None, status=200, **kwargs):
        code, result = self.fixture.call('/api/bookkeeping', None if action is None else
                                        dict(action=action, data=data or {}, **kwargs))
        self.assertEqual(code, status, result)
        return result

    def tool(self, name, args, call_id=None, *, autonomy=False):
        chat = self.fixture.hub.chat
        call = _call(name, args, call_id or name)
        return _execute_tool_call(chat, call, 'request', call.id, autonomy, offered=tool_schemas(chat, full=True))

    def test_add_transaction_names_missing_fields_without_writing(self):
        for fields, missing in [({}, 'data'), ({'data': {'title': 'Tea'}}, 'amount_cents')]:
            result = self.tool('ledger', dict(action='add_transaction', **fields))
            self.assertEqual(result.state, '被拒绝')
            self.assertIn(missing, result.result)
        self.assertEqual(self.api()['transactions'], [])

    def test_autonomous_comment_is_separate_from_money_and_owner_note(self):
        tx = dict(title='Tea', category='daily', type='expense', amount_cents=900, memberId='lan',
                  dateKey='2026-12-24', timeLabel='12:00', note='my note')
        before = self.api('add_transaction', tx)
        view = json.loads(self.tool('ledger', {'action': 'view'}, 'read', autonomy=True).result)
        key = view['transactions'][0]['id']
        args = dict(action='comment', id=key, comment='How was it?')
        receipt = self.tool('ledger', args, 'write', autonomy=True)
        row = self.api()['transactions'][0]
        self.assertEqual(json.loads(receipt.result)['transaction'], {**row, 'memberId': 'user'})
        self.assertEqual((row['comment'], row['note']), ('How was it?', 'my note'))
        self.assertEqual(before['accounts'], self.api()['accounts'])
        self.assertEqual(self.tool('ledger', args, 'again').state, '被拒绝')
        self.api('edit_transaction', before['transactions'][0], expected=before['transactions'][0], status=400)
        edited = self.api('edit_transaction', dict(row, note='edited'), expected=row)['transactions'][0]
        self.assertEqual(edited['comment'], row['comment'])
        self.api('edit_transaction', dict(edited, comment=''), expected=edited)
        self.assertNotIn('comment', json.loads(self.tool('ledger', dict(action='view', id=key), 'verify').result)['transaction'])
        self.api('save_prefs', {'allowComments': False})
        self.assertEqual(self.tool('ledger', args, 'disabled', autonomy=True).state, '被拒绝')

    def test_remove_comment_after_account_deletion_preserves_the_original_bill(self):
        self.api('save_account', dict(id='cash', name='Cash', kind='cash', balance_cents=3000))
        self.api('add_transaction', dict(title='Lunch', category='daily', type='expense', amount_cents=900,
                 memberId='lan', accountId='cash', dateKey='2026-12-30', timeLabel='12:00', note='keep me'))
        before = self.api('delete_account', id='cash')
        tx = json.loads(self.tool('ledger', {'action': 'view'}, 'read', autonomy=True).result)['transactions'][0]
        args = dict(action='comment', id=tx['id'], comment='Soup?')
        self.assertEqual(self.tool('ledger', args, 'write', autonomy=True).state, '成功')
        row = self.api()['transactions'][0]
        self.api('edit_transaction', dict(row, comment='', amount_cents=100), expected=row, status=400)
        self.api('edit_transaction', dict(row, comment=''), expected=tx, status=400)
        after = self.api('edit_transaction', dict(row, comment=''), expected=row)
        self.assertEqual(after['accounts'], before['accounts'])
        self.assertEqual(after['transactions'], before['transactions'])
        self.assertEqual(self.api(), after)

    def test_ledger_timeline_projection_does_not_count_as_transaction_read(self):
        from veil.interaction import model_interaction_timeline

        chat = self.fixture.hub.chat
        tx = dict(id='receipt', title='Tea', category='daily', type='expense', amount_cents=900,
                  memberId='lan', dateKey='2026-12-24', timeLabel='12:00')
        row = self.api('add_transaction', tx)['transactions'][0]
        timeline = model_interaction_timeline(chat)
        self.assertIn('[ledger:' + row['id'] + ']', str(timeline))
        # Projection may be cut before the model receives it. It is not a transaction read.
        args = dict(action='comment', id=row['id'], comment='Tea?')
        self.assertEqual(self.tool('ledger', args, 'unread').state, '被拒绝')
        self.assertNotIn('comment', self.api()['transactions'][0])
        self.assertEqual(self.tool('ledger', dict(action='view', id=row['id']), 'read').state, '成功')
        self.assertEqual(self.tool('ledger', args, 'write').state, '成功')

    def test_comment_rechecks_the_transaction_seen_by_the_role(self):
        tx = dict(title='Tea', category='daily', type='expense', amount_cents=900, memberId='lan',
                  dateKey='2026-12-24', timeLabel='12:00')
        row = self.api('add_transaction', tx)['transactions'][0]
        view = dict(action='view', id=row['id'])
        self.tool('ledger', view, 'before')
        self.api('edit_transaction', dict(row, title='Bus'), expected=row)
        self.fixture.hub.chat.recent()  # Refreshing history must not grant an unseen newer version.
        args = dict(action='comment', id=row['id'], comment='Tea?')
        self.assertEqual(self.tool('ledger', args, 'old').state, '被拒绝')
        self.assertNotIn('comment', self.api()['transactions'][0])
        self.tool('ledger', view, 'after')
        self.assertEqual(self.tool('ledger', dict(args, comment='Bus?'), 'new').state, '成功')

    def test_edits_compare_the_opened_row_and_only_calibrate_an_explicit_balance(self):
        account = self.api('save_account', dict(id='alipay', name='Pay', kind='alipay', balance_cents=10000))['accounts'][0]
        tx = dict(id='lunch', title='Lunch', category='daily', type='expense', amount_cents=2300,
                  memberId='lan', accountId=account['id'], dateKey='2026-12-24', timeLabel='12:00')
        original = self.api('add_transaction', tx)['transactions'][0]
        rename = dict(id=account['id'], name='Renamed', kind='alipay')
        self.api('save_account', dict(rename, balance_cents=8500), expected=account, status=400)
        self.api('delete_account', id=account['id'], expected=account, status=400)
        result = self.api('save_account', rename, expected=account)
        self.assertEqual(result['accounts'][0]['balance_cents'], 7700)
        newer = self.api('edit_transaction', dict(tx, note='other device'), expected=original)
        self.api('edit_transaction', dict(tx, amount_cents=1200), expected=original, status=400)
        self.api('delete_transaction', id=tx['id'], expected=original, status=400)
        self.assertEqual(self.api(), newer)

    def test_stale_category_cannot_overwrite_delete_or_restore_a_newer_version(self):
        original = next(c for c in self.api()['categories'] if c['id'] == 'daily')
        renamed = dict(original, label='Meals')
        saved = self.api('save_category', renamed, expected=original)
        self.assertEqual(saved, self.api())
        self.api('save_category', dict(original, label='Other'), expected=original, status=400)
        self.api('delete_category', id='daily', expected=original, status=400)
        self.assertEqual(self.api(), saved)
        deleted = self.api('delete_category', id='daily', expected=renamed)
        self.api('save_category', original, expected=renamed, status=400)
        self.assertEqual(self.api(), deleted)

    def test_export_restores_category_deletion_and_reimports_without_recalibrating(self):
        self.api('delete_category', id='transport')
        self.api('save_account', dict(id='alipay',name='Pay',kind='alipay',balance_cents=10000))
        f = self.fixture
        from veil.life.wallet import settle_transfer
        settle_transfer(f.hub.chat, {'recipient':'character', 'amount':'5', 'note':'Tip'}, 'tip', 'receive')
        backup = self.api('add_transaction', dict(id='lunch', title='Lunch', category='daily', memberId='lan',
            type='expense', amount_cents=1000, dateKey='2026-12-24', timeLabel='12:00'))
        del backup['wallet']
        backup['linkedAllowance'] = [t for t in backup['transactions'] if t.get('linkedReceiptId')]
        backup['transactions'] = [t for t in backup['transactions'] if not t.get('linkedReceiptId')]
        f.hub.chat = Chat(replace(f.cfg, id='fresh'), f.store, Budget(f.store), f.model)
        for first in (True, False):
            preview = self.api('import_preview', backup)
            self.assertIs(preview['restore'], first)
            self.assertEqual(preview['counts'], dict(transactions=int(first), categories=0, accounts=0))
            restored = self.api('import_commit', backup, token=preview['token'])
            self.assertEqual(restored['accounts'][0]['balance_cents'], 8500)
            self.assertEqual(restored['categories'], backup['categories'])
            self.assertEqual(restored['transactions'], backup['transactions'])
            self.assertFalse(restored['wallet']['transactions'])

    def test_short_month_billing_uses_its_last_day(self):
        from datetime import date
        from unittest.mock import patch

        from veil.life.bookkeeping import period_keys
        with patch('veil.life.bookkeeping.date', wraps=date) as clock:
            for year, last in ((2027, 28), (2028, 29)):
                clock.today.return_value = date(year, 2, last)
                days = [f'{year}-02-{last-1}', f'{year}-02-{last}']
                values = period_keys({'prefs': {'monthStartDay': 31}, 'transactions': [{'dateKey': d} for d in days]})
                self.assertEqual((values[days[0]], values[days[1]], values['daysLeft']), (f'{year}-01', f'{year}-02', 31))

    def test_monthly_budget_conflicts_only_with_the_same_member_and_keeps_tool_view_current(self):
        def budget(member, amount):
            return {'walletPrefs': {member: {'monthlyBudget_cents': amount}}}

        self.api('save_prefs', budget('lan', 35000), expected={'lan': 0})
        self.api('save_prefs', budget('peter', 12000), expected={'peter': 0})
        self.api('save_prefs', budget('lan', 32150), expected={'lan': 0}, status=400)
        self.api('save_prefs', budget('lan', 32150), status=400)
        view = self.tool('ledger', {'action': 'view', 'month': 'current'})
        budgets = json.loads(view.result)['summary']['current_month_budgets']
        self.assertEqual(budgets['user']['remaining_cents'], 35000)
        self.assertEqual(budgets['character']['remaining_cents'], 12000)

    def test_model_uses_generic_members_with_existing_ledger(self):
        data = dict(title='Tea', category='daily', type='expense', amount_cents=900,
                    memberId='character', dateKey='2026-12-24', timeLabel='12:00')
        added = self.tool('ledger', {'action': 'add_transaction', 'data': data}, 'add')
        self.assertEqual(json.loads(added.result)['transaction']['memberId'], 'character')
        self.assertEqual(self.api()['transactions'][0]['memberId'], 'peter')
        view = self.tool('ledger', {'action': 'view', 'memberId': 'character'}, 'view')
        receipt = json.loads(view.result)
        self.assertEqual(receipt['transactions'][0]['memberId'], 'character')
        self.assertEqual(receipt['summary']['memberId'], 'character')
        self.assertEqual(list(receipt['summary']['current_month_budgets']), ['character'])

    def test_shared_ledger(self):
        initial = self.api()
        self.assertFalse(initial['transactions'])
        self.assertIn(('allowance_return','income'), {(c['id'],c['type']) for c in initial['categories']})
        for id in ('cash','bank'):
            self.api('save_account', dict(id=id,name=id,kind='cash',balance_cents=1000))
        tx = dict(id='expense',title='Lunch',category='daily',memberId='lan',type='expense',
                  amount_cents=200,dateKey='2026-12-24',timeLabel='05:30',note='',accountId='cash')
        self.api('add_transaction',tx)
        self.assertEqual(len(self.api('add_transaction',tx)['transactions']), 1)
        tx['amount_cents'] = 300
        self.api('add_transaction', tx, status=400)
        self.api('edit_transaction',tx)
        self.api('edit_transaction',dict(tx,accountId=None),status=400)
        self.api('add_transaction',dict(tx,id='transfer',type='transfer'),status=400)
        self.assertEqual({a['id']:a['balance_cents'] for a in self.api()['accounts']}, {'alipay':0,'cash':700,'bank':1000})
        self.api('save_account',dict(id='cash',name='Cash',kind='cash',balance_cents=800))
        result = self.api('save_prefs', dict(walletPrefs={'lan': {'monthlyBudget_cents': 1234}}), expected={'lan': 0})
        self.assertEqual(result['prefs']['walletPrefs']['lan']['monthlyBudget_cents'],1234)
        token=self.api('import_preview',result)['token']
        self.assertEqual(self.api('import_commit',result,token=token),result)
        self.api('import_commit',result,token='stale',status=400)
        tx['dateKey']='not-a-date'
        self.api('edit_transaction',tx,status=400)
        self.assertEqual(self.api(),result)
        result=self.api('delete_transaction',id='expense')
        self.assertEqual(next(a for a in result['accounts'] if a['id']=='cash')['balance_cents'],1100)
        self.assertEqual(self.fixture.call('/api/wallet')[1]['pocket_cents'],0)
        tx.update(dateKey='2026-12-24',id='old-account-bill')
        self.api('add_transaction',tx)
        result=self.api('delete_account',id='cash')
        self.assertEqual((result['transactions'][0]['accountId'],result['transactions'][0]['accountName']), (None,'Cash'))
        self.assertEqual(result, self.api())
        self.api('save_account',dict(id='cash',name='New account',kind='cash',balance_cents=500))
        self.assertEqual(next(a['balance_cents'] for a in self.api()['accounts'] if a['id']=='cash'),500)
        token=self.api('import_preview',result)['token']
        imported=self.api('import_commit',result,token=token)
        self.assertEqual(imported['transactions'][0]['accountName'],'Cash')
        self.assertIsNone(imported['transactions'][0]['accountId'])

    def test_import_preserves_local_settings_even_without_transactions(self):
        backup = self.api()
        local = self.api('save_prefs', dict(bookName='Home', monthStartDay=15,
                                           walletPrefs={'lan': {'monthlyBudget_cents': 30000}}), expected={'lan': 0})
        preview = self.api('import_preview', backup)
        self.assertFalse(preview['restore'])
        self.assertFalse(any(preview['counts'].values()))
        self.assertEqual(self.api('import_commit', backup, token=preview['token']), local)
        backup['transactions'].append(dict(id='lunch', title='Lunch', category='daily', memberId='lan',
            type='expense', amount_cents=2300, accountId='alipay', dateKey='2026-12-25', timeLabel='12:00'))
        backup['transactions'].append(dict(backup['transactions'][0], amount_cents=500))
        self.api('import_preview', backup, status=400)
        backup['transactions'][1]['amount_cents'] = 2300
        preview = self.api('import_preview', backup)
        merged = self.api('import_commit', backup, token=preview['token'])
        self.assertEqual(len(merged['transactions']), 1)
        self.assertEqual(merged['prefs'], local['prefs'])
        self.assertEqual(merged['accounts'][0]['balance_cents'], -2300)

    def test_import_restores_renamed_default_category_to_fresh_ledger_only(self):
        daily = next(c for c in self.api()['categories'] if c['id'] == 'daily')
        self.api('save_category', dict(daily, label='Meals'))
        self.api('save_prefs', dict(monthStartDay=15))
        backup = self.api('add_transaction', dict(title='Lunch', category='daily', memberId='lan',
            type='expense', amount_cents=2300, dateKey='2026-12-25', timeLabel='12:00'))
        f = self.fixture
        f.hub.chat = Chat(replace(f.cfg, id='fresh'), f.store, Budget(f.store), f.model)
        preview = self.api('import_preview', backup)
        self.assertTrue(preview['restore'])
        self.assertEqual(preview['counts'], dict(categories=0, accounts=0, transactions=1))
        restored = self.api('import_commit', backup, token=preview['token'])
        self.assertEqual(restored, self.api())
        self.assertEqual(restored.pop('ledger_revision'), 1)
        self.assertGreater(backup.pop('ledger_revision'), 1)
        self.assertEqual(restored, backup)
        self.api('save_category', dict(daily, label='Local'))
        self.api('import_preview', backup, status=400)

    def test_default_account_and_balance_calibration(self):
        self.api('save_account', dict(id='alipay', name='支付宝', kind='alipay', balance_cents=4100))
        tx = dict(id='ordinary', title='Lunch', category='daily', memberId='lan', type='expense',
                  amount_cents=1730, dateKey='2026-12-24', timeLabel='11:10', note='')
        result = self.api('add_transaction', tx)
        self.assertEqual((result['transactions'][0]['accountId'], result['accounts'][0]['balance_cents']), ('alipay', 2370))
        self.api('add_transaction', tx)
        result = self.api('save_account', dict(id='alipay', name='支付宝', kind='alipay', balance_cents=3000))
        self.assertEqual(result['transactions'][0]['amount_cents'], 1730)
        self.assertEqual(result, self.api())
        result = self.api('edit_transaction', dict(tx, accountId='alipay', amount_cents=1000))
        self.assertEqual(result['accounts'][0]['balance_cents'], 3730)
        result = self.api('delete_transaction', id='ordinary')
        self.assertEqual(result['accounts'][0]['balance_cents'], 4730)

    def test_ledger_releases_store_before_publishing_to_chat(self):
        from concurrent.futures import ThreadPoolExecutor
        chat = self.fixture.hub.chat
        def read_revision():
            if not chat.store.mutex.acquire(timeout=2):
                return 'blocked'
            try:
                return chat.ledger_revision
            finally:
                chat.store.mutex.release()
        observed = []
        with ThreadPoolExecutor(1) as worker:
            chat.interaction_updated = lambda *_a, **_kw: observed.append(worker.submit(read_revision).result())
            saved = self.api('add_transaction', dict(title='Lunch', category='daily', memberId='lan',
                type='expense', amount_cents=100, dateKey='2026-12-24', timeLabel='12:00'))
        self.assertEqual(observed, [saved['ledger_revision']])
        self.assertEqual(saved, self.api())

    def test_ledger_notification_is_silent_but_reward_wakes_once(self):
        from veil.interaction import model_interaction_timeline
        from veil.server.chat_timeline import restore_chat_timeline
        from veil.tools.user_notices import deliver
        chat, hub = self.fixture.hub.chat, self.fixture.hub
        restore_chat_timeline(hub, chat)
        tx = dict(id='quiet-bill', title='Quiet lunch', category='daily', memberId='lan', type='expense',
                  amount_cents=1730, dateKey='2026-12-24', timeLabel='11:10', note='')
        self.api('add_transaction',tx)
        self.api('add_transaction',tx)
        self.api('edit_transaction',dict(tx, accountId='alipay', amount_cents=1500))
        self.api('delete_transaction',id='quiet-bill')
        self.api('delete_transaction',id='quiet-bill')
        activities = lambda: [e['text'] for e in hub.events if e['kind']=='interaction_activity']
        self.assertEqual(len(activities()),3)
        self.assertIn('Quiet lunch', activities()[0])
        self.assertIn('17.30', activities()[0])
        self.assertIn('Quiet lunch', str(model_interaction_timeline(chat)))
        self.assertEqual(chat.user_notices.claim_wake(),('',()))
        self.fixture.model.assert_not_called()
        reward = dict(action='reward', id='surprise', amount_cents=100, reason='Surprise allowance')
        self.assertEqual(self.fixture.call('/api/wallet',reward)[0],200)
        self.assertEqual(self.fixture.call('/api/wallet',reward)[0],200)
        self.assertEqual(len(activities()),4)
        self.assertIn('Surprise allowance',activities()[-1])
        self.assertEqual(len(chat.user_notices.claim_wake()[1]),1)
        self.fixture.model.return_value = (SimpleNamespace(content='Thanks!', tool_calls=[]), 20, 5, 0, 'stop')
        action = hub.input_fn()
        self.assertEqual(action.action,'system_notice')
        deliver(chat,action.payload,hub.output)
        self.assertIn('Surprise allowance',str(self.fixture.model.call_args))
        self.assertEqual(chat.user_notices.claim_wake(),('',()))
        self.assertEqual(len(activities()),4)
        self.assertFalse(any(e['kind']=='system' and 'Surprise allowance' in e['text'] for e in hub.events))
        original = activities()
        chat.history, chat.rounds = chat.recent()
        hub.events.clear()
        restore_chat_timeline(hub,chat)
        self.assertEqual(activities(),original)

    def test_committed_record_notice_failure_and_reward_replay(self):
        chat = self.fixture.hub.chat
        with patch('veil.interaction._append_event', side_effect=OSError('notice unavailable')), self.assertLogs('veil.life.bookkeeping', 'WARNING'):
            state = self.api('add_transaction', dict(id='saved', title='Lunch', category='daily',
                memberId='lan', type='expense', amount_cents=100, dateKey='2026-12-24', timeLabel='11:10', note=''))
        self.assertEqual(state['accounts'][0]['balance_cents'], -100)
        self.assertIn('已保存', state['warning'])
        self.assertEqual(self.api()['transactions'][0]['id'], 'saved')
        reward = dict(action='reward', id='retry-reward', amount_cents=100, reason='Surprise')
        with patch.object(chat.user_notices, 'add', side_effect=OSError('notice unavailable')), \
                self.assertLogs('veil.life.wallet', 'WARNING'):
            status, result = self.fixture.call('/api/wallet', reward)
        self.assertEqual((status, result['pocket_cents']), (200, 100))
        self.assertIn('已保存', result['warning'])
        self.assertEqual(self.fixture.call('/api/wallet', reward)[1]['pocket_cents'], 100)
        self.assertEqual(len(self.api()['wallet']['transactions']), 1)

    def test_reward_wake_follows_the_receipt_even_after_claim_and_restart(self):

        from veil.tools.user_notices import deliver

        f = self.fixture
        reward = dict(action='reward', id='bonus', amount_cents=3500, reason='Old reason')
        self.assertEqual(f.call('/api/wallet', reward)[0], 200)
        queued = f.hub.chat.user_notices.claim_wake()
        edit = dict(action='edit', id='fix', target_id='bonus', target_revision='bonus',
                    amount_cents=80, reason='Corrected')
        self.assertEqual(f.call('/api/wallet', edit)[0], 200)
        chat = f.hub.chat = Chat(f.cfg, f.store, Budget(f.store), f.model, output=f.hub.output)
        with patch.object(chat, 'send') as send:
            deliver(chat, queued, f.hub.output)
            deliver(chat, queued, f.hub.output)
            send.assert_called_once()
            text = send.call_args.args[0]
            self.assertIn('¥0.80', text)
            self.assertNotIn('Old reason', text)
        another = dict(reward, id='second')
        self.assertEqual(f.call('/api/wallet', another)[0], 200)
        queued = chat.user_notices.claim_wake()
        delete = dict(action='delete', id='remove', target_id='second', target_revision='second')
        self.assertEqual(f.call('/api/wallet', delete)[0], 200)
        deliver(chat, queued, f.hub.output)
        f.model.assert_not_called()
        self.assertEqual(chat.user_notices.claim_wake(), ('', ()))
        for i in range(20):
            chat.user_notices.record_timeline(str(i))
        self.assertEqual(f.call('/api/wallet', reward)[1]['pocket_cents'], 80)
        self.assertEqual(chat.user_notices.claim_wake(), ('', ()))

    def test_failed_wake_uses_live_receipts_in_next_chat(self):

        from veil.core.agent_types import RequestFailed
        from veil.tools.user_notices import deliver

        f = self.fixture
        for ident in ('bonus', 'withdrawn'):
            status, state = f.call('/api/wallet', dict(action='reward', id=ident, amount_cents=8500, reason=ident))
            self.assertEqual(status, 200)
        f.model.side_effect = RequestFailed('Unavailable')
        deliver(f.hub.chat, f.hub.input_fn().payload, f.hub.output)
        with patch('veil.tools.user_notices.write_items', side_effect=OSError('notice file unavailable')):
            for receipt in state['transactions']:
                action = 'edit' if receipt['reason'] == 'bonus' else 'delete'
                status, result = f.call('/api/wallet', dict(action=action, id=action, target_id=receipt['id'],
                    target_revision=receipt['revision'], amount_cents=600, reason='Corrected'))
                self.assertEqual(status, 200)
                self.assertNotIn('warning', result)
        self.assertEqual(result['pocket_cents'], 600)
        chat = f.hub.chat = Chat(f.hub.chat.cfg, f.store, Budget(f.store), f.model, output=f.hub.output)
        f.model.side_effect = None
        f.model.return_value = (SimpleNamespace(content='Thanks!', tool_calls=[]), 20, 5, 0, 'stop')
        chat.send('Hello')
        messages = f.model.call_args.args[0]
        block = next(m['content'] for m in messages if 'USER ACTION NOTICES' in m['content'])
        self.assertIn('¥6.00', block)
        self.assertIn('Corrected', block)
        self.assertNotIn('¥85.00', block)
        self.assertNotIn('withdrawn', block)
        self.assertFalse(chat.user_notices.pending())

    def test_restart_completes_only_the_already_settled_transfer(self):
        import re

        from veil.life.virtual_cards import virtual_card_context
        from veil.server.chat_timeline import restore_chat_timeline

        f = self.fixture
        f.hub.busy = False
        chat = f.hub.chat
        for amount in ('5.00', '8.00'):
            card = dict(amount=amount, note='tip', client_id='transfer' + amount[0])
            self.assertEqual(f.call('/api/message/action', dict(action='create_transfer', card=card))[0], 200)
        context = virtual_card_context(chat)
        mid = re.search(r'message_id=(\w+) transfer ¥5\.00', context).group(1)
        with patch.object(f.store, 'update_record', side_effect=OSError('interrupted')):
            receipt = self.tool('card_action', dict(message_id=mid, action='receive'), 'receive')
        self.assertIn('已入账', receipt.result)
        for _ in range(2):
            chat = f.hub.chat = Chat(f.cfg, f.store, Budget(f.store), f.model, output=f.hub.output)
            restore_chat_timeline(f.hub, chat)
            self.assertNotIn(mid, virtual_card_context(chat))
            self.assertIn('¥8.00', virtual_card_context(chat))
            self.assertEqual(self.api()['wallet']['pocket_cents'], 500)
            self.assertEqual(self.api()['accounts'][0]['balance_cents'], -500)
            self.assertEqual(sum(r.get('virtual_card_event', {}).get('card_id') == mid for r in chat.history_events), 1)

    def test_archived_transfers_search_settle_and_recover_once(self):
        import re

        from veil.server.chat_timeline import restore_chat_timeline

        f = self.fixture
        f.hub.busy = False
        chat = f.hub.chat
        f.call('/api/wallet', dict(id='start', action='reward', amount_cents=800))

        incoming = dict(amount='1.25', note='oldincoming', client_id='oldincoming')
        self.assertEqual(f.call('/api/message/action', dict(action='create_transfer', card=incoming))[0], 200)
        chat.cfg.models.save({"builtin_overrides": {"fake": {"max_input_tokens": 12000}}})
        transfer = dict(transfer={'amount': 5.05, 'note': 'Window test'}, done=False)
        chat.model, requests = _model_script(_tool_message(('pay', 'bubble_up', transfer)), _text_message(''))
        chat.send('Send the transfer')
        self.assertEqual(chat.turn.tool_summaries[-1]['state'], '成功')
        sent = next(m['content'] for m in requests[-1][0] if m.get('tool_call_id') == 'pay')
        for i in range(chat.cfg.history_rounds + 1):
            f.store.append(chat.path, dict(role='user', content=f'Message {i}'))
        chat.history, chat.rounds = chat.recent()
        mid = f.call('/api/chat/search?kind=keepsakes')[1]['items'][0]['id']
        self.assertIn('message_id=' + mid, sent)
        self.assertNotIn(mid, {r['message_id'] for r in chat.history_events})
        receive = dict(action='card_receive', message_id=mid)
        with patch.object(f.store, 'update_record', side_effect=OSError('interrupted')):
            self.assertIn('已入账', f.call('/api/message/action', receive)[1]['message'])

        for _ in range(2):
            chat = f.hub.chat = Chat(chat.cfg, f.store, Budget(f.store), f.model, output=f.hub.output)
            self.assertNotIn(mid, {r['message_id'] for r in chat.history_events})
            restore_chat_timeline(f.hub, chat)
            items = f.call('/api/chat/search?kind=keepsakes')[1]['items']
            card = next(row for row in items if row['id'] == mid)
            self.assertEqual(card['virtual_card']['status'], 'received')
            self.assertEqual(sum(r.get('virtual_card_event', {}).get('card_id') == mid for r in items), 1)
            state = self.api()
            self.assertEqual(state['wallet']['pocket_cents'], 295)
            self.assertEqual(state['accounts'][0]['balance_cents'], 505)
        self.assertIn('状态：已接收', self.tool('dig_back', dict(message_id='chat:' + mid)).result)

        found = self.tool('dig_back', dict(keywords=['oldincoming']))
        incoming_id = re.search(r'\[\*\].*?\[chat:(\w+)\]', found.result).group(1)
        self.assertNotIn(incoming_id, {r['message_id'] for r in chat.history_events})
        receive = dict(message_id=incoming_id, action='receive')
        self.assertEqual(self.tool('card_action', receive).state, '成功')
        self.assertEqual(self.tool('card_action', receive).state, '被拒绝')
        self.assertEqual(json.loads(self.tool('pocket', {'action': 'view'}).result)['pocket_cents'], 420)
        self.assertEqual(self.api()['accounts'][0]['balance_cents'], 380)

    def test_chat_transfer_projects_each_direction_once(self):
        from veil.life.wallet import settle_transfer, update
        chat = self.fixture.hub.chat
        self.api('save_account',dict(id='alipay',name='支付宝',kind='alipay',balance_cents=1000))
        card = {'recipient':'character','amount':'1.00','note':'Test allowance'}
        settle_transfer(chat,card,'declined','decline')
        settle_transfer(chat,card,'accepted','receive')
        settle_transfer(chat,card,'accepted','receive')
        update(chat,{'action':'reward','amount_cents':200,'reason':'Ordinary reward'},actor='user')
        result = self.api()
        self.assertEqual(len(result['transactions']),1)
        row = result['transactions'][0]
        self.assertEqual((row['memberId'],row['type'],row['amount_cents'],row['accountId']),('lan','expense',100,'alipay'))
        self.assertEqual(result['accounts'][0]['balance_cents'],900)
        from veil.life.bookkeeping import invoke
        self.api('save_prefs', dict(walletPrefs={'lan': {'monthlyBudget_cents': 1000}}), expected={'lan': 0})
        summary=json.loads(invoke(chat,{'action':'view','month':'current','memberId':'lan'},'budget-view')[0])['summary']
        self.assertEqual(summary['current_month_budgets']['user']['remaining_cents'],900)
        self.assertEqual(summary['expense_cents'],100) # ordinary reward is not a real-account transfer
        self.assertEqual(self.fixture.call('/api/wallet')[1]['pocket_cents'],300)
        self.api('delete_transaction',id=row['id'],status=400)
        returned = {'recipient':'user','amount':'0.40','note':'Returned allowance'}
        settle_transfer(chat,returned,'returned','receive')
        settle_transfer(chat,returned,'returned','receive')
        state = self.api()
        rows = state['transactions']
        self.assertEqual(state['wallet'], self.fixture.call('/api/wallet')[1])
        self.assertEqual({(r['memberId'],r['type'],r['amount_cents'],r['category']) for r in rows},
                         {('lan','expense',100,'allowance'),('lan','income',40,'allowance_return')})
        self.assertEqual(self.fixture.call('/api/wallet')[1]['pocket_cents'],260)
        self.assertEqual(state['accounts'][0]['balance_cents'],940)
        state=self.api('save_account',dict(id='alipay',name='支付宝',kind='alipay',balance_cents=800))
        self.assertEqual((state['accounts'][0]['balance_cents'],state['accounts'][0]['opening_cents']),(800,860))
        export={**state,'transactions':[t for t in state['transactions'] if not t.get('linkedReceiptId')]}
        token=self.api('import_preview',export)['token']
        self.assertEqual(self.api('import_commit',export,token=token),state)
        self.api('delete_account',id='alipay',status=400)
        fresh=SimpleNamespace(store=chat.store,cfg=SimpleNamespace(id='fresh'))
        from veil.life.bookkeeping import execute
        token=execute(fresh,{'action':'import_preview','data':export})['token']
        imported=execute(fresh,{'action':'import_commit','data':export,'token':token})
        self.assertEqual(imported['accounts'][0]['balance_cents'],800)
        self.assertFalse(imported['transactions'])
        self.api('delete_category',id='allowance_return',status=400)
        code,_=self.fixture.call('/api/wallet',{'action':'reward','amount_cents':100,'id':'transfer-fake'})
        self.assertEqual(code,400)

    def test_wallet_edit_goal_and_request_replay(self):
        def wallet(action, id, amount=None, **fields):
            body = dict(action=action, id=id, **fields)
            if amount is not None:
                body['amount_cents'] = amount
            code, result = self.fixture.call('/api/wallet',body)
            self.assertEqual(code,200,result)
            return result
        self.assertEqual(wallet('reward','reward',100)['pocket_cents'],100)
        self.assertEqual(wallet('reward','reward',100)['pocket_cents'],100)
        wallet('expense','expense',270,reason='Shopping')
        result=wallet('goal','goal',200,reason='Stickers')
        self.assertEqual((result['pocket_cents'],result['goal_remaining_cents']),(-170,370))
        expense=next(r for r in result['transactions'] if r['id']=='expense')
        result=wallet('edit','edit',100,target_id=expense['id'],target_revision=expense['revision'],reason='Corrected')
        self.assertEqual(result['pocket_cents'],0)
        expense=next(r for r in result['transactions'] if r['id']=='expense')
        result=wallet('delete','delete',target_id=expense['id'],target_revision=expense['revision'])
        self.assertEqual(result['pocket_cents'],100)
        self.assertFalse(self.api()['transactions'])

    def test_character_records_through_tool(self):
        tx = dict(title='Gift to friend',category='daily',memberId='lan',type='expense',
                  amount_cents=250,dateKey='2026-12-24',timeLabel='05:30',note='')
        self.assertIn('YYYY-MM', self.tool('ledger', dict(action='view', month='2026-13'), 'month').result)
        invalid = dict(action='add_transaction', data=dict(tx, dateKey='2026-02-30'))
        self.assertIn('dateKey', self.tool('ledger', invalid, 'invalid').result)
        add = dict(action='add_transaction', data=tx)
        with patch('veil.interaction._append_event', side_effect=OSError), self.assertLogs('veil.life.bookkeeping'):
            result = self.tool('ledger', add, 'abc')
        self.assertEqual(result.state, '成功')
        receipt = json.loads(result.result)
        self.assertIn('已保存', receipt['warning'])
        self.assertEqual(receipt['transaction']['amount_cents'], 250)
        replay = self.tool('ledger', add, 'abc')
        self.assertEqual(json.loads(replay.result)['transaction'], receipt['transaction'])
        self.assertEqual(len(self.api()['transactions']),1)
        self.assertEqual(self.api()['transactions'][0]['memberId'],'lan')
        view = self.tool('ledger', dict(action='view', memberId='lan', month='2026-12'), 'view')
        self.assertNotIn('walletPrefs',str(view))
        self.assertNotIn('pocket_cents',str(view))
        self.tool('ledger', dict(add, data=dict(tx, memberId='peter')), 'autonomous', autonomy=True)
        self.assertEqual({row['memberId'] for row in self.api()['transactions']}, {'lan','peter'})
        self.assertEqual(self.fixture.call('/api/bookkeeping',token='bad')[0],403)

    def test_tool_rejection_does_not_end_chat_service(self):
        f = self.fixture
        f.cfg = replace(f.cfg, tools={"enabled":True,"max_steps":5})
        f.cfg.models.save({"builtin_overrides": {"fake": {"max_input_tokens": 12000}}})
        tx = dict(title='Lunch',category='side_income',memberId='lan',type='expense',
                  amount_cents=250,dateKey='2026-12-24',timeLabel='05:30',note='')
        def calls(*items):
            reply = _tool_message(*((f'c{i}-{name}', name, args) for i, (name, args) in enumerate(items)))
            return reply, 20, 5, 0, 'tool_calls'
        def model(messages, **kwargs):
            step = f.model.call_count
            if step == 1:
                self.assertIn('ledger', {t['function']['name'] for t in kwargs['tools']})
                return calls(('ledger',{'action':'add_transaction','data':tx}),
                             ('pocket',{'action':'save','amount_cents':100}))
            if step == 2:
                self.assertIn('Choose a matching category. Valid IDs:', str(messages))
                self.assertIn('Not enough virtual money', str(messages))
                self.assertEqual(self.api()['transactions'], [])
                return calls(('ledger',{'action':'add_transaction','data':dict(tx,category='daily')}))
            return SimpleNamespace(content='First reply' if step == 3 else 'Still here',tool_calls=[]),20,5,0,'stop'
        f.model.side_effect = model
        def scenario(_):
            f._wait_web_idle()
            self.assertEqual(f.call('/api/send',{'text':'Record lunch and save allowance'})[0],200)
            f._wait_web_event(kind='assistant',text='First reply')
            f._wait_web_idle()
            self.assertEqual(len(self.api()['transactions']),1)
            self.assertEqual(f.call('/api/wallet')[1]['pocket_cents'],0)
            self.assertEqual(f.call('/api/health')[0],200)
            self.assertEqual(f.call('/api/send',{'text':'Are you here?'})[0],200)
            f._wait_web_event(kind='assistant',text='Still here')
        f.run_loop(scenario)

    def test_uncommitted_balance_overflow_refuses_but_persisted_corruption_stops(self):
        import sqlite3

        from veil.core.agent_types import ToolRejected, UserError
        chat = self.fixture.hub.chat
        limit = 2**53-1
        self.api('save_account',dict(id='alipay',name='Alipay',kind='alipay',balance_cents=limit))
        tx = dict(title='Income',category='side_income',memberId='lan',type='income',
                  amount_cents=1,dateKey='2026-12-24',timeLabel='05:30')
        self.assertEqual(self.tool('ledger', dict(action='add_transaction', data=tx), 'probe').state, '被拒绝')
        self.assertEqual(self.api()['transactions'],[])
        self.assertEqual(self.api()['accounts'][0]['balance_cents'],limit)
        path = chat.store.root / chat.cfg.id / 'bookkeeping.sqlite3'
        with sqlite3.connect(path) as db:
            data = json.loads(db.execute("SELECT data FROM accounts WHERE id='alipay'").fetchone()[0])
            data['opening_cents'] = limit+1
            db.execute("UPDATE accounts SET data=? WHERE id='alipay'",(json.dumps(data),))
        db.close()
        with self.assertRaises(UserError) as error:
            self.tool('ledger', {'action': 'view'}, 'probe')
        self.assertNotIsInstance(error.exception,ToolRejected)

    def test_character_view_totals_use_the_full_billing_cycle_not_page(self):
        from datetime import date
        self.api('save_account',dict(id='cash',name='Cash',kind='cash',balance_cents=10000))
        self.api('save_prefs', dict(monthStartDay=15, walletPrefs={'lan': {'monthlyBudget_cents': 2000}}),
                 expected={'lan': 0})
        tx = dict(title='Known expense',category='daily',memberId='lan',type='expense',
                  amount_cents=100,dateKey='2026-11-15',timeLabel='05:30',note='',accountId='cash')
        for i in range(21):
            self.api('add_transaction',dict(tx,id=f'bill-{i}'))
        for x in (dict(tx,id='last-day',dateKey='2026-12-14',amount_cents=300),
                  dict(tx,id='next-cycle',dateKey='2026-12-15',amount_cents=40),
                  dict(tx,id='previous-cycle',dateKey='2026-11-14',amount_cents=50),
                  dict(tx,id='income',type='income',category='side_income',dateKey='2026-12-01',amount_cents=500),
                  dict(tx,id='peter',memberId='peter',amount_cents=25)):
            self.api('add_transaction',x)
        self.fixture.call('/api/wallet',{'action':'reward','id':'virtual','amount_cents':999})
        def view(**args):
            output = self.tool('ledger', dict(action='view', **args), 'view', autonomy=True)
            return json.loads(output.result)
        with patch('veil.life.bookkeeping.date', wraps=date) as clock:
            clock.today.return_value = date(2026,12,14)
            periods = self.api()['periods']
            self.assertEqual(periods['current'], '2026-11')
            self.assertEqual(periods['2026-12-14'], periods['current'])
            self.assertEqual(periods['2026-12-15'], '2026-12')
            first = view(memberId='lan',month='current')
            last = view(memberId='lan',month='2026-11',offset=20)
            self.assertEqual((len(first['transactions']),first['total'],first['next_offset']), (20,23,20))
            self.assertEqual((len(last['transactions']),last['next_offset']), (3,None))
            self.assertEqual(first['summary'],last['summary'])
            summary=first['summary']
            self.assertEqual((summary['month'],summary['current_month'],summary['month_start_day']),('2026-11','2026-11',15))
            self.assertEqual((summary['income_cents'],summary['expense_cents'],summary['net_cents']),(500,2400,-1900))
            self.assertEqual(summary['real_accounts_total_balance_cents'],7985)
            self.assertEqual(summary['current_month_budgets'],{'user':{'budget_cents':2000,'remaining_cents':-400}})
            self.assertEqual(view(memberId='character',month='current')['summary']['current_month_budgets']['character'],{'budget_cents':None,'remaining_cents':None})
            historical = view(memberId='lan', month='2026-10')['summary']
            self.assertEqual(historical['expense_cents'], 50)
            self.assertEqual(historical['current_month_budgets'], summary['current_month_budgets'])
            all_history=view()
            self.assertEqual(all_history['summary']['expense_cents'],2515)
            self.assertIsNone(all_history['summary']['month'])
            self.assertEqual(all_history['summary']['current_month_budgets'], first['summary']['current_month_budgets'] | {
                'character': {'budget_cents': None, 'remaining_cents': None}})
            self.assertEqual(view(offset=20)['summary'], all_history['summary'])
            self.assertNotIn('prefs',first)
            self.assertNotIn('wallet',first)
            clock.today.return_value = date(2027,1,14)
            rollover = view(memberId='lan',month='current')['summary']
            self.assertEqual((rollover['month'],rollover['expense_cents'],rollover['current_month_budgets']['user']['remaining_cents']),('2026-12',40,1960))

    def test_disabled_tool_and_role_isolation(self):
        from veil.core.agent_types import UserError
        from veil.life.bookkeeping import execute
        chat=self.fixture.hub.chat
        chat.task_tools_enabled=False
        self.assertNotIn('ledger',[s['function']['name'] for s in tool_schemas(chat,full=True)])
        with self.assertRaises(UserError):
            execute(chat,{'action':'save_prefs','data':{'bookName':'Not allowed'}},actor='character')
        self.api('save_prefs',{'bookName':'First role'})
        other=SimpleNamespace(store=chat.store,cfg=SimpleNamespace(id='other'))
        self.assertNotEqual(execute(other)['prefs']['bookName'],'First role')

    def test_existing_backup_restores_ledger_and_transfer(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from veil.core.veil_agent import Store
        from veil.life.bookkeeping import execute
        from veil.life.wallet import settle_transfer
        from veil.system.backup_restore import create_backup, restore_backup
        root=self.fixture.store.root.parent
        (root/'.env').write_text('',encoding='utf8')
        self.api('save_account',dict(id='cash',name='Cash',kind='cash',balance_cents=150))
        settle_transfer(self.fixture.hub.chat,{'recipient':'character','amount':'1','note':'Allowance'},'fixture','receive')
        before=execute(self.fixture.hub.chat)
        with TemporaryDirectory() as staging:
            destination=Path(staging)
            backup,_=create_backup(root,destination/'backups',desktop_dir=None)
            target=destination/'restored'
            restore_backup(backup,target,desktop_dir=None)
            recovered=SimpleNamespace(store=Store(target/'data'),cfg=self.fixture.cfg)
            after = execute(recovered)
            self.assertEqual(after.pop('ledger_revision'), 0)
            self.assertGreater(before.pop('ledger_revision'), 0)
            self.assertEqual(after, before)
