import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from veil.core.veil_agent import Budget, Chat, RequestFailed, Store, load_character
from veil.chat.tool_schemas import send_message_schema

TOML = '''name = "Test"
provider = "fake"
persona = "persona/test.md"
history_rounds = 20
max_output_tokens = 50
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 6000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
'''


def sends(*items, step=0):
    calls = [SimpleNamespace(id=f'call-{step}-{index}', function=SimpleNamespace(
        name='send_message', arguments=json.dumps(item))) for index, item in enumerate(items)]
    return SimpleNamespace(content='', tool_calls=calls, model_dump=lambda exclude_none=True: {
        'role': 'assistant', 'tool_calls': [{'id': c.id, 'type': 'function', 'function': {
            'name': c.function.name, 'arguments': c.function.arguments}} for c in calls]})


class TurnStopTests(unittest.TestCase):
    """Ticket 138: Peter ends his own turn with done; Lan's stop button ends it between steps."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('Fictional test persona', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text(TOML, encoding='utf-8')
        self.cfg = replace(load_character(self.root, 'test'), tools={'enabled': True, 'max_steps': 20})
        self.store = Store(self.root / 'data')
        self.budget = Budget(self.store)

    def assistant_rows(self):
        return [row['content'] for row in self.store.read('test/chat.jsonl') if row['role'] == 'assistant']

    def balanced(self):
        rows = self.store.read('costs.jsonl')
        reserved = {row['id'] for row in rows if row['type'] == 'reserve'}
        settled = {row['id'] for row in rows if row['type'] == 'settle'}
        return reserved == settled

    def test_unsent_flat_price_turn_releases_before_callbacks_and_after_tools(self):
        self.cfg.provider['cny_per_call'] = 1
        model = Mock(return_value=(sends({'text': 'one', 'done': True}), 100, 20, 0))
        chat = Chat(self.cfg, self.store, self.budget, model, output=[].append)
        with self.assertRaisesRegex(RuntimeError, 'before dispatch'):
            chat.send('callback', on_input_committed=Mock(side_effect=RuntimeError('before dispatch')))
        self.assertTrue(self.balanced())
        self.assertEqual(self.budget.totals(), (0, 0, 0))
        chat.send('end now')
        self.assertTrue(self.balanced())
        self.assertEqual(self.budget.totals(), (1, 1, 0))
        self.assertEqual(model.call_count, 1)

    def test_timeout_leaves_no_pending_attempt(self):
        chat = Chat(self.cfg, self.store, self.budget, Mock(side_effect=TimeoutError()), output=[].append)
        with self.assertRaises(RequestFailed):
            chat.send('timeout')
        self.assertTrue(self.balanced())
        self.assertGreater(self.budget.totals()[0], 0)

    def test_single_grant_covers_daily_and_monthly_only_during_the_run(self):
        self.budget.daily = self.budget.monthly = 0
        with self.budget.granted(1):
            reservation = self.budget.reserve_amount(self.cfg.id, 'test', 1, 'test')
            self.assertEqual((0, 0), self.budget.headroom())
            self.budget.settle_estimate(reservation)
        self.assertEqual((-1, -1), self.budget.headroom())

    def test_schema_offers_done(self):
        self.assertEqual(send_message_schema()['function']['parameters']['properties']['done']['type'], 'boolean')

    def test_done_ends_the_turn_without_another_model_step(self):
        model = Mock(side_effect=[(sends({'text': 'night'}, {'text': 'sleep well', 'done': True}), 100, 20, 0)])
        chat = Chat(self.cfg, self.store, self.budget, model, output=[].append)
        reply = chat.send('fictional goodnight')
        self.assertEqual(model.call_count, 1)
        self.assertEqual(reply, 'sleep well')
        self.assertTrue(chat.reply_displayed)
        self.assertEqual(self.assistant_rows(), ['night', 'sleep well'])
        self.assertTrue(self.balanced())

    def test_without_done_successful_send_ends_naturally(self):
        model = Mock(side_effect=[(sends({'text': 'one'}), 100, 20, 0),
                                  (sends({'text': 'two'}, step=1), 100, 20, 0),
                                  (SimpleNamespace(content='', tool_calls=[]), 100, 5, 0)])
        Chat(self.cfg, self.store, self.budget, model, output=[].append).send('fictional')
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.assistant_rows(), ['one'])

    def test_done_must_be_boolean(self):
        model = Mock(side_effect=[(sends({'text': 'x', 'done': 'yes'}), 100, 20, 0),
                                  (SimpleNamespace(content='fictional plain reply', tool_calls=[]), 100, 5, 0)])
        Chat(self.cfg, self.store, self.budget, model, output=[].append).send('fictional')
        self.assertEqual(self.assistant_rows(), ['fictional plain reply'])

    def test_stop_button_ends_after_the_running_step(self):
        chat = None

        def model(*args, **kwargs):
            if model.calls == 1:
                chat.user_stop.set()  # Lan presses stop while the second step is running
            model.calls += 1
            return sends({'text': f'bubble {model.calls}', 'done': False}, step=model.calls), 100, 20, 0
        model.calls = 0
        chat = Chat(self.cfg, self.store, self.budget, model, output=[].append)
        reply = chat.send('fictional')
        self.assertEqual(model.calls, 2)
        # The step that was running when she pressed stop does not send anything.
        self.assertEqual(self.assistant_rows(), ['bubble 1'])
        self.assertEqual(reply, 'bubble 1')
        self.assertTrue(self.balanced())
        # The next turn starts fresh.
        chat.model = Mock(side_effect=[(SimpleNamespace(content='fresh', tool_calls=[]), 100, 5, 0)])
        self.assertEqual(chat.send('again'), 'fresh')

    def test_stop_before_any_message_says_so(self):
        chat = None

        def model(*args, **kwargs):
            chat.user_stop.set()
            return sends({'text': 'never shown'}), 100, 20, 0
        chat = Chat(self.cfg, self.store, self.budget, model, output=[].append)
        with self.assertRaises(RequestFailed) as result:
            chat.send('fictional')
        self.assertIn('已停止', str(result.exception))
        self.assertEqual(self.assistant_rows(), [])
        self.assertTrue(self.balanced())

    def test_stop_discards_completed_plain_reply_but_settles_actual_usage(self):
        chat = None

        def model(*args, **kwargs):
            chat.user_stop.set()
            return 'never shown', 100, 20, 0

        chat = Chat(replace(self.cfg, tools={'enabled': False}), self.store,
                    self.budget, model, output=[].append)
        with self.assertRaises(RequestFailed) as result:
            chat.send('fictional')
        self.assertIn('已停止', str(result.exception))
        self.assertEqual(self.assistant_rows(), [])
        self.assertTrue(self.balanced())

    def test_stop_abandons_a_model_request_that_is_still_waiting(self):
        import threading
        import time
        release = threading.Event()
        self.addCleanup(release.set)
        chat = None

        def model(*args, **kwargs):
            threading.Timer(0.3, chat.user_stop.set).start()  # Lan presses stop during the relay wait
            release.wait(30)
            return sends({'text': 'too late'}), 100, 20, 0
        chat = Chat(self.cfg, self.store, self.budget, model, output=[].append)
        started = time.monotonic()
        with self.assertRaises(RequestFailed) as result:
            chat.send('fictional')
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn('已停止', str(result.exception))
        self.assertEqual(self.assistant_rows(), [])
        self.assertTrue(self.balanced())
        self.assertGreater(self.budget.totals()[0], 0)
        release.set()
        chat.model = Mock(side_effect=[(SimpleNamespace(content='fresh', tool_calls=[]), 100, 5, 0)])
        self.assertEqual(chat.send('again'), 'fresh')

    def test_stop_during_a_later_step_keeps_the_bubbles_already_sent(self):
        import threading
        release = threading.Event()
        self.addCleanup(release.set)
        chat = None

        def model(*args, **kwargs):
            model.calls += 1
            if model.calls == 1:
                return sends({'text': 'bubble 1'}, step=1), 100, 20, 0
            threading.Timer(0.3, chat.user_stop.set).start()
            release.wait(30)
            return sends({'text': 'too late'}, step=2), 100, 20, 0
        model.calls = 0
        chat = Chat(self.cfg, self.store, self.budget, model, output=[].append)
        self.assertEqual(chat.send('fictional'), 'bubble 1')
        self.assertEqual(self.assistant_rows(), ['bubble 1'])

    def test_abandonable_request_gets_the_provider_snapshot_before_it_starts(self):
        seen = {}

        def raw(messages, **kwargs):
            seen.update(kwargs)
            return SimpleNamespace(content='ok', tool_calls=[]), 100, 5, 0

        def model(*args, **kwargs):
            raise AssertionError('the locked wrapper must not be used from the helper thread')
        model.raw = raw
        chat = Chat(self.cfg, self.store, self.budget, model, output=[].append)
        self.assertEqual(chat.send('fictional'), 'ok')
        self.assertEqual(seen['_provider']['model'], 'fake-model')
        self.assertIsNot(seen['_provider'], self.cfg.provider)

    def test_hub_exit_request_also_stops_a_waiting_turn(self):
        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub
        hub = Hub('Test', ActivityState(self.store.root / 'test' / 'resident-state.json'),
                  media_root=self.store.root / 'test' / 'media')
        hub.chat = Chat(self.cfg, self.store, self.budget, Mock(), output=[].append)
        hub.busy = True
        self.assertEqual(hub.request_stop(), 'accepted')
        self.assertTrue(hub.chat.user_stop.is_set())

    def test_hub_stop_blocks_host_job_in_the_middle_of_submission(self):
        from unittest.mock import patch
        from uuid import uuid4

        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub
        from veil.tools.host_execution import invoke_run_command
        from veil.tools.host_jobs import HostJobs
        from veil.tools.tool_access import execution_task
        from veil.tools.user_notices import UserNotices

        hub = Hub('Test', ActivityState(self.store.root / 'test' / 'resident-state.json'),
                  media_root=self.store.root / 'test' / 'media')
        hub.chat = Chat(self.cfg, self.store, self.budget, Mock(), output=[].append)
        hub.busy = True
        hub.chat.user_notices = notices = UserNotices(self.store.root, self.cfg.id)
        notices.host_jobs = jobs = HostJobs(notices)
        stop_all = jobs.stop_all

        def assert_stop_signaled():
            self.assertTrue(hub.chat.user_stop.is_set())
            return stop_all()

        def stop_before_registration():
            self.assertTrue(hub.stop_turn())
            return uuid4()

        with execution_task('owner-background'), \
             patch.object(jobs, 'stop_all', side_effect=assert_stop_signaled), \
             patch('veil.tools.host_jobs.uuid4', side_effect=stop_before_registration):
            output, _, _ = invoke_run_command(
                self.root, {'command': 'echo should-not-run', 'background': True}, jobs=jobs,
                should_stop=hub.chat.user_stop.is_set)
        self.assertIn('needs an active owner chat task', output)
        self.assertEqual(jobs.snapshot(), [])

    def test_hub_stop_distinguishes_chat_from_active_wake(self):
        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub
        hub = Hub('Test', ActivityState(self.store.root / 'test' / 'resident-state.json'),
                  media_root=self.store.root / 'test' / 'media')
        self.assertFalse(hub.stop_turn())
        hub.chat = Chat(self.cfg, self.store, self.budget, Mock(), output=[].append)
        hub.busy, hub.autonomy_busy = True, True
        self.assertTrue(hub.stop_turn())
        self.assertTrue(hub.autonomy_interrupted.is_set())
        self.assertFalse(hub.chat.user_stop.is_set())
        hub.autonomy_busy = False
        self.assertTrue(hub.stop_turn())
        self.assertTrue(hub.chat.user_stop.is_set())
        hub.busy = False
        self.assertFalse(hub.stop_turn())


if __name__ == '__main__':
    unittest.main()
