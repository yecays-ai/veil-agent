from tests.chat_fixture import write_character
from veil.chat.turn import BackgroundContext

"""B1 2.2: Peter's one-off requests, grants and the existing pending-decisions card."""
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from veil.autonomy.autonomy import AutonomyController
from veil.core.agent_types import BudgetExceeded, RequestNotSent
from veil.core.veil_agent import ActivityState, Budget, Chat, Store
from veil.server.web_agent import Hub
from veil.tools import approvals, pending_approvals
from veil.tools.approvals import read_items
from veil.tools.pending_approvals import PendingApprovals


def make_character(root):
    return write_character(
        root,
        persona='Fictional persona',
        config='[autonomy]\ninterval_minutes = 1\ndaily_max_runs = 5\ndaily_budget_cny = "2"',
    )


class ApprovalBindingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.approvals = PendingApprovals(Path(self.temp.name), 'test')

    def test_budget_grant_is_bound_to_one_activity_and_used_once(self):
        item = self.approvals.add('预算申请 A', kind='budget', amount_cny='1.00',
                                  target={'activity': 'autonomy'})
        self.approvals.decide(item['id'], 'approved')
        self.assertIsNone(self.approvals.take_budget_grant('other-id'))
        self.assertIsNone(self.approvals.take_budget_grant(item['id']))
        self.assertEqual(self.approvals.take_budget_grant(item['id'], activity='autonomy'), Decimal('1.00'))
        self.assertIsNone(self.approvals.take_budget_grant(item['id'], activity='autonomy'))

    def test_invalid_budget_amount_does_not_consume_approval(self):
        item = self.approvals.add('invalid budget', kind='budget', amount_cny='NaN',
                                  target={'activity': 'autonomy'})
        self.approvals.decide(item['id'], 'approved')
        self.assertIsNone(self.approvals.take_budget_grant(item['id'], activity='autonomy'))
        self.assertEqual(read_items(self.approvals.path)['items'][0]['uses_left'], 1)

    def test_same_open_gap_is_asked_once_but_a_new_gap_can_ask_again(self):
        first = self.approvals.add('自主活动预算不足 ¥1.00', kind='budget', amount_cny='1.00',
                                   target={'activity': 'autonomy'}, dedupe_key='gap-1.00')
        again = self.approvals.add('自主活动预算不足 ¥1.00', kind='budget', amount_cny='1.00',
                                   target={'activity': 'autonomy'}, dedupe_key='gap-1.00')
        self.assertEqual(first['id'], again['id'])
        self.approvals.decide(first['id'], 'approved')
        self.approvals.take_budget_grant(first['id'], activity='autonomy')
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

    def test_tight_activity_and_module_limits_use_the_same_conservative_input_as_reservation(self):
        messages = [{'role': 'user', 'content': 'x' * 1000}]
        fit = dict(messages=messages, tools=None)
        limit = Decimal('0.0019')
        self.assertEqual(self.budget.fit_request(self.cfg, 50, **fit)[0], 50)
        self.assertEqual(self.budget.fit_request(self.cfg, 50, remaining_cny=limit, **fit)[0], 0)
        for activity in (self.budget.autonomous, self.budget.glancing):
            with activity(self.cfg.id, limit):
                self.assertEqual(self.budget.fit_request(self.cfg, 50, **fit)[0], 0)
        self.budget.daily = Decimal('0.003')
        output, inputs = self.budget.fit_request(self.cfg, 50, **fit)
        self.assertGreater(output, 0)
        self.assertGreaterEqual(inputs, 1000)
        self.assertLessEqual(Decimal(inputs * 2 + output * 8) / 1000000, self.budget.daily)

    def test_concurrent_background_call_cannot_spend_inflight_input_margin(self):
        from concurrent.futures import ThreadPoolExecutor

        self.budget.daily = Decimal('0.0124')
        translator = Mock(return_value=('done', 1200, 30, 0))

        def send(model, size, category):
            messages = [{'role': 'user', 'content': 'x' * size}]
            return self.budget.request_model(self.cfg, model, messages, category=category, accounting=category)

        def summarize(*args, **kwargs):
            # The first request has been sent but has not reported its usage yet.
            with ThreadPoolExecutor(max_workers=1) as pool, self.assertRaises(BudgetExceeded):
                pool.submit(send, translator, 1800, 'translation').result(timeout=5)
            return 'done', 5550, 30, 0

        send(summarize, 8500, 'experience_memory')
        translator.assert_not_called()
        self.assertEqual(Budget(Store(self.store.root)).totals(), (Decimal('0.01134'), Decimal('0.01134'), 0))

    def test_output_fit_does_not_mix_expired_and_current_periods(self):
        old, new = '2026-11-30T23:59:59+08:00', '2026-12-01T00:00:00+08:00'
        self.budget.daily = self.budget.monthly = self.budget.autonomy_daily = Decimal(0)
        self.budget.clock = lambda: old
        messages = [{'role': 'user', 'content': 'hi'}]
        with self.budget.autonomous(self.cfg.id), self.budget.granted(Decimal('1')):
            self.budget.clock = Mock(side_effect=[old, new])
            self.assertEqual(self.budget.fit_request(self.cfg, 20, messages=messages, tools=None)[0], 20)
            self.assertEqual(self.budget.fit_request(self.cfg, 20, messages=messages, tools=None)[0], 0)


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

    def _approved_budget(self, activity, prompt=None):
        item = self.chat.pending_approvals.add(prompt or activity, kind='budget', amount_cny='1',
                                              target={'activity': activity})
        self.hub.decide_pending({'id': item['id'], 'decision': 'approved'})
        return item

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
        approvals.request_autonomy_budget_shortfall(self.controller)
        self.assertEqual(len([item for item in self.chat.pending_approvals.list()['items']
                              if item['status'] == 'pending']), 1)
        calls_before = self.model.call_count
        decision = self.hub.decide_pending({'id': pending[0]['id'], 'decision': 'approved'})
        self.assertEqual(decision['uses_left'], 1)
        self.assertTrue(self.hub.input_coordinator.is_empty())
        self.assertEqual(self.model.call_count, calls_before)
        self.assertTrue(any(row.get('message_id') == 'approval:' + pending[0]['id'] + ':decision'
                            for row in self.hub.events_after(0)))

        # The scheduled activity, not the approval receipt, can spend its own grant.
        self.controller.run()
        self.assertGreater(self.model.call_count, calls_before)
        self.assertIsNone(self.chat.pending_approvals.take_budget_grant(pending[0]['id'], activity='autonomy'))
        # The long-term setting and activity state are unchanged.
        self.assertEqual(self.cfg.autonomy['daily_budget_cny'], Decimal('2'))
        self.assertNotIn('autonomy', self.activity.snapshot())

    def test_grants_cover_only_the_requested_activity_not_the_receipt(self):
        from veil.tools.user_notices import deliver
        self.budget.daily = self.budget.monthly = Decimal('0.000001')
        for scope in ('glance', 'chat'):
            row = self.chat.pending_approvals.add(scope, kind='budget', amount_cny='1',
                                                  target={'activity': scope})
            decision = self.hub.decide_pending({'id': row['id'], 'decision': 'approved'})
            self.assertTrue(self.hub.input_coordinator.is_empty())
            deliver(self.chat, decision, Mock())
            self.model.assert_not_called()
        self.chat.send('ordinary chat')
        self.assertEqual(self.model.call_count, 1)
        self.assertEqual(self.budget.current_grant(), 0)
        with self.assertRaises(BudgetExceeded):
            self.chat.send('not approved twice')
        self.assertEqual(self.model.call_count, 1)
        from veil.autonomy.glance import GlanceController
        glance = GlanceController(self.chat, self.hub)
        self.budget.glance_daily = 0
        self.assertTrue(glance._budget_available()[1])
        self.chat.bg = BackgroundContext(glance_steps=4)
        with self.budget.glancing(self.chat.cfg.id):
            self.chat.send('look', persist_user=False, autonomy=True)
        self.assertEqual(self.model.call_count, 2)
        glance.invalidate_budget_cache()
        self.assertFalse(glance._budget_available()[1])
        self.assertEqual(self.budget.totals()[2], 0)

    def test_approved_amount_is_not_duplicated_or_carried_over_to_next_day(self):
        self.budget.clock = lambda: '2026-10-31T23:59:00+08:00'
        with self.budget.granted(1), self.budget.granted(1):
            self.assertEqual(self.budget.current_grant(), 1)
            self.budget.clock = lambda: '2026-11-01T00:01:00+08:00'
            self.assertEqual(self.budget.current_grant(), 0)

    def test_autonomy_budget_denial_keeps_receipt_without_model_request(self):
        from veil.tools.user_notices import deliver
        item = self.chat.pending_approvals.add('自主活动预算审批', kind='budget', amount_cny='1',
                                              target={'activity': 'autonomy'})
        decision = self.hub.decide_pending({'id': item['id'], 'decision': 'denied'})
        self.assertTrue(self.hub.input_coordinator.is_empty())
        deliver(self.chat, decision, Mock())  # An already queued receipt is also inert.
        self.model.assert_not_called()
        self.assertIsNone(self.chat.pending_approvals.take_budget_grant(item['id'], activity='autonomy'))

    def test_chat_and_glance_grants_survive_requests_that_never_leave(self):
        self.budget.daily = self.budget.monthly = Decimal('0.000001')
        for activity in ('chat', 'glance'):
            self.chat.bg = BackgroundContext(glance_steps=4) if activity == 'glance' else None
            approved = self._approved_budget(activity)
            self.chat.user_stop.set()
            self.model.side_effect = RequestNotSent('fixture rejected before sending')
            with self.assertRaises(RequestNotSent):
                self.chat.send('First attempt')
            self.assertEqual(self.chat.pending_approvals.next_budget_grant(activity)['id'], approved['id'])
            self.model.side_effect = None
            self.assertEqual(self.chat.send('Second attempt', persist_user=False), 'ok')
            self.assertIsNone(self.chat.pending_approvals.next_budget_grant(activity))

    def test_zero_cost_request_does_not_consume_a_money_grant(self):
        from dataclasses import replace

        cfg = replace(self.cfg, provider={**self.cfg.provider, 'billing': 'subscription', 'input_cny_per_million': Decimal(0),
                                          'output_cny_per_million': Decimal(0), 'cached_input_cny_per_million': Decimal(0)})
        approvals = self.chat.pending_approvals
        messages = [{'role': 'user', 'content': 'hello'}]
        for activity in ('chat', 'glance'):
            approved = self._approved_budget(activity)
            paid_hold, paid_amount = self.budget.reserve(self.cfg, messages=messages)
            self.assertGreater(paid_amount, 0)
            with approvals.grant_for_turn(self.budget, activity):
                subscription_hold, amount = self.budget.reserve(cfg, messages=messages, hold=paid_hold)
                self.assertEqual(amount, 0)
                self.assertNotEqual(subscription_hold, paid_hold)
                self.budget.mark_dispatched(subscription_hold)
                self.budget.settle(subscription_hold, cfg, 100, 30, 0)
                self.budget.request_model(cfg, self.model, messages, category=activity, accounting='fixture')
            self.assertEqual(approvals.next_budget_grant(activity)['id'], approved['id'])
        with self.chat.background_turn('fixture-free-wake'):
            self.budget.request_model(cfg, self.model, messages, category='autonomy', accounting='fixture')
        self.assertFalse(self.budget.wake_paid_dispatched(cfg.id, 'fixture-free-wake'))
        self.assertEqual(self.budget.totals(), (0, 0, 0))

    def test_subscription_chat_autonomy_and_glance_run_at_zero_or_exhausted_cash_without_using_grants(self):
        from veil.autonomy.glance import GlanceController
        from veil.core.model_settings import PLAN_PROTOCOL, PLAN_URL

        models = self.cfg.models
        with patch('veil.core.chatgpt_plan.connected', return_value=True):
            view = models.save({'builtin_overrides': {'fake': {'billing': 'subscription'}}, 'endpoints': [
                {'name': 'gift', 'base_url': 'https://api.deepseek.com/v1', 'key': 'fake'},
                {'name': 'plan', 'base_url': PLAN_URL, 'auth': PLAN_PROTOCOL}], 'models': []})
            endpoints = view['endpoints']
            view = models.save({'endpoints': endpoints, 'models': [
                {'endpoint': ep['id'], 'model': ep['name'], 'billing': 'subscription'} for ep in endpoints]})
            ids = ['builtin:fake', *(m['id'] for m in view['models'] if not m['builtin'])]
            glance = GlanceController(self.chat, self.hub, clock=Mock())
            glance._observe = Mock(return_value=({'application': 'fixture'}, 'Fictional window.', None))
            glance.should_yield = lambda: False
            grants = {activity: self._approved_budget(activity) for activity in ('chat', 'autonomy', 'glance')}
            for exhausted in (False, True):
                if exhausted:
                    self.budget.daily = self.budget.monthly = self.budget.autonomy_daily = self.budget.glance_daily = Decimal(10)
                    for category in ('autonomy', 'glance'):
                        held = self.budget.reserve_amount(self.cfg.id, 'earlier-paid', Decimal(1), 'fixture', category=category)
                        self.budget.settle_estimate(held)
                cap = Decimal(1 if exhausted else 0)
                self.budget.daily = self.budget.monthly = self.budget.autonomy_daily = self.budget.glance_daily = cap
                before = self.budget.totals()
                for mid in ids:
                    with self.subTest(model=mid, exhausted=exhausted):
                        for role in ('peter', 'autonomy', 'glance'):
                            models.use(role, mid)
                        calls_before = self.model.call_count
                        self.assertEqual(self.chat.send('fixture hello'), 'ok')
                        self.controller.run()
                        self.assertNotEqual(self.controller.rows[-1]['result'], '失败')
                        self.assertNotEqual(self.controller.rows[-1]['result'], '搁置')
                        self.assertTrue(glance._budget_available()[1])
                        glance.run()
                        self.assertEqual(self.store.read(glance.last_path)[-1]['activity']['result'], '完成')
                        self.assertEqual(self.model.call_count - calls_before, 3)
                        self.assertEqual(self.budget.totals(), before)
                        for activity, grant in grants.items():
                            self.assertEqual(self.chat.pending_approvals.next_budget_grant(activity)['id'], grant['id'])
            dispatches = [r for r in self.store.read('costs.jsonl') if r['type'] == 'dispatch']
            self.assertEqual(len(dispatches), 18)
            self.assertTrue(all('grant_claim' not in row for row in dispatches))

    def test_late_connection_refusal_returns_only_an_unused_grant(self):
        from concurrent.futures import Future

        approvals = self.chat.pending_approvals
        approved = self._approved_budget('chat')
        for previous_dispatch in (False, True):
            late = Future()
            with approvals.grant_for_turn(self.budget, 'chat'):
                if previous_dispatch:
                    prior, _ = self.budget.reserve(self.cfg)
                    self.budget.mark_dispatched(prior)
                    self.budget.settle(prior, self.cfg, 100, 25, 0)
                current, _ = self.budget.reserve(self.cfg)
                self.budget.mark_dispatched(current)
                self.budget.settle_after_stop(late, current, self.cfg, unknown_accounting='request-usage-unknown')
            self.assertIsNone(approvals.next_budget_grant('chat'))
            late.set_exception(RequestNotSent('connection refused'))
            self.assertEqual(self.budget.totals()[2], 0)
            grant = approvals.next_budget_grant('chat')
            self.assertEqual(grant and grant['id'], None if previous_dispatch else approved['id'])

    def test_budget_shortfall_after_paid_step_does_not_prompt_for_another_grant(self):
        self.budget.clock = Mock(return_value='2026-12-15T23:59:59+08:00')

        def interrupted(*args, **kwargs):
            reservation = self.budget.reserve_amount(self.cfg.id, 'fake-model', Decimal('0.01'), 'test')
            self.budget.settle_estimate(reservation, 'test')
            self.budget.clock.return_value = '2026-12-16T00:00:00+08:00'
            raise BudgetExceeded('Test: no budget for the next step.')

        self.chat.send = interrupted
        self.controller.run()
        record = self.controller.rows[-1]
        self.assertEqual(Decimal(record['cost_cny']), Decimal('0.01'))
        self.assertEqual(record['result_reason'], 'Test: no budget for the next step.')
        self.assertEqual(self.chat.pending_approvals.list()['pending'], 0)

    def test_stopping_a_wake_does_not_revoke_the_approved_grant(self):
        self._approved_budget('autonomy', '自主活动预算审批')
        self.assertEqual(self.chat.pending_approvals.take_next_budget_grant(lambda: True, wake_id='wake'), 0)
        self.assertEqual(self.chat.pending_approvals.take_next_budget_grant(lambda: False, wake_id='wake'), 1)

    def test_restart_restores_only_unused_model_grant_claims(self):
        for activity, sent in (('chat', False), ('glance', True)):
            item = self._approved_budget(activity)
            claim_id = 'model:previous-process:' + activity
            grant = self.chat.pending_approvals.take_budget_grant(item['id'], activity=activity, wake_id=claim_id)
            self.assertEqual(grant, 1)
            with self.budget.granted(grant, claim_id=claim_id):
                request, _ = self.budget.reserve_amount(self.cfg.id, 'fake-model', Decimal('0.01'), 'chat')
                if sent:
                    self.budget.mark_dispatched(request)
        restarted = Chat(self.cfg, self.store, Budget(self.store), self.model)
        self.assertIsNotNone(restarted.pending_approvals.next_budget_grant('chat'))
        self.assertIsNone(restarted.pending_approvals.next_budget_grant('glance'))

    def test_stopping_after_claim_before_dispatch_restores_the_grant(self):
        item = self._approved_budget('autonomy', 'Wake budget')

        def stopped_before_dispatch(*args, **kwargs):
            reservation = self.budget.reserve_amount(self.cfg.id, 'fake-model', Decimal('0.01'), 'test')
            self.budget.release_not_sent(reservation[0])
            self.chat.turn.autonomy_interrupted = True
            return ''

        self.chat.send = stopped_before_dispatch
        self.controller.run()
        self.assertEqual(Decimal(self.controller.rows[-1]['cost_cny']), 0)
        self.assertEqual(self.chat.pending_approvals.take_budget_grant(item['id'], activity='autonomy'), 1)

    def test_restart_recovers_only_the_undispatched_wake_grant(self):
        import json

        from veil.core.agent_types import now

        for dispatched in (False, True):
            with self.subTest(dispatched=dispatched):
                wake_id = now()
                item = self._approved_budget('autonomy', 'Wake grant')
                self.assertEqual(self.chat.pending_approvals.take_next_budget_grant(
                    lambda: False, wake_id=wake_id), 1)
                with self.budget.autonomous(self.cfg.id, wake_id=wake_id):
                    req = self.budget.reserve_amount(self.cfg.id, 'fake-model', Decimal('0.01'), 'test')
                    if dispatched:
                        self.budget.mark_dispatched(req[0])
                    else:
                        self.budget.release_not_sent(req[0])
                self.controller.active_path.parent.mkdir(parents=True, exist_ok=True)
                self.controller.active_path.write_text(json.dumps({'started_at': wake_id}), encoding='utf-8')
                self.controller._recover_active()
                restored = self.chat.pending_approvals.take_budget_grant(item['id'], activity='autonomy')
                self.assertEqual(restored, None if dispatched else 1)
                self.assertFalse(self.controller.active_path.exists())

    def test_unscoped_denial_receipt_is_system_event_and_never_grants(self):
        from veil.tools.user_notices import deliver
        item = self.chat.pending_approvals.add('预算 B', kind='budget', amount_cny='1')
        self.hub.decide_pending({'id': item['id'], 'decision': 'denied'})
        action = self.hub.input_fn()
        deliver(self.chat, action.payload, Mock())
        self.assertIn('denied', self.model.call_args.args[0][-1]['content'])
        self.assertIsNone(self.chat.pending_approvals.take_budget_grant(item['id']))

    def test_request_approval_tool_records_budget_and_action_requests(self):
        notices = []
        self.chat.pending_approvals.on_request = notices.append
        budget_state = pending_approvals.request(self.chat, {
            'kind': 'budget', 'amount_cny': 1.5, 'summary': '做一次网页研究',
            'reason': '需要一次额外检索', 'activity': 'autonomy'})
        self.assertEqual(budget_state[1], '成功')
        items = self.chat.pending_approvals.list()['items']
        item = next(row for row in items if row.get('kind') == 'budget')
        self.assertEqual(Decimal(item['amount_cny']), Decimal('1.5'))
        self.assertEqual(item['target'], {'activity': 'autonomy'})
        action_state = pending_approvals.request(self.chat, {
            'kind': 'action', 'summary': '保存一份桌面文件', 'reason': '这是最终产物'})
        self.assertEqual(action_state[1], '成功')
        wake_state = pending_approvals.request(self.chat, {
            'kind': 'extra_wake', 'summary': 'extra wake', 'reason': 'check build'})
        self.assertEqual(wake_state[1], '成功')
        self.assertEqual(len(notices), 3)
        self.assertEqual({row.get('kind') for row in self.chat.pending_approvals.list()['items']},
                         {'budget', 'action', 'extra_wake'})
        invalid = pending_approvals.request(self.chat, {'kind': 'other', 'summary': 'x', 'reason': 'y'})
        self.assertEqual(invalid[1], '被拒绝')


if __name__ == '__main__':
    unittest.main()
