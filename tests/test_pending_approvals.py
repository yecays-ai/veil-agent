
from types import SimpleNamespace
from datetime import datetime, timedelta
from unittest.mock import patch
import tempfile
import unittest
from pathlib import Path

from veil.core.agent_types import UserError
from veil.tools.pending_approvals import PendingApprovals


class PendingApprovalsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pending = PendingApprovals(self.root, 'test', cfg=SimpleNamespace(name='Peter', user_name='Lan'))

    def test_bad_approval_file_is_not_overwritten_by_a_new_request(self):
        self.pending.path.parent.mkdir(parents=True)
        original = b'{"items":'
        self.pending.path.write_bytes(original)
        with self.assertRaises(UserError):
            self.pending.add('A new request', 'run-1')
        self.assertEqual(self.pending.path.read_bytes(), original)

    def test_atomic_replace_failure_leaves_previous_approval_readable(self):
        existing = self.pending.add('First request', 'run-1')
        before = self.pending.path.read_bytes()
        with patch('veil.tools.approvals.os.replace', side_effect=OSError('replace refused')):
            with self.assertRaises(UserError):
                self.pending.add('Second request', 'run-2')
        self.assertEqual(self.pending.path.read_bytes(), before)
        self.assertEqual(self.pending.list()['pending'], 1)
        self.assertEqual(self.pending.decide(existing['id'], 'approved')['status'], 'approved')
        self.assertFalse(list(self.pending.path.parent.glob('*.tmp')))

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

    def test_all_pending_survive_many_decided(self):
        for index in range(25):
            item = self.pending.add(f'old {index}')
            self.pending.decide(item['id'], 'denied')
        pending = self.pending.add('important pending')
        items = self.pending.list()['items']
        self.assertIn(pending['id'], [item['id'] for item in items])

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

    def test_expired_is_not_pending(self):
        item = self.pending.add('old request')
        item['expires_at'] = '2000-01-01T00:00:00+00:00'
        self.pending.path.parent.mkdir(parents=True, exist_ok=True)
        self.pending.path.write_text(__import__('json').dumps({'version': 1, 'items': [item]}), encoding='utf-8')
        self.assertEqual(self.pending.list()['pending'], 0)
        with self.assertRaises(UserError):
            self.pending.decide(item['id'], 'denied')

    def test_expired_request_stays_in_history_without_context_injection(self):
        item = self.pending.add('已过期的申请')
        later = datetime.now().astimezone() + timedelta(days=30)
        with patch('veil.tools.pending_approvals._now', return_value=later):
            self.assertEqual(self.pending.list()['items'][0]['status'], 'expired')
            self.assertEqual(self.pending.timeline(''), [])
            self.assertEqual(self.pending.context(), '')
        reopened = PendingApprovals(self.root, 'test', cfg=SimpleNamespace(name='Peter', user_name='Lan'))
        saved, = reopened.list()['items']
        self.assertEqual((saved['id'], saved['status']), (item['id'], 'expired'))
        self.assertEqual(reopened.timeline(''), [])
        self.assertEqual(reopened.wake_offer(), ('', ()))
