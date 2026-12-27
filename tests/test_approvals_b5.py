"""B5-1 unified approval rule tests: binding, single-entry consumption, concurrency, revocation, stop, and switches vs quotas."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal
import json
import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.core.agent_types import NOT_ASKED, UserError
from veil.core.veil_agent import ActivityState, Budget, Chat, Store, load_character
from veil.server.web_agent import Hub
from veil.tools import approvals, pending_approvals
from veil.tools.host_turn import execution_task
from veil.tools.pending_approvals import PendingApprovals


CHARACTER = '''name = "Test"
user_name = "Lan"
provider = "fake"
persona = "persona/test.md"
max_output_tokens = 50
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[autonomy]
interval_minutes = 1
daily_max_runs = 5
daily_budget_cny = "2"
'''


class UnifiedApprovalRulesTests(unittest.TestCase):
    def test_exact_action_approval_cannot_cross_task_boundaries(self):
        scope = {'op': 'move', 'path': 'sample.txt'}
        with execution_task('task-one'):
            grant = approvals.ask_now(lambda _: 'y', kind='action', summary='move', scope=scope, prompt='move?')
            self.assertEqual(grant.task_id, 'task-one')
        with execution_task('task-two'), self.assertRaises(approvals.ApprovalDenied):
            approvals.consume(grant, expected_scope=scope)
        self.assertEqual(grant.uses_left, 1)
        with execution_task('task-one'):
            with self.assertRaises(approvals.ApprovalDenied):
                approvals.consume(grant, expected_scope={'op': 'move', 'path': 'other.txt'})
            approvals.consume(grant, expected_scope=scope)
            with self.assertRaises(approvals.ApprovalDenied):
                approvals.consume(grant, expected_scope=scope)
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_no_generic_n_use_authorization(self):
        with self.assertRaises(UserError):
            approvals.ApprovalRequest(
                id='req-1', kind='action', summary='multi',
                scope=approvals.canonical_scope({'op': 'x'}), uses=2,
            )

    def test_approve_a_cannot_execute_b_and_retry_or_concurrency_allows_only_once(self):
        grant = approvals.ask_now(
            lambda _p: 'y', kind='action', summary='write a.txt',
            scope={'op': 'write_file', 'path': 'a.txt'}, prompt='allow a?',
        )
        with self.assertRaises(approvals.ApprovalDenied) as mismatch:
            approvals.consume(grant, expected_kind='action',
                              expected_scope={'op': 'write_file', 'path': 'b.txt'})
        self.assertEqual(mismatch.exception.reason, 'scope_mismatch')
        with self.assertRaises(approvals.ApprovalDenied) as kind_err:
            approvals.consume(grant, expected_kind='budget',
                              expected_scope={'op': 'write_file', 'path': 'a.txt'})
        self.assertEqual(kind_err.exception.reason, 'kind_mismatch')

        # Concurrent consumption attempts on the exact matching scope succeed exactly once.
        ready = Barrier(6, timeout=5)

        def try_consume(_idx):
            ready.wait()
            try:
                approvals.consume(grant, expected_kind='action',
                                  expected_scope={'op': 'write_file', 'path': 'a.txt'})
                return 'ok'
            except approvals.ApprovalDenied as exc:
                return exc.reason

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(try_consume, range(6)))
        self.assertEqual(results.count('ok'), 1)
        self.assertEqual(results.count('already_used'), 5)

    def test_denied_timeout_expired_revoked_and_stop_block_next_step_without_rollback(self):
        for raw, expected in (('n', 'denied'), ('timeout', 'timed_out'),
                              ('cancel', 'revoked'), (NOT_ASKED, 'not_asked')):
            grant = approvals.ask_now(
                lambda _p, ans=raw: ans, kind='action', summary='op',
                scope={'op': 'test', 'raw': raw}, prompt='allow?',
            )
            with self.assertRaises(approvals.ApprovalDenied) as exc:
                approvals.consume(grant, expected_kind='action',
                                  expected_scope={'op': 'test', 'raw': raw})
            self.assertEqual(exc.exception.reason, expected)

        # Expired grant is refused.
        past = datetime.now().astimezone() - timedelta(seconds=10)
        expired_grant = approvals.ApprovalGrant(
            request_id='exp-1', kind='action',
            scope=approvals.canonical_scope({'op': 'expired'}),
            status=approvals.STATUS_APPROVED, uses_left=1,
            expires_at=past.isoformat(timespec='seconds'),
        )
        with self.assertRaises(approvals.ApprovalDenied) as exp_exc:
            approvals.consume(expired_grant, expected_kind='action',
                              expected_scope={'op': 'expired'})
        self.assertEqual(exp_exc.exception.reason, 'expired')

        # Stop blocks the next step while already executed step 1 remains untouched.
        executed = []
        stopped = False
        step1 = approvals.ask_now(lambda _p: 'y', kind='action', summary='step1',
                                  scope={'op': 'step1'}, prompt='step1?')
        approvals.consume(step1, expected_kind='action', expected_scope={'op': 'step1'},
                          should_stop=lambda: stopped)
        executed.append('step1')

        stopped = True
        step2 = approvals.ask_now(lambda _p: 'y', kind='action', summary='step2',
                                  scope={'op': 'step2'}, prompt='step2?')
        with self.assertRaises(approvals.ApprovalDenied) as stop_exc:
            approvals.consume(step2, expected_kind='action', expected_scope={'op': 'step2'},
                              should_stop=lambda: stopped)
        self.assertEqual(stop_exc.exception.reason, 'stopped')
        self.assertEqual(executed, ['step1'])  # Executed step 1 is never rolled back.

        # Revoking an unused grant blocks execution; revoking an already used grant raises.
        unused = approvals.ask_now(lambda _p: 'y', kind='action', summary='step3',
                                   scope={'op': 'step3'}, prompt='step3?')
        approvals.revoke(unused)
        with self.assertRaises(approvals.ApprovalDenied) as rev_exc:
            approvals.consume(unused, expected_kind='action', expected_scope={'op': 'step3'})
        self.assertEqual(rev_exc.exception.reason, 'revoked')
        with self.assertRaises(approvals.ApprovalDenied) as used_exc:
            approvals.revoke(step1)
        self.assertEqual(used_exc.exception.reason, 'already_used')

    def test_deferred_grant_concurrency_scope_mismatch_and_revoke(self):
        pending = PendingApprovals(self.root, 'test', cfg=SimpleNamespace(name='Peter', user_name='Lan'))
        budget_req = pending.add('补充预算', kind='budget', amount_cny='1.50',
                                 target={'activity': 'autonomy'})
        pending.decide(budget_req['id'], 'approved')
        # Scope mismatch (autonomy != glance) must not consume the grant.
        self.assertIsNone(pending.take_budget_grant(budget_req['id'], activity='glance'))

        # Concurrent consumption of the matching activity allows only one caller.
        with ThreadPoolExecutor(max_workers=4) as pool:
            got = list(pool.map(lambda _: pending.take_budget_grant(budget_req['id'], activity='autonomy'), range(4)))
        self.assertEqual([x for x in got if x is not None], [Decimal('1.50')])
        self.assertEqual(got.count(None), 3)

        # Revoking a pending or unused approved extra_wake disables it immediately.
        wake_req = pending.add('今天多醒一次', kind='extra_wake', dedupe_key='extra_wake')
        pending.decide(wake_req['id'], 'approved')
        today = datetime.now().astimezone().date().isoformat()
        self.assertEqual(pending.extra_wakes(today), 1)
        revoked = pending.revoke(wake_req['id'])
        self.assertEqual(revoked['status'], 'revoked')
        self.assertTrue(revoked['revoked'])
        self.assertEqual(pending.extra_wakes(today), 0)
        with self.assertRaises(UserError):
            pending.decide(wake_req['id'], 'approved')

    def _approval_hub(self):
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('Fictional persona', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text(CHARACTER, encoding='utf-8')
        cfg = load_character(self.root, 'test')
        store = Store(self.root / 'data')
        budget = Budget(store)
        chat = Chat(cfg, store, budget, Mock(return_value=('ok', 10, 10, 0)))
        activity = ActivityState(store.root / 'test' / 'resident-state.json')
        hub = Hub('Test', activity)
        hub.chat = chat

        return hub

    def test_cancelling_an_activation_retry_does_not_rewrite_consent_as_denial(self):
        hub = self._approval_hub()
        pending = hub.chat.pending_approvals
        pending_approvals.request(hub.chat, dict(kind='enable', setting='autonomy', summary='test', reason='fixture'))
        item = pending.pending_for('enable')
        write = approvals.write_items

        def fail_last(path, data):
            if path == pending.path and data['items'][-1]['status'] == 'approved':
                raise UserError('last write failed')
            write(path, data)

        with patch.object(approvals, 'write_items', side_effect=fail_last):
            with self.assertRaisesRegex(UserError, 'last write failed'):
                hub.decide_pending(dict(id=item['id'], decision='approved'))
        self.assertTrue(hub.activity.enabled())
        self.assertIn('activation not confirmed', pending.context())
        self.assertEqual(hub.decide_pending(dict(id=item['id'], decision='denied'))['status'], 'revoked')
        self.assertIn('current setting unchanged', pending.context())

    def test_switch_enable_stays_on_while_mcp_calls_keep_their_own_permission(self):
        hub = self._approval_hub()
        chat = hub.chat
        cfg, store, mcp = chat.cfg, chat.store, chat.mcp_services
        mcp.save({'enabled': True, 'services': [
            {'id': 'printer', 'enabled': False, 'command': 'fictional', 'permission': 'ask'}]})
        res = pending_approvals.request(chat, {
            'kind': 'enable', 'setting': 'mcp:printer', 'summary': '打开打印机', 'reason': '需要打印'})
        self.assertEqual(res[1], '成功')
        item = chat.pending_approvals.pending_for('enable')
        with patch('veil.tools.approvals.write_items', side_effect=UserError('save failed')), \
                patch.object(mcp, 'enable_service', wraps=mcp.enable_service) as enable:
            with self.assertRaisesRegex(UserError, 'save failed'):
                hub.decide_pending({'id': item['id'], 'decision': 'approved'})
            enable.assert_not_called()
        self.assertEqual(chat.pending_approvals.pending_for('enable')['id'], item['id'])
        disabled = {'enabled': False, 'services': [
            {'id': 'printer', 'enabled': False, 'command': 'fictional', 'permission': 'ask'}]}
        mcp.save(disabled)
        with self.assertRaisesRegex(UserError, '总开关'):
            hub.decide_pending({'id': item['id'], 'decision': 'approved'})
        reopened = PendingApprovals(store.root, cfg.id, cfg=cfg)
        self.assertFalse(reopened.pending_for('enable')['grant_used_at'])
        self.assertIn('activation not confirmed', reopened.context())
        mcp.save(dict(disabled, enabled=True))
        decided = hub.decide_pending({'id': item['id'], 'decision': 'approved'})
        self.assertTrue(decided['grant_used_at'])
        self.assertEqual(decided['uses_left'], 0)
        # Switch stays ON across repeated printer calls until Lan turns it off.
        fake_tool = SimpleNamespace(name='submit_print', description='print', inputSchema={'type': 'object'})
        ready = Future()
        ready.set_result(None)
        fake_worker = SimpleNamespace(
            retired=False, closing=SimpleNamespace(is_set=lambda: False),
            thread=SimpleNamespace(is_alive=lambda: True),
            ready=ready,
            tools=[fake_tool],
            call=Mock(return_value='printed'),
            close=lambda: None,
        )
        link = mcp._link('printer')
        link.worker = fake_worker
        link.report()
        self.assertEqual(mcp.invoke('mcp__printer__submit_print', {'text': '0'}, lambda _: 'n')[1], '被拒绝')
        for answer, expected in [('timeout', '已暂缓'), ('cancel', '已停止')]:
            self.assertEqual(mcp.invoke('mcp__printer__submit_print', {'text': '0'}, lambda _: answer)[1], expected)
        fake_worker.call.assert_not_called()
        approve = Mock(return_value='y')
        self.assertEqual(mcp.invoke('mcp__printer__submit_print', {'text': '1'}, approve)[1], '成功')
        self.assertEqual(mcp.invoke('mcp__printer__submit_print', {'text': '2'}, approve)[1], '成功')
        self.assertEqual(approve.call_count, 2)
        self.assertEqual(fake_worker.call.call_count, 2)

    def test_legacy_pending_approvals_readable_and_terminal_states_stay_locked(self):
        legacy_items = [
            {
                'id': 'leg-pending', 'prompt': '预算申请：查资料', 'run_id': 'r1',
                'status': 'pending', 'created_at': datetime.now().astimezone().isoformat(),
                'expires_at': (datetime.now().astimezone() + timedelta(hours=2)).isoformat(timespec='seconds'),
                'decided_at': '', 'kind': 'budget', 'amount_cny': '1.25',
                'target': {'activity': 'autonomy'}, 'dedupe_key': '', 'grant_used_at': '',
            },
            {
                'id': 'leg-used', 'prompt': '已用预算', 'run_id': 'r2',
                'status': 'approved', 'created_at': '2026-12-06T10:00:00+08:00',
                'expires_at': (datetime.now().astimezone() + timedelta(hours=2)).isoformat(timespec='seconds'),
                'decided_at': datetime.now().astimezone().isoformat(), 'kind': 'budget', 'amount_cny': '1.00',
                'target': {'activity': 'autonomy'}, 'dedupe_key': '', 'grant_used_at': '2026-12-07T01:00:00',
            },
            {
                'id': 'leg-denied', 'prompt': '已拒绝', 'run_id': 'r3',
                'status': 'denied', 'created_at': '2026-12-06T10:00:00+08:00',
                'expires_at': '2099-01-01T00:00:00+00:00',
                'decided_at': '2026-12-06T10:05:00+08:00', 'kind': 'budget', 'amount_cny': '1.00',
                'target': {'activity': 'autonomy'}, 'dedupe_key': '', 'grant_used_at': '',
            },
            {
                'id': 'leg-expired', 'prompt': '已过期', 'run_id': 'r4',
                'status': 'pending', 'created_at': '2020-01-01T00:00:00+00:00',
                'expires_at': '2020-01-02T00:00:00+00:00',
                'decided_at': '', 'kind': 'budget', 'amount_cny': '1.00',
                'target': {'activity': 'autonomy'}, 'dedupe_key': '', 'grant_used_at': '',
            },
        ]
        pending = PendingApprovals(self.root, 'test', cfg=SimpleNamespace(name='Peter', user_name='Lan'))
        pending.path.parent.mkdir(parents=True, exist_ok=True)
        pending.path.write_text(json.dumps({'version': 1, 'items': legacy_items}), encoding='utf-8')

        listed = pending.list()
        self.assertEqual(listed['pending'], 1)
        self.assertIsNone(pending.take_budget_grant('leg-used', activity='autonomy'))
        self.assertIsNone(pending.take_budget_grant('leg-denied', activity='autonomy'))
        self.assertIsNone(pending.take_budget_grant('leg-expired', activity='autonomy'))
        pending.decide('leg-pending', 'approved')
        self.assertEqual(pending.take_budget_grant('leg-pending', activity='autonomy'), Decimal('1.25'))
        self.assertIsNone(pending.take_budget_grant('leg-pending', activity='autonomy'))


if __name__ == '__main__':
    unittest.main()
