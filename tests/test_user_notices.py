"""B1 2.1: a real setting change reaches Peter once, by one ordinary autonomy wake."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.autonomy.autonomy import AutonomyController
from veil.core.veil_agent import ActivityState, Budget, Chat, Store, load_character
from veil.server.web_agent import Hub
from veil.tools.user_notices import UserNotices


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


class NoticeFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('Fictional persona', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text(CHARACTER, encoding='utf-8')
        self.cfg = load_character(self.root, 'test')
        self.store = Store(self.root / 'data')
        self.budget = Budget(self.store)
        self.model = Mock(return_value=('ok', 100, 30, 0))
        self.chat = Chat(self.cfg, self.store, self.budget, self.model)
        self.activity = ActivityState(self.store.root / 'test' / 'resident-state.json')
        self.activity.set(True)
        self.hub = Hub('Test', self.activity)
        self.hub.chat = self.chat
        self.controller = AutonomyController(self.chat, self.hub)

    def backdate(self, seconds=90):
        items = self.chat.user_notices._read()['items']
        for item in items:
            if item.get('state') == 'pending':
                item['at'] = (datetime.now().astimezone() - timedelta(seconds=seconds)).isoformat(
                    timespec='seconds')
                item['wake_attempted'] = False
        self.chat.user_notices._write({'version': 1, 'items': items})

    def add_notice(self, text='用户刚刚关闭了「瞄一眼」。'):
        item = self.chat.user_notices.add(text)
        self.backdate()
        return item

    def wake_once(self):
        self.assertTrue(self.controller.due())
        self.assertTrue(self.controller.claim_due())
        self.controller.run()


class UserNoticeTests(NoticeFixture):
    def test_three_changes_merge_into_one_notice_and_one_wake(self):
        self.chat.user_notices.add('用户刚刚关闭了「瞄一眼」。')
        self.chat.user_notices.add('用户刚刚开启了「自主活动」。')
        item = self.chat.user_notices.add('用户把自主活动日预算从 ¥2.00 改成 ¥1.00。')
        pending = self.chat.user_notices.pending()
        self.assertEqual(len(pending), 1)
        self.assertIn('瞄一眼', pending[0]['text'])
        self.assertIn('自主活动日预算', pending[0]['text'])
        self.assertEqual(item['id'], pending[0]['id'])
        self.backdate()
        self.wake_once()
        self.assertEqual(self.model.call_count, 1)
        self.assertEqual(self.chat.user_notices.pending(), [])

    def test_same_pending_fact_is_not_recorded_twice(self):
        first = self.chat.user_notices.add('用户刚刚关闭了「瞄一眼」。')
        again = self.chat.user_notices.add('用户刚刚关闭了「瞄一眼」。')
        self.assertEqual(first['id'], again['id'])
        self.assertEqual(len(self.chat.user_notices.pending()), 1)

    def test_setting_toggle_records_a_neutral_fact_only_on_change(self):
        glance = SimpleNamespace(state=False,
                                 enabled=lambda: glance.state,
                                 set_enabled=lambda value: setattr(glance, 'state', bool(value)) or glance.state,
                                 invalidate_budget_cache=lambda: None)
        self.hub.glance = glance
        self.assertTrue(self.hub.set_glance(False))  # already off: no change, no notice
        self.assertEqual(self.chat.user_notices.pending(), [])
        self.assertTrue(self.hub.set_glance(True))
        pending = self.chat.user_notices.pending()
        self.assertEqual(len(pending), 1)
        self.assertIn('开启了「瞄一眼」', pending[0]['text'])
        self.assertNotIn('Lan', pending[0]['text'])

    def test_unchanged_budget_values_do_not_notify(self):
        from veil.server.settings_notices import budget_changes
        before = {'autonomy': '2', 'glance': '1', 'daily_max_runs': 3}
        budget_changes(self.chat, before, {'autonomy': Decimal('2')})
        self.assertEqual(self.chat.user_notices.pending(), [])
        budget_changes(self.chat, before, {'autonomy': Decimal('3')})
        pending = self.chat.user_notices.pending()
        self.assertEqual(len(pending), 1)
        self.assertIn('自主活动日预算', pending[0]['text'])

    def test_chat_fallback_delivers_a_blocked_notice_exactly_once(self):
        self.add_notice()
        self.activity.set(False)  # blocked by Lan's pause: no wake
        self.assertFalse(self.controller.due())
        seen = []
        self.chat.model = Mock(side_effect=lambda messages, **kwargs: (
            seen.append(json.dumps(messages, ensure_ascii=False)) or ('reply', 100, 20, 0)))
        self.chat.send('hello')
        self.assertEqual(self.chat.user_notices.pending(), [])
        self.chat.send('again')
        self.assertIn('USER ACTION NOTICES', seen[0])
        self.assertNotIn('USER ACTION NOTICES', seen[1])

    def test_wake_kind_is_user_notice_and_does_not_look_at_the_screen(self):
        self.add_notice()
        observed = {}
        original = self.controller._wake_situation

        def observe(wake_reason=None):
            observed['kind'] = self.controller._wake_kind_for_run
            observed['glance'] = bool(self.chat.glance_mode)
            return original(wake_reason)

        self.controller._wake_situation = observe
        self.wake_once()
        self.assertEqual(observed['kind'], 'user_notice')
        self.assertFalse(observed['glance'])
        self.controller._wake_kind_for_run = 'user_notice'
        self.assertEqual(self.controller._wake_situation('用户刚刚改了设置：x')['wake_kind'], 'user_notice')

    def test_notice_wake_does_not_touch_scheduled_alarms(self):
        alarm = {'alarm_id': 'alarm-1', 'at': (datetime.now().astimezone() + timedelta(hours=2)).isoformat(),
                 'reason': '继续整理实验', 'state': 'pending'}
        self.store.replace('test/autonomy-alarm.json', {'alarms': [alarm]})
        self.controller = AutonomyController(self.chat, self.hub)
        self.add_notice()
        self.wake_once()
        alarms = self.controller._read_alarms()
        self.assertEqual([(item['alarm_id'], item['state']) for item in alarms], [('alarm-1', 'pending')])
        self.assertEqual(len(self.chat.user_notices.pending()), 0)

    def test_unsent_wake_request_keeps_the_notice_for_chat(self):
        self.budget.daily = Decimal('0.002')
        self.add_notice()
        self.assertTrue(self.controller.due())
        self.assertTrue(self.controller.claim_due())
        self.controller.run()
        self.assertEqual(self.controller.rows[-1]['result'], '搁置')
        pending = self.chat.user_notices.pending()
        self.assertEqual(len(pending), 1)
        self.assertTrue(pending[0]['wake_attempted'])
        self.assertFalse(self.controller.due())
        self.budget.daily = Decimal('10')
        chats = []
        self.chat.model = Mock(side_effect=lambda messages, **kwargs: (
            chats.append(json.dumps(messages, ensure_ascii=False)) or ('reply', 100, 20, 0)))
        self.chat.send('hello')
        self.assertIn('USER ACTION NOTICES', chats[0])
        self.assertEqual(self.chat.user_notices.pending(), [])


class UserNoticesUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.notices = UserNotices(Path(self.temp.name), 'test')

    def test_merge_window_and_bounded_pending(self):
        for index in range(8):
            self.notices.add(f'第 {index} 项设置变了。')
        pending = self.notices.pending()
        self.assertLessEqual(len(pending), 5)
        self.assertIn('第 7 项设置变了。', pending[-1]['text'])

    def test_delivery_requires_the_request_to_carry_the_block(self):
        self.notices.add('用户刚刚关闭了「瞄一眼」。')
        block = self.notices.chat_context()
        self.assertIn('USER ACTION NOTICES', block)
        self.notices.confirm_delivery([{'role': 'user', 'content': 'unrelated'}])
        self.assertEqual(len(self.notices.pending()), 1)
        self.notices.confirm_delivery([{'role': 'system', 'content': block}])
        self.assertEqual(self.notices.pending(), [])
        self.assertEqual(self.notices.chat_context(), '')


if __name__ == '__main__':
    unittest.main()
