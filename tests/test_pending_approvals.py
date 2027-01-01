
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from veil.core.agent_types import UserError
from veil.tools.pending_approvals import PendingApprovals, request


class PendingApprovalsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pending = PendingApprovals(self.root, 'test', cfg=SimpleNamespace(name='Peter', user_name='Lan'))

    def test_action_keeps_one_complete_explanation_without_granting_execution(self):
        chat = SimpleNamespace(pending_approvals=self.pending, bg=None)
        reason = '请看看' * 301
        self.assertEqual(request(chat, {'kind': 'action', 'reason': reason})[1], '成功')
        item, = self.pending.list()['items']
        self.assertIn(reason, item['prompt'])
        self.assertEqual(self.pending.decide(item['id'], 'approved')['uses_left'], 0)

    def test_long_budget_reasons_cannot_hide_which_request_was_approved(self):
        chat = SimpleNamespace(pending_approvals=self.pending, bg=None)
        for amount, activity, decision in [(1, 'chat', 'approved'), (2, 'autonomy', 'denied')]:
            text, _, _ = request(chat, dict(kind='budget', amount_cny=amount, activity=activity, reason='同' * 610))
            key = self.pending.pending_for('budget', activity)['id']
            self.assertIn(key, text)
            self.pending.decide(key, decision)
        approved, denied = self.pending.context().splitlines()[-2:]
        self.assertRegex(approved, 'approved.*¥1.*聊天')
        self.assertRegex(denied, 'denied.*¥2.*自主活动')

    def test_bad_approval_file_is_not_overwritten_by_a_new_request(self):
        self.pending.path.parent.mkdir(parents=True)
        original = b'{"items":'
        self.pending.path.write_bytes(original)
        with self.assertRaises(UserError):
            self.pending.add('A new request', 'run-1')
        self.assertEqual(self.pending.path.read_bytes(), original)

    @unittest.skipIf(os.name == 'nt', 'POSIX file mode')
    def test_approval_file_is_private(self):
        self.pending.add('First request', 'run-1')
        self.assertEqual(self.pending.path.stat().st_mode & 0o777, 0o600)

    def test_atomic_replace_failure_leaves_previous_approval_readable(self):
        existing = self.pending.add('First request', 'run-1')
        before = self.pending.path.read_bytes()
        with patch('veil.paths.os.replace', side_effect=OSError('replace refused')):
            with self.assertRaises(UserError):
                self.pending.add('Second request', 'run-2')
        self.assertEqual(self.pending.path.read_bytes(), before)
        self.assertEqual(self.pending.list()['pending'], 1)
        self.assertEqual(self.pending.decide(existing['id'], 'approved')['status'], 'approved')
        self.assertFalse(list(self.pending.path.parent.glob('*.tmp')))

    def test_autonomous_decision_does_not_claim_a_live_execution_grant(self):
        from veil.tools import approvals

        grant = approvals.ask_now(lambda prompt: approvals.capture_deferred_action(self.pending, prompt),
                                  kind='action', summary='test', scope={'op': 'test'}, prompt='Test?')
        self.assertEqual(approvals.refusal(grant.reason, None, '')[1], '已暂缓')
        item, = self.pending.list()['items']
        decided = self.pending.decide(item['id'], 'approved')
        self.assertEqual(decided['uses_left'], 0)
        self.assertIn('not executed', self.pending.wake_offer()[0])
        self.assertIn('尚未执行', self.pending.timeline_row(decided, decision=True)['content'])

    def test_revocation_after_delivery_is_a_new_decision(self):
        key = self.pending.add('Extra budget', kind='budget', amount_cny='2', target={'activity': 'chat'})['id']
        self.pending.decide(key, 'approved')
        stale = self.pending.context()
        now = datetime.now().astimezone()
        with patch('veil.tools.pending_approvals._now', return_value=now + timedelta(minutes=2)):
            self.pending.revoke(key)
        self.pending.confirm_delivery([{'content': stale}])
        self.assertIn('revoked', self.pending.wake_offer()[0])
        self.assertIn('撤销', self.pending.timeline(now.isoformat())[0]['content'])

    def test_add_list_decide_and_context(self):
        item = self.pending.add('Peter 想保存 note.txt 到桌面。', 'run-1')
        self.assertEqual(item['status'], 'pending')
        listed = self.pending.list()
        self.assertEqual(listed['pending'], 1)
        self.assertIn('waiting for Lan', self.pending.wake_offer()[0])
        decided = self.pending.decide(item['id'], 'approved')
        self.assertEqual(decided['status'], 'approved')
        context, shown = self.pending.wake_offer()
        self.assertIn('Lan approved', context)
        self.assertIn('Lan approved', self.pending.wake_offer()[0])  # still not delivered
        self.pending.mark_told(shown)
        self.assertEqual(self.pending.wake_offer(), ('', ()))
        with self.assertRaises(UserError):
            self.pending.decide(item['id'], 'approved')

    def test_action_retains_complete_review_text_without_expanding_wake_context(self):
        for kind in ('', 'action'):
            prompt = f'Publish ({kind}):\n' + ' a' * 400 + '\nEND OF CONTENT'
            item = self.pending.add(prompt, 'wake-1', kind=kind)
            self.assertEqual(item['kind'], 'action')
            self.assertEqual(next(row['prompt'] for row in self.pending.list()['items'] if row['id'] == item['id']), prompt)
            self.assertIn('END OF CONTENT', self.pending.timeline_row(item)['content'])
            self.assertNotIn('END OF CONTENT', self.pending.wake_offer()[0])

    def test_denied_budget_gap_is_not_requested_after_restart_or_midnight(self):
        params = {'kind': 'budget', 'amount_cny': '0.20', 'target': {'activity': 'autonomy'}}
        key = 'autonomy-budget-1/3/10:0.20'
        item = self.pending.add('initial', 'wake-1', dedupe_key=key, **params)
        self.pending.decide(item['id'], 'denied')
        reopened = PendingApprovals(self.root, 'test', cfg=SimpleNamespace(name='Peter', user_name='Lan'))
        with patch('veil.tools.pending_approvals._now', return_value=datetime.now().astimezone() + timedelta(days=1)):
            declined = reopened.add('same gap tomorrow', 'wake-2', dedupe_key=key, **params)
            self.assertEqual(declined['id'], item['id'])
            self.assertEqual(declined['status'], 'denied')
            self.assertIsNone(reopened.pending_for('budget', 'autonomy'))
            new = reopened.add('changed authorized cap', 'wake-3', dedupe_key='autonomy-budget-2/3/10:0.20', **params)
            self.assertEqual(new['status'], 'pending')

    def test_confirm_only_the_decisions_in_the_offer(self):
        items = [self.pending.add(f'note {i}') for i in range(7)]
        for item in items[:6]:
            self.pending.decide(item['id'], 'denied')
        _, shown = self.pending.wake_offer()
        self.pending.decide(items[-1]['id'], 'approved')
        self.pending.mark_told(shown)
        text, remaining = self.pending.wake_offer()
        self.assertEqual(remaining, tuple(item['id'] for item in items[5:]))
        self.assertIn('Lan denied: "note 5"', text)
        self.assertIn('Lan approved: "note 6"', text)

    def test_duplicate_pending_is_not_added_twice(self):
        a = self.pending.add('same prompt')
        b = self.pending.add('same prompt')
        self.assertEqual(a['id'], b['id'])
        self.assertEqual(len(self.pending.list()['items']), 1)

    def test_full_store_keeps_unresolved_requests_and_decisions(self):
        from unittest.mock import patch

        with patch('veil.tools.pending_approvals.MAX_ITEMS', 2):
            pending = self.pending.add('still waiting')
            decided = self.pending.add('decision not sent yet')
            self.pending.decide(decided['id'], 'approved')
            with self.assertRaises(UserError):
                self.pending.add('new request')
            self.assertEqual({r['id'] for r in self.pending.list()['items']}, {pending['id'], decided['id']})
            self.pending.mark_told((decided['id'],))
            self.pending.add('new request')
            self.assertEqual(self.pending.list()['pending'], 2)

    def test_telling_the_role_does_not_spend_an_approved_budget(self):
        with patch('veil.tools.pending_approvals.MAX_ITEMS', 2):
            grant = self.pending.add('budget', kind='budget', target={'activity': 'chat'}, amount_cny='1')
            old = self.pending.add('old')
            for item in (grant, old):
                self.pending.decide(item['id'], 'approved')
                self.pending.mark_told((item['id'],))
            self.pending.add('new')
            self.assertEqual(self.pending.next_budget_grant('chat')['id'], grant['id'])
            self.assertEqual(self.pending.take_next_budget_grant(lambda: False, activity='chat'), 1)
            self.assertIsNone(self.pending.next_budget_grant('chat'))

    def test_expired_request_stays_in_history_without_context_injection(self):
        item = self.pending.add('已过期的申请')
        later = datetime.now().astimezone() + timedelta(days=30)
        with patch('veil.tools.pending_approvals._now', return_value=later):
            self.assertEqual(self.pending.list()['items'][0]['status'], 'expired')
            self.assertEqual(self.pending.list()['pending'], 0)
            with self.assertRaises(UserError):
                self.pending.decide(item['id'], 'denied')
            self.assertEqual(self.pending.timeline(''), [])
            self.assertEqual(self.pending.context(), '')
        reopened = PendingApprovals(self.root, 'test', cfg=SimpleNamespace(name='Peter', user_name='Lan'))
        saved, = reopened.list()['items']
        self.assertEqual((saved['id'], saved['status']), (item['id'], 'expired'))
        self.assertEqual(reopened.timeline(''), [])
        self.assertEqual(reopened.wake_offer(), ('', ()))
