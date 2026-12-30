"""Runtime safety status with fictional events only; no model or paid service."""
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import tempfile
import unittest

from tests.timeline_support import historical_user_receipt
from veil.core.veil_agent import ActivityState, Store
from veil.server.web_agent import Hub, start_server
from veil.autonomy.investigation_checkpoint import InvestigationCheckpoint
from veil.core.facts import tool_arguments_hash
from veil.brain.brain_health import _save_scheduler_status, save_health_settings
from veil.core.agent_types import now
from veil.system.ledger_recovery import marker_path
from veil.tools.user_notices import UserNotices


class RuntimeReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'data')
        self.activity = ActivityState(self.store.root / 'fixture' / 'resident-state.json')
        self.activity.set(True)

    def _start_fixture_http(self, hub, default_path=''):
        server = start_server(hub, 'fictional', 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = f'http://127.0.0.1:{server.server_address[1]}'

        def request(path=default_path, body=None, token='fictional'):
            data = None if body is None else json.dumps(body).encode()
            headers = {'X-Token': token, 'Content-Type': 'application/json'}
            with urlopen(Request(origin + path, data=data, headers=headers), timeout=3) as response:
                return json.load(response)

        return request

    def test_recent_autonomous_unknown_receipts_remain_visible(self):
        from veil.tools.tool_facts import unresolved_autonomous_actions
        for number in range(21):
            self.store.append('fixture/tools.jsonl', {
                'request_id': f'wake-{number}', 'call_id': f'call-{number}',
                'tool': 'append_file', 'state': '结果未知', 'time': now(),
                'path': 'other.txt', 'side_effect': True, 'autonomy_run_id': f'autonomy-{number}',
            })
        receipts = list(unresolved_autonomous_actions(self.store, 'fixture', recent_limit=20))
        self.assertEqual([row['call_id'] for row in receipts],
                         [f'call-{number}' for number in range(1, 21)])

    def test_direct_diagnostics_and_unknown_tool_receipts_survive_restart(self):
        def make_hub():
            hub = Hub('Fixture', self.activity, media_root=self.root / 'media', data_root=self.store.root)
            hub.chat = SimpleNamespace(
                cfg=SimpleNamespace(id='fixture'), store=self.store,
                user_notices=UserNotices(self.store.root, 'fixture'),
                budget=SimpleNamespace(store=self.store),
                mcp_services=SimpleNamespace(view=lambda: mcp, recovered={}),
                experience=SimpleNamespace(status=lambda: experience, _thread=None),
            )
            return hub

        def guard(task_id=None):
            return InvestigationCheckpoint(self.store, 'fixture').tool_replay_guard(
                autonomy=True, checkpoint_resuming=False, history_events=[],
                regeneration_parent_message_id=None, retry_of_request_id=None, task_id=task_id)

        def receipt(request_id, call, args, state, task_id=None):
            self.store.append('fixture/tools.jsonl', {
                'request_id': request_id, 'call_id': call, 'autonomy_run_id': request_id,
                'state': state, 'tool': 'append_file', 'canonical_name': 'append_file',
                'path': 'Lab/synthetic.txt', 'task_id': task_id, 'side_effect': True,
                'arguments_hash': tool_arguments_hash(json.dumps(args)),
            })

        mcp = {'enabled': True, 'services': [{'id': 'fake', 'enabled': True, 'status': 'error'}]}
        experience = {'enabled': True, 'available': True, 'last': {'kind': 'error'},
                      'recovery': {'needs-review': 8, 'needs-source': 7, 'pending': 0}}
        root = self.store.root
        save_health_settings(root, 'fixture', {'enabled': True, 'schedule': 'every_6h'})
        _save_scheduler_status(root, 'fixture', {'status': 'error', 'time': now(), 'error_type': 'OSError'})
        Path(marker_path(root)).write_text('{}', encoding='utf-8')
        args = {'path': 'Lab/synthetic.txt', 'content': 'first synthetic edit'}
        different = dict(args, content='legitimate next edit')
        receipt('task-wake', 'success', args, '成功', 'task-1')
        self.assertTrue(guard('task-1')('append_file', args, True, 'Lab/synthetic.txt'))
        self.assertIsNone(guard('task-1')('append_file', different, True, 'Lab/synthetic.txt'))
        receipt('wake-1', 'unknown', different, '进行中')
        for _ in range(15):
            self.store.append('fixture/tools.jsonl', {'tool': 'read_notes', 'state': '成功', 'path': 'other'})
        self.assertTrue(guard()('append_file', different, True, 'Lab/synthetic.txt'))
        self.assertIsNone(guard()('read_notes', args, False))

        hub = make_hub()
        request = self._start_fixture_http(hub)
        snapshot = request('/api/events?after=0')
        self.assertEqual(snapshot['events'], [])
        diagnostic = request('/api/diagnostics/overview')
        self.assertIn('unknown', {row['call_id'] for row in diagnostic['unverified_actions']})
        self.assertNotIn('maintenance', diagnostic)
        states = {m['id']: m['state'] for m in diagnostic['modules']}
        self.assertEqual(states['budget'], 'error')
        self.assertEqual(states['brain_health'], 'error')
        self.assertTrue(hub.input_coordinator.is_empty())
        self.assertEqual(hub.chat.user_notices.due_wake(), [])
        self.assertEqual(hub.chat.user_notices.chat_context(), '')

        restarted = make_hub()
        request = self._start_fixture_http(restarted)
        self.assertEqual(restarted.events_after(0), [])
        self.assertEqual(restarted.chat.user_notices.with_history([]), [])
        after_restart = request('/api/diagnostics/overview')
        self.assertIn('unknown', {row['call_id'] for row in after_restart['unverified_actions']})
        self.assertTrue(guard()('append_file', different, True, 'Lab/synthetic.txt'))
        self.assertIsNone(guard()('read_notes', args, False))

    def test_late_receipt_and_replacement_refresh_wake_index(self):
        from veil.tools.tool_facts import unresolved_autonomous_actions

        ledger = 'fixture/tools.jsonl'
        row = dict(tool='scribble', side_effect=True, autonomy_run_id='wake', request_id='r', call_id='c')
        self.store.append(ledger, dict(row, state='进行中'))
        self.assertTrue(list(unresolved_autonomous_actions(self.store, 'fixture')))
        self.store.append(ledger, dict(row, state='成功'))
        self.assertFalse(list(unresolved_autonomous_actions(self.store, 'fixture')))
        path = self.store.root / ledger
        replacement = path.with_suffix('.new')
        replacement.write_text(json.dumps(dict(row, state='结果未确认')), encoding='utf-8')
        replacement.replace(path)
        self.assertTrue(list(unresolved_autonomous_actions(self.store, 'fixture')))

    def test_foreground_failure_needs_the_exact_receipt_not_a_later_success(self):
        from veil.tools.tool_facts import unresolved_foreground_actions

        for call_id in ('original', 'unrelated'):
            self.store.append('fixture/tools.jsonl', {
                'request_id': 'fixture-turn', 'call_id': call_id, 'tool': 'shell',
                'state': '\u51fa\u9519', 'time': now(), 'side_effect': True, 'foreground_unknown': True,
            })
        self.assertEqual(len(list(unresolved_foreground_actions(self.store, 'fixture'))), 2)
        historical_user_receipt(self.store, 'fixture', 'fixture-turn', 'original',
                                'not_executed', 'Historical parser rejection.')
        self.assertEqual([row['call_id'] for row in unresolved_foreground_actions(self.store, 'fixture')],
                         ['unrelated'])

    def test_orphaned_child_write_is_verifiable_only_after_child_exits(self):
        from veil.tools.tool_facts import unresolved_foreground_actions

        receipt = {'request_id': 'sub-example', 'subagent_id': 'sub-example', 'call_id': 'first',
                   'tool': 'scribble', 'state': '进行中', 'time': now(), 'side_effect': True}
        for row in (receipt, {**receipt, 'call_id': 'completed'},
                    {**receipt, 'call_id': 'completed', 'state': '成功'}):
            self.store.append('fixture/tools.jsonl', row)
        active = {'sub-example'}
        self.assertEqual(list(unresolved_foreground_actions(self.store, 'fixture', active_subagents=active)), [])
        self.assertEqual([r['call_id'] for r in unresolved_foreground_actions(self.store, 'fixture')], ['first'])
        historical_user_receipt(self.store, 'fixture', 'sub-example', 'first',
                                'executed', 'Historical file inspection.')
        self.assertEqual(list(unresolved_foreground_actions(self.store, 'fixture')), [])

    def test_retired_diagnostic_actions_are_not_routed(self):
        hub = Hub('Fixture', self.activity, data_root=self.store.root)
        hub.chat = SimpleNamespace(cfg=SimpleNamespace(id='fixture'), store=self.store)
        request = self._start_fixture_http(hub)
        for path, body in [('links', None), ('handoff', {'id': 'old'}),
                           ('verify-tool', {'request_id': 'old', 'call_id': 'old'})]:
            with self.subTest(path=path), self.assertRaises(HTTPError) as error:
                request('/api/diagnostics/' + path, body)
            self.assertEqual(error.exception.code, 404)

    def test_saved_sticker_does_not_verify_its_unrecorded_caption_or_allow_replay(self):
        from veil.tools.tool_facts import unresolved_autonomous_actions

        args = {'sticker': 'sample/frog', 'text': 'not recorded'}
        self.store.append('fixture/tools.jsonl', {
            'request_id': 'r', 'call_id': 'r:1:c', 'autonomy_run_id': 'old', 'time': now(),
            'state': '进行中', 'tool': 'bubble_up', 'side_effect': True,
            'arguments_hash': tool_arguments_hash(json.dumps(args)),
        })
        self.store.append('fixture/chat.jsonl', {
            'request_id': 'r', 'autonomy_tool_call_id': '1:c', 'autonomy_run_id': 'old',
            'role': 'assistant', 'message_id': 'sticker', 'content': '[sticker bubble]',
        })
        self.store.append('fixture/autonomy.jsonl', {
            'started_at': '2099-01-01T00:00:00+00:00', 'finished_at': '2099-01-01T00:01:00+00:00',
            'result': '完成',
        })
        [pending] = list(unresolved_autonomous_actions(self.store, 'fixture'))
        self.assertEqual(pending['call_id'], 'r:1:c')
        guard = InvestigationCheckpoint(self.store, 'fixture').tool_replay_guard(
            autonomy=True, checkpoint_resuming=False, history_events=(),
            regeneration_parent_message_id=None, retry_of_request_id=None)
        self.assertIn('unverified', guard('bubble_up', args, True))

    def test_exact_bytes_do_not_turn_an_unknown_old_append_into_success(self):
        from veil.tools.tool_facts import unresolved_autonomous_actions

        target = 'lab/journal.txt'
        (self.root / 'lab').mkdir()
        (self.root / target).write_text('existing repeated line', encoding='utf-8')
        self.store.append('fixture/tools.jsonl', {
            'request_id': 'r', 'call_id': 'old-append', 'autonomy_run_id': 'past',
            'state': '进行中', 'tool': 'append_file', 'path': target, 'side_effect': True,
        })
        self.assertEqual([r['call_id'] for r in unresolved_autonomous_actions(self.store, 'fixture')], ['old-append'])
        self.assertEqual((self.root / target).read_text(encoding='utf-8'), 'existing repeated line')


if __name__ == '__main__':
    unittest.main()
