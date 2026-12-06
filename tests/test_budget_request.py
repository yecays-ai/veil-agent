"""B1 2.2: Peter's one-off requests, grants and the existing pending-decisions card."""
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from veil.autonomy.autonomy import AutonomyController
from veil.core.agent_types import BudgetExceeded
from veil.core.veil_agent import ActivityState, Budget, Chat, Store, load_character
from veil.server.web_agent import Hub
from veil.tools import tool_groups
from veil.tools.pending_approvals import PendingApprovals
from veil.tools.tools_agent import AUTONOMY_DIRECT, tool_policy


CHARACTER = '''name = "Test"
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


def make_character(root):
    (root / 'characters' / 'test').mkdir(parents=True)
    (root / 'persona').mkdir()
    (root / 'persona' / 'test.md').write_text('Fictional persona', encoding='utf-8')
    (root / 'characters' / 'test' / 'character.toml').write_text(CHARACTER, encoding='utf-8')
    return load_character(root, 'test')


class ApprovalBindingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.approvals = PendingApprovals(Path(self.temp.name), 'test')

    def test_budget_grant_is_bound_to_one_activity_and_used_once(self):
        item = self.approvals.add('预算申请 A', kind='budget', amount_cny='1.00',
                                  target={'activity': 'autonomy'})
        self.approvals.decide(item['id'], 'approved')
        self.assertIsNone(self.approvals.take_budget_grant('glance'))
        self.assertEqual(self.approvals.take_budget_grant('autonomy'), Decimal('1.00'))
        self.assertIsNone(self.approvals.take_budget_grant('autonomy'))

    def test_action_grant_only_covers_the_approved_deferred_prompt(self):
        approved = self.approvals.add('Peter 想把内容写到 A（新文件）。同意吗？y/N ', kind='action')
        other = self.approvals.add('Peter 想把内容写到 B（新文件）。同意吗？y/N ', kind='action')
        self.approvals.decide(approved['id'], 'approved')
        self.assertTrue(self.approvals.use_action_grant('Peter 想把内容写到 A（新文件）。同意吗？y/N '))
        self.assertFalse(self.approvals.use_action_grant('Peter 想把内容写到 A（新文件）。同意吗？y/N '))
        self.assertFalse(self.approvals.use_action_grant('Peter 想把内容写到 B（新文件）。同意吗？y/N '))

    def test_denied_or_legacy_items_grant_nothing(self):
        legacy = self.approvals.add('旧条目')
        self.approvals.decide(legacy['id'], 'denied')
        self.assertFalse(self.approvals.use_action_grant('旧条目'))
        self.assertIsNone(self.approvals.take_budget_grant('autonomy'))
        self.assertEqual(self.approvals.list()['pending'], 0)

    def test_same_open_gap_is_asked_once_but_a_new_gap_can_ask_again(self):
        first = self.approvals.add('自主活动预算不足 ¥1.00', kind='budget', amount_cny='1.00',
                                   target={'activity': 'autonomy'}, dedupe_key='gap-1.00')
        again = self.approvals.add('自主活动预算不足 ¥1.00', kind='budget', amount_cny='1.00',
                                   target={'activity': 'autonomy'}, dedupe_key='gap-1.00')
        self.assertEqual(first['id'], again['id'])
        self.approvals.decide(first['id'], 'approved')
        self.approvals.take_budget_grant('autonomy')
        fresh = self.approvals.add('自主活动预算不足 ¥1.00', kind='budget', amount_cny='1.00',
                                   target={'activity': 'autonomy'}, dedupe_key='gap-1.00')
        self.assertNotEqual(first['id'], fresh['id'])


class BudgetGrantSpendTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = make_character(self.root)
        self.store = Store(self.root / 'data')
        self.budget = Budget(self.store)

    def test_grant_raises_the_day_limit_only_inside_the_matching_turn(self):
        messages = [{'role': 'user', 'content': 'hi'}]
        self.budget.daily = Decimal('0.0001')
        with self.assertRaises(BudgetExceeded):
            self.budget.reserve(self.cfg, messages=messages)
        with self.budget.granted(Decimal('1.00')):
            self.budget.reserve(self.cfg, messages=messages)
        with self.assertRaises(BudgetExceeded):
            self.budget.reserve(self.cfg, messages=messages)
        self.assertEqual(self.cfg.autonomy['daily_budget_cny'], Decimal('2'))


class AutonomyBudgetRequestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = make_character(self.root)
        self.store = Store(self.root / 'data')
        self.model = Mock(return_value=('ok', 100, 30, 0))
        self.budget = Budget(self.store)
        self.chat = Chat(self.cfg, self.store, self.budget, self.model)
        self.activity = ActivityState(self.store.root / 'test' / 'resident-state.json')
        self.activity.set(True)
        self.hub = Hub('Test', self.activity)
        self.hub.chat = self.chat
        self.controller = AutonomyController(self.chat, self.hub)

    def test_wake_shortfall_requests_once_then_an_approved_grant_lets_one_wake_run(self):
        self.budget.daily = Decimal('0.002')
        self.controller.run()
        self.assertEqual(self.controller.rows[-1]['result'], '搁置')
        pending = [item for item in self.chat.pending_approvals.list()['items']
                   if item['status'] == 'pending']
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]['kind'], 'budget')
        self.assertGreater(Decimal(pending[0]['amount_cny']), 0)
        # The same open gap is not asked twice.
        self.controller._request_budget_approval()
        self.assertEqual(len([item for item in self.chat.pending_approvals.list()['items']
                              if item['status'] == 'pending']), 1)
        self.chat.pending_approvals.decide(pending[0]['id'], 'approved')
        calls_before = self.model.call_count
        self.controller.run()
        self.assertGreater(self.model.call_count, calls_before)
        self.assertNotEqual(self.controller.rows[-1]['result'], '失败')
        self.assertIsNone(self.chat.pending_approvals.take_budget_grant('autonomy'))
        # The long-term setting and activity state are unchanged.
        self.assertEqual(self.cfg.autonomy['daily_budget_cny'], Decimal('2'))
        self.assertNotIn('autonomy', self.activity.snapshot())

    def test_approved_action_is_allowed_once_and_other_actions_still_ask(self):
        approvals = self.chat.pending_approvals
        item = approvals.add('Peter 想把内容写到 A（新文件）。同意吗？y/N ', kind='action')
        approvals.decide(item['id'], 'approved')
        self.assertEqual(self.controller._capture_approval(
            'Peter 想把内容写到 A（新文件）。同意吗？y/N '), 'y')
        self.assertNotEqual(self.controller._capture_approval(
            'Peter 想把内容写到 A（新文件）。同意吗？y/N '), 'y')
        self.assertNotEqual(self.controller._capture_approval(
            'Peter 想把内容写到 B（新文件）。同意吗？y/N '), 'y')

    def test_request_approval_tool_records_budget_and_action_requests(self):
        budget_state = self.chat._request_approval({
            'kind': 'budget', 'amount_cny': 1.5, 'summary': '做一次网页研究',
            'reason': '需要一次额外检索', 'activity': 'autonomy'})
        self.assertEqual(budget_state[1], '成功')
        items = self.chat.pending_approvals.list()['items']
        item = next(row for row in items if row.get('kind') == 'budget')
        self.assertEqual(Decimal(item['amount_cny']), Decimal('1.5'))
        self.assertEqual(item['target'], {'activity': 'autonomy'})
        action_state = self.chat._request_approval({
            'kind': 'action', 'summary': '保存一份桌面文件', 'reason': '这是最终产物'})
        self.assertEqual(action_state[1], '成功')
        self.assertTrue(any(row.get('kind') == 'action'
                            for row in self.chat.pending_approvals.list()['items']))
        invalid = self.chat._request_approval({'kind': 'other', 'summary': 'x', 'reason': 'y'})
        self.assertEqual(invalid[1], '被拒绝')


class PermissionMergeTests(unittest.TestCase):
    def test_old_desktop_buckets_are_merged_without_opening_anything(self):
        self.assertEqual(tool_policy('desktop_read_text_file'), 'desktop_read')
        self.assertEqual(tool_policy('desktop_read_image'), 'desktop_read')
        self.assertEqual(tool_policy('desktop_create_file'), 'desktop_control')
        self.assertEqual(tool_policy('windows_launch'), 'desktop_control')
        # Permission semantics that are not a desktop bucket stay exactly as before.
        self.assertEqual(tool_policy('write_file'), 'ask')
        self.assertEqual(tool_policy('edit_file'), 'workspace')
        self.assertEqual(tool_policy('run_lab_python'), 'lab')
        for name in ('desktop_read_text_file', 'desktop_create_file', 'windows_launch'):
            self.assertNotIn(tool_policy(name), {'desktop_file_read', 'desktop_create'})
        self.assertIn('request_approval', AUTONOMY_DIRECT)
        self.assertIn('request_approval', tool_groups.GROUP_TOOL_NAMES['self'])


if __name__ == '__main__':
    unittest.main()
