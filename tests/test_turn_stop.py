import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from veil.core.veil_agent import Budget, Chat, RequestFailed, Store, load_character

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
        name='bubble_up', arguments=json.dumps(item))) for index, item in enumerate(items)]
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

    def test_done_ends_the_turn_without_another_model_step(self):
        model = Mock(side_effect=[(sends({'text': 'night'}, {'text': 'sleep well', 'done': True}), 100, 20, 0)])
        chat = Chat(self.cfg, self.store, self.budget, model, output=[].append)
        reply = chat.send('fictional goodnight')
        self.assertEqual(model.call_count, 1)
        self.assertEqual(reply, 'sleep well')
        self.assertTrue(chat.turn.reply_displayed)
        self.assertEqual(self.assistant_rows(), ['night', 'sleep well'])
        self.assertTrue(self.balanced())

    def test_stop_discards_returned_reply_before_visible_and_bills_only_completed_request(self):
        for use_tools in (False, True):
            with self.subTest(use_tools=use_tools):
                cfg = replace(self.cfg, tools={**self.cfg.tools, 'enabled': use_tools})

                def stopped(*_args, **_kwargs):
                    chat.user_stop.set()
                    reply = sends({'text': 'never shown'}) if use_tools else 'never shown'
                    return reply, 100, 20, 0

                chat = Chat(cfg, self.store, self.budget, stopped, output=[].append)
                with self.assertRaisesRegex(RequestFailed, '已停止'):
                    chat.send('fictional')
                self.assertEqual(self.assistant_rows(), [])
                self.assertEqual(self.store.read('test/message-processing.jsonl')[-1]['state'], 'failed')
                self.assertTrue(self.balanced())

    def test_stop_abandons_waiting_requests_and_keeps_already_delivered_bubbles(self):
        import threading
        import time

        for one_already_sent in (False, True):
            with self.subTest(one_already_sent=one_already_sent):
                release = threading.Event()
                self.addCleanup(release.set)
                calls = []
                blocked_at = []
                first = len(self.assistant_rows())

                def model(*_args, **_kwargs):
                    calls.append(True)
                    if one_already_sent and len(calls) == 1:
                        return sends({'text': 'bubble 1', 'done': False}), 100, 20, 0
                    blocked_at.append(time.monotonic())
                    timer = threading.Timer(0.3, chat.user_stop.set)
                    timer.start()
                    release.wait(30)
                    return sends({'text': 'too late'}, step=1), 100, 20, 0

                chat = Chat(self.cfg, self.store, self.budget, model, output=[].append)
                try:
                    if one_already_sent:
                        self.assertEqual(chat.send('fictional'), 'bubble 1')
                    else:
                        with self.assertRaisesRegex(RequestFailed, '已停止'):
                            chat.send('fictional')
                    self.assertEqual(len(blocked_at), 1)
                    self.assertLess(time.monotonic() - blocked_at[0], 5)
                    self.assertEqual(self.assistant_rows()[first:], ['bubble 1'] if one_already_sent else [])
                    self.assertGreater(self.budget.totals()[2], 0)
                    spent = self.budget.totals()[0]
                finally:
                    release.set()
                deadline = time.monotonic() + 3
                while self.budget.totals()[2] and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(self.balanced())
                self.assertEqual(str(self.budget.totals()[0] - spent), '0.00036')
                self.assertEqual(self.assistant_rows()[first:], ['bubble 1'] if one_already_sent else [])
                chat.model = Mock(return_value=(SimpleNamespace(content='fresh', tool_calls=[]), 100, 5, 0))
                self.assertEqual(chat.send('again'), 'fresh')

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
        from veil.tools.host_turn import execution_task
        from veil.tools.user_notices import UserNotices

        hub = Hub('Test', ActivityState(self.store.root / 'test' / 'resident-state.json'),
                  media_root=self.store.root / 'test' / 'media')
        hub.chat = Chat(self.cfg, self.store, self.budget, Mock(), output=[].append)
        hub.busy = True
        hub.chat.user_notices = notices = UserNotices(self.store.root, self.cfg.id)
        notices.host_jobs = jobs = HostJobs(notices)

        def stop_before_registration():
            self.assertTrue(hub.stop_turn('reply'))
            self.assertTrue(hub.chat.user_stop.is_set())
            return uuid4()

        with execution_task('owner-background'), \
             patch('veil.tools.host_jobs.uuid4', side_effect=stop_before_registration):
            output, _, _ = invoke_run_command(
                self.root, {'command': 'echo should-not-run', 'background': True}, jobs=jobs,
                should_stop=hub.chat.user_stop.is_set)
        self.assertIn('Stopped before starting the background job.', output)
        self.assertEqual(jobs.snapshot(), [])

    def test_stop_reply_only_silences_jobs_of_the_current_task(self):
        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub
        from veil.tools.host_turn import HostWork
        hub = Hub('Test', ActivityState(self.root / 'activity.json'))
        chat = hub.chat = Chat(self.cfg, self.store, self.budget, Mock(), output=[].append)
        hub.busy = True
        chat.active_host_work = HostWork(self.cfg.id, 'current task')
        chat.turn.execution_task_id = 'current'
        notices = chat.user_notices
        notices.add('old job', 'host_job', execution_task_id='old', notice_id='host-old')
        notices.add('fast job', 'host_job', execution_task_id='current', notice_id='host-fast')
        self.assertTrue(hub.stop_turn('reply'))
        self.assertEqual(notices.claim_wake()[1], ('host-old',))
        self.assertIn('fast job', notices.with_history([])[0]['content'])

    def test_hub_stop_distinguishes_chat_from_active_wake(self):
        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub
        hub = Hub('Test', ActivityState(self.store.root / 'test' / 'resident-state.json'),
                  media_root=self.store.root / 'test' / 'media')
        self.assertFalse(hub.stop_turn())
        hub.chat = Chat(self.cfg, self.store, self.budget, Mock(), output=[].append)
        hub.busy = True
        hub.background_state.begin()
        self.assertTrue(hub.stop_turn())
        self.assertTrue(hub.autonomy_interrupted.is_set())
        self.assertFalse(hub.chat.user_stop.is_set())
        hub.background_state.end()
        self.assertTrue(hub.stop_turn())
        self.assertTrue(hub.chat.user_stop.is_set())
        hub.busy = False
        self.assertFalse(hub.stop_turn())


if __name__ == '__main__':
    unittest.main()
