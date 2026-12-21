from veil.chat.delivery import BackgroundContext
"""Runtime safety status with fictional events only; no model or paid service."""
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import tempfile
import unittest
from unittest.mock import patch

from veil.system.runtime_monitor import RuntimeMonitor
from veil.core.veil_agent import ActivityState, Store
from veil.server.web_agent import Hub, start_server
from veil.server import settings_notices
from veil.autonomy.investigation_checkpoint import InvestigationCheckpoint
from veil.core.facts import tool_arguments_hash
from veil.brain.brain_health import _save_report, _save_scheduler_status, save_health_settings
from veil.core.agent_types import now
from veil.system.ledger_recovery import marker_path
from veil.tools.user_notices import UserNotices


class RuntimeMonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'data')
        self.activity = ActivityState(self.store.root / 'fixture' / 'resident-state.json')
        self.activity.set(True)
        self.monitor = RuntimeMonitor(self.store, 'fixture', self.activity.enabled)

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

    def test_verified_memory_recovery_is_visible(self):
        self.monitor.observe_memory({'code': 'mcp_call', 'stage': 'http_session',
                                     'error_types': ['ConnectionError']})
        self.monitor.observe_memory({'code': 'recovery_succeeded', 'stage': 'mcp_verified',
                                     'state': 'started'})
        self.monitor.observe_memory({'code': 'retry_succeeded', 'stage': 'mcp_verified',
                                     'tool': 'hold', 'attempt': 2})

        status = self.monitor.snapshot()
        self.assertEqual(status['state'], 'recovered')
        self.assertEqual(status['classification'], 'safe_recovery')
        self.assertIn('已安全恢复', status['message'])
        self.assertTrue(self.activity.enabled())

    def test_read_only_recovery_failure_needs_attention_without_pausing(self):
        self.monitor.observe_memory({'code': 'mcp_call', 'tool': 'breath_search'})
        self.monitor.observe_memory({'code': 'recovery_failed', 'tool': 'breath_search',
                                     'stage': 'recovery'})
        self.assertTrue(self.activity.enabled())
        self.assertEqual((self.monitor.snapshot()['state'], self.monitor.snapshot()['classification']),
                         ('attention', 'safe_to_retry'))

    def test_read_events_cannot_clear_unknown_memory_write(self):
        self.monitor.observe_memory({'code': 'memory_operation_failed', 'tool': 'hold',
                                     'error_code': 'unknown'})
        self.monitor.observe_memory({'code': 'recovery_succeeded', 'stage': 'mcp_verified'})
        self.assertEqual(self.monitor.snapshot()['classification'], 'unknown')
        self.monitor.observe_memory({'code': 'mcp_call', 'tool': 'breath_search'})
        self.monitor.observe_memory({'code': 'retry_succeeded', 'stage': 'mcp_verified',
                                     'tool': 'breath_search', 'attempt': 2})
        self.assertEqual((self.monitor.snapshot()['state'], self.monitor.snapshot()['classification']),
                         ('attention', 'unknown'))

    def test_regular_long_task_update_cannot_verify_pending_side_effect(self):
        self.monitor.observe_tool('write_file', '出错', autonomy=True)
        self.monitor.observe_tool('long_task_update', '成功')
        self.assertEqual((self.monitor.snapshot()['state'], self.monitor.snapshot()['classification']),
                         ('attention', 'unknown'))
    def test_unknown_autonomous_side_effect_keeps_activity_and_private_values_out(self):
        self.monitor.observe_tool('write_file', '出错', autonomy=True,
                                  detail='FICTIONAL_PRIVATE_CHAT E:/private/file.txt')

        self.assertTrue(self.activity.enabled())
        status = self.monitor.snapshot()
        self.assertEqual(status['state'], 'attention')
        self.assertEqual(status['classification'], 'unknown')
        self.assertIn('其他自主活动', status['message'])
        saved = (self.store.root / 'fixture' / 'runtime-status.json').read_text(encoding='utf-8')
        self.assertNotIn('FICTIONAL_PRIVATE_CHAT', saved)
        self.assertNotIn('private/file', saved)

    def test_later_success_clears_a_plain_tool_failure_only(self):
        self.monitor.observe_tool('read_text_file', '出错', autonomy=True)
        self.assertTrue(self.activity.enabled())
        status = self.monitor.snapshot()
        self.assertEqual((status['state'], status['classification']), ('attention', 'safe_to_retry'))
        self.monitor.observe_tool('list_directory', '成功')
        status = self.monitor.snapshot()
        self.assertEqual((status['state'], status['code']), ('recovered', 'tool_recovered'))

        self.monitor.observe_tool('write_file', '出错')   # uncertain side effect: a success must not hide it
        self.monitor.observe_tool('list_directory', '成功')
        self.assertEqual(self.monitor.snapshot()['code'], 'side_effect_result_unknown')

    def test_diagnostic_schema_rejects_payload_fields(self):
        self.monitor.observe_memory({'code': 'mcp_call', 'stage': 'mcp_tool',
                                     'tool': 'hold', 'content': 'FICTIONAL_MEMORY_BODY',
                                     'api_key': 'FICTIONAL_KEY'})
        row = json.loads((self.store.root / 'fixture' / 'runtime-status.json').read_text(
            encoding='utf-8'))
        self.assertEqual(set(row), {'time', 'module', 'state', 'classification', 'code', 'action'})
        self.assertNotIn('FICTIONAL_MEMORY_BODY', json.dumps(row))
        self.assertNotIn('FICTIONAL_KEY', json.dumps(row))

    def test_archived_legacy_unknown_append_can_be_verified_by_owner_http_only(self):
        from veil.autonomy.long_tasks import LongTaskStore
        from veil.core.agent_types import UserError
        from veil.life.life_records import LifeRecords
        from veil.life.life_state import state_brief

        tasks = LongTaskStore(self.store, 'fixture')
        tasks.invoke('long_task_update', {'action': 'create', 'title': 'Before', 'goal': 'Append once'})
        old = tasks.read()
        target = self.root / 'journal.txt'
        target.write_text('already present', encoding='utf-8')
        old['pending_action'] = {'tool': 'append_file', 'target': str(target),
                                 'started_at': old['created_at'], 'verified_in_step': 0}
        tasks.path.write_text(json.dumps(old), encoding='utf-8')
        pending = json.loads(tasks.status_text())['pending_action']
        claim = {'action': 'update', 'task_id': old['task_id'],
                 'resolve_pending': True, 'pending_operation_id': pending['operation_id']}
        self.assertEqual(tasks.invoke('long_task_update', claim)[1], '被拒绝')
        tasks.invoke('long_task_update', {'action': 'update', 'task_id': old['task_id'], 'status': 'blocked'})
        next_task = {'action': 'create', 'title': 'After', 'goal': 'A different task'}
        with patch('veil.autonomy.long_tasks.os.replace', side_effect=OSError('synthetic save failure')):
            with self.assertRaises(UserError):
                tasks.invoke('long_task_update', next_task)
        self.assertEqual(tasks.read()['task_id'], old['task_id'])

        hub = Hub('Fixture', self.activity, media_root=self.root / 'media', data_root=self.store.root)
        hub.chat = SimpleNamespace(cfg=SimpleNamespace(id='fixture'), store=self.store, long_tasks=tasks,
                                   life_records=LifeRecords(self.store, 'fixture'),
                                   user_notices=UserNotices(self.store.root, 'fixture'),
                                   budget=SimpleNamespace(store=self.store), runtime_monitor=self.monitor)
        request = self._start_fixture_http(hub)

        archived_id = 'long-task:' + old['task_id']
        request('/api/life', {'id': archived_id, 'title': 'Edited before retry', 'content': 'Edited goal'})
        self.assertEqual(tasks.invoke('long_task_update', next_task)[1], '成功')
        self.store.append('fixture/long-task-history.jsonl', {
            'task_id': 'pre-status', 'title': 'Previously done', 'updated_at': old['updated_at'],
        })
        life = request('/api/life')['records']
        archived = [row for row in life if row['id'] == archived_id]
        completed = next(row for row in life if row['id'] == 'long-task:pre-status')
        self.assertEqual((completed['state'], completed['completed_at']),
                         ('completed', old['updated_at']))
        self.assertEqual(len(archived), 1)
        self.assertEqual((archived[0]['title'], archived[0]['content'], archived[0]['state']),
                         ('Edited before retry', 'Edited goal', 'blocked'))
        self.assertTrue(archived[0]['read_only'])
        self.assertNotIn('completed_at', archived[0])
        prompt = state_brief(tasks.read(), tasks.history(), (), now()[:10])
        self.assertIn('Edited before retry', prompt)
        self.assertIn('blocked', prompt)
        self.assertNotIn('Before', prompt)

        guard = InvestigationCheckpoint(self.store, 'fixture', tasks).tool_replay_guard(
            autonomy=False, checkpoint_resuming=False, history_events=[],
            regeneration_parent_message_id=None, retry_of_request_id=None)
        args = {'operation': 'append', 'path': str(target), 'content': 'fresh authorised content'}
        self.assertIn('unknown outcome', guard('write_file', args, 'write_file', True, str(target)))
        for number in range(21):
            self.store.append('fixture/tools.jsonl', {
                'request_id': f'wake-{number}', 'call_id': f'call-{number}',
                'tool': 'append_file', 'state': '结果未知', 'time': now(),
                'path': 'other.txt', 'side_effect': True, 'autonomy_run_id': f'autonomy-{number}',
            })
        receipts = request('/api/diagnostics/overview')['unverified_actions']
        legacy = [row for row in receipts if row['request_id'].startswith('legacy-long-task:')]
        self.assertEqual(len(legacy), 1)
        self.assertEqual([row['call_id'] for row in receipts if row not in legacy],
                         [f'call-{number}' for number in range(1, 21)])
        body = {'request_id': legacy[0]['request_id'], 'call_id': legacy[0]['call_id'],
                'outcome': 'executed', 'evidence': 'I saw the previous append in the fixture.'}
        with self.assertRaises(HTTPError):
            request('/api/diagnostics/verify-tool', body, token='invalid')
        self.assertTrue(request('/api/diagnostics/verify-tool', body)['ok'])
        remaining = request('/api/diagnostics/overview')['unverified_actions']
        self.assertEqual(len(remaining), 20)
        self.assertFalse(any(row['request_id'] == body['request_id'] for row in remaining))
        self.assertIsNone(guard('write_file', args, 'write_file', True, str(target)))
        self.assertEqual(target.read_text(encoding='utf-8'), 'already present')
        self.assertNotEqual(tasks.read()['task_id'], old['task_id'])
        with self.assertRaises(HTTPError) as error:
            request('/api/diagnostics/verify-tool', body)
        self.assertEqual(error.exception.code, 409)

    def test_maintenance_http_handoff_and_tool_verification_survive_restart(self):
        def make_hub():
            hub = Hub('Fixture', self.activity, media_root=self.root / 'media', data_root=self.store.root)
            hub.chat = SimpleNamespace(
                cfg=SimpleNamespace(id='fixture'), store=self.store,
                user_notices=UserNotices(self.store.root, 'fixture'),
                budget=SimpleNamespace(store=self.store), runtime_monitor=self.monitor,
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
        self.assertTrue(guard('task-1')('append_file', args, 'append_file', True, 'Lab/synthetic.txt'))
        self.assertIsNone(guard('task-1')('append_file', different, 'append_file', True, 'Lab/synthetic.txt'))
        receipt('wake-1', 'unknown', different, '进行中')
        for _ in range(15):
            self.store.append('fixture/tools.jsonl', {'tool': 'read_text_file', 'state': '成功', 'path': 'other'})
        self.assertTrue(guard()('append_file', different, 'append_file', True, 'Lab/synthetic.txt'))
        self.assertIsNone(guard()('read_text_file', args, 'read_text_file', False))

        hub = make_hub()
        request = self._start_fixture_http(hub)
        hub.chat.user_notices.maintenance_transition('unverified_actions', ['unknown', 1], 'Legacy manual review')
        self.assertEqual(request('/api/events?after=0')['maintenance_attention'], 0)
        settings_notices.publish_maintenance(hub)
        snapshot = request('/api/events?after=0')
        self.assertEqual(snapshot['events'], [])
        self.assertEqual(snapshot['maintenance_attention'], 4)
        diagnostic = request('/api/diagnostics/overview')
        self.assertIn('unknown', {row['call_id'] for row in diagnostic['unverified_actions']})
        self.assertNotIn('unverified_actions', {row['source'] for row in diagnostic['maintenance']})
        texts = [row['text'] for row in diagnostic['maintenance']]
        self.assertEqual(len(texts), 5, texts)
        for expected in ('巡检失败', '待人工核查 8 条，待补来源 7 条',
                         'MCP 服务 fake', '费用账本待人工核实'):
            self.assertTrue(any(expected in text for text in texts), texts)
        self.assertTrue(hub.input_coordinator.is_empty())
        self.assertEqual(hub.chat.user_notices.due_wake(), [])
        self.assertNotIn('待补来源 7 条', hub.chat.user_notices.chat_context())

        handoff = next(row for row in hub.chat.user_notices.maintenance_items() if 'MCP' in row['text'])
        result = request('/api/diagnostics/handoff', {'id': handoff['id']})
        self.assertTrue(result['item']['handled_at'])
        self.assertEqual(request('/api/events?after=0')['maintenance_attention'], 3)
        self.assertNotIn('MCP 服务 fake', hub.chat.user_notices.chat_context())
        experience['recovery']['pending'] = 1
        settings_notices.publish_maintenance(hub)
        self.assertEqual(request('/api/events?after=0')['events'], [])
        restarted = make_hub()
        settings_notices.publish_maintenance(restarted)
        self.assertEqual(restarted.events_after(0), [])
        self.assertEqual(restarted.chat.user_notices.with_history([]), [])
        saved = next(row for row in restarted.chat.user_notices.maintenance_items() if row['id'] == handoff['id'])
        self.assertEqual(saved['handled_at'], result['item']['handled_at'])

        post = {'request_id': 'wake-1', 'call_id': 'unknown', 'outcome': 'not_executed'}
        with self.assertRaises(HTTPError) as error:
            request('/api/diagnostics/verify-tool', post)
        self.assertEqual(error.exception.code, 400)
        hub.chat.bg = BackgroundContext(run_id='wake-1')
        with self.assertRaises(HTTPError) as error:
            request('/api/diagnostics/verify-tool', {**post, 'evidence': 'Operation is still in flight'})
        self.assertEqual(error.exception.code, 409)
        hub.chat.bg = None
        self.assertTrue(request('/api/diagnostics/verify-tool', {**post, 'evidence': 'Synthetic executor did not start.'})['ok'])
        self.assertIsNone(guard()('append_file', different, 'append_file', True, 'Lab/synthetic.txt'))
        with self.assertRaises(HTTPError) as error:
            request('/api/diagnostics/verify-tool', {**post, 'evidence': 'Stale duplicate'})
        self.assertEqual(error.exception.code, 409)
        receipt('wake-2', 'unknown', different, '结果未知')
        self.assertTrue(request('/api/diagnostics/verify-tool', {**post, 'request_id': 'wake-2',
                        'outcome': 'executed', 'evidence': 'Found the matching synthetic executor receipt.'})['ok'])
        self.assertTrue(guard()('append_file', different, 'append_file', True, 'Lab/synthetic.txt'))
        self.assertIsNone(guard()('append_file', args, 'append_file', True, 'Lab/synthetic.txt'))

        mcp['services'][0]['status'] = 'connected'
        self.assertFalse(restarted.chat.mcp_services.recovered)
        settings_notices.publish_maintenance(restarted)
        settings_notices.publish_maintenance(restarted)
        recovered = [row for row in restarted.events_after(0) if '已重新连接' in row['text']]
        self.assertEqual(recovered, [])
        self.assertFalse(any(row['source'] == 'mcp:fake'
                             for row in restarted.chat.user_notices.maintenance_items()))
        mcp['services'][0]['status'] = 'error'
        settings_notices.publish_maintenance(restarted)
        self.assertEqual(next(row['state'] for row in restarted.chat.user_notices.maintenance_items()
                              if row['source'] == 'mcp:fake'), 'error')
        mcp['services'].clear()
        _save_scheduler_status(root, 'fixture', {'status': 'ok'})
        _save_report(root, 'fixture', {
            'scanned_at': now(), 'summary': {'warn_count': 1, 'error_count': 0},
            'checks': [{'id': 'H-2', 'severity': 'warn'}],
        })
        settings_notices.publish_maintenance(restarted)
        items = {row['source']: row for row in restarted.chat.user_notices.maintenance_items()}
        self.assertNotIn('mcp:fake', items)
        self.assertEqual(items['health']['state'], 'warning')
        self.store.append('fixture/autonomy.jsonl', {
            'started_at': '2100-01-01T00:00:00+00:00', 'finished_at': '2100-01-01T00:01:00+00:00',
            'result': '完成',
        })
        self.assertIsNone(guard()('append_file', different, 'append_file', True, 'Lab/synthetic.txt'))

    def test_maintenance_clears_only_superseded_or_empty_work(self):
        from veil.brain.brain_health import runtime_identity
        from veil.system.diagnostic_report import service_error_path

        root = self.store.root
        notices = UserNotices(root, 'fixture')
        worker_state = {'enabled': True, 'available': True, 'last': {'kind': 'error'},
                        'pending_chars': 500, 'recovery': {'pending': 1, 'needs-review': 0, 'needs-source': 0}}
        crash = service_error_path(root)
        crash.write_text('historical failure', encoding='utf-8')
        hub = SimpleNamespace(started_at=crash.stat().st_mtime - 2, chat=SimpleNamespace(
            cfg=SimpleNamespace(id='fixture'), store=self.store, user_notices=notices,
            budget=SimpleNamespace(store=self.store), runtime_monitor=self.monitor,
            experience=SimpleNamespace(status=lambda: worker_state),
        ))
        save_health_settings(root, 'fixture', {'enabled': True, 'schedule': 'every_6h'})
        report = {'scanned_at': now(), 'summary': {'warn_count': 2, 'error_count': 0},
                  'checks': [{'id': 'H-5', 'severity': 'warn'},
                             {'id': 'H-8', 'severity': 'warn', 'runtime': runtime_identity(),
                              'scope': 'current+retained-history'}]}
        _save_report(root, 'fixture', report)
        notices.maintenance_transition('recall_health', 'warning', 'Historical H-8 warning')
        self.monitor.observe_tool('run_command', '\u51fa\u9519', side_effect=True)
        settings_notices.publish_maintenance(hub)
        self.assertEqual({row['source'] for row in notices.maintenance_items()},
                         {'service_exit', 'experience', 'health', 'runtime'})
        hub.started_at = crash.stat().st_mtime + 2
        worker_state.update(pending_chars=0, recovery={'pending': 0, 'needs-review': 0, 'needs-source': 0})
        report['checks'][1]['runtime'] = {'process_started_at': 'old-process'}
        _save_report(root, 'fixture', report)
        settings_notices.publish_maintenance(hub)
        self.assertEqual({row['source'] for row in notices.maintenance_items()}, {'health', 'runtime'})
        self.assertEqual(crash.read_text(encoding='utf-8'), 'historical failure')
        self.assertEqual(self.monitor.snapshot()['classification'], 'unknown')
        worker_state.update(last={'kind': 'error'}, pending_chars=500)
        settings_notices.publish_maintenance(hub)
        self.assertIn('experience', {row['source'] for row in notices.maintenance_items()})
        worker_state['last'] = {'kind': 'checkpoint'}
        settings_notices.publish_maintenance(hub)
        self.assertNotIn('experience', {row['source'] for row in notices.maintenance_items()})
        worker_state['recovery']['needs-source'] = 1
        worker_state['last'] = {'kind': 'error'}
        settings_notices.publish_maintenance(hub)
        self.assertTrue({'experience', 'experience_review'} <= {row['source'] for row in notices.maintenance_items()})

    def test_foreground_failure_needs_the_exact_receipt_not_a_later_success(self):
        from veil.tools.tool_facts import unresolved_foreground_actions, verify_autonomous_action

        for call_id in ('original', 'unrelated'):
            self.store.append('fixture/tools.jsonl', {
                'request_id': 'fixture-turn', 'call_id': call_id, 'tool': 'run_command',
                'state': '\u51fa\u9519', 'time': now(), 'side_effect': True, 'foreground_unknown': True,
            })
        self.monitor.observe_tool('run_command', '\u51fa\u9519', side_effect=True, receipt='foreground:fixture-turn:original')
        self.monitor.observe_tool('run_command', '\u6210\u529f')
        self.assertEqual(self.monitor.snapshot()['classification'], 'unknown')
        self.assertEqual(len(list(unresolved_foreground_actions(self.store, 'fixture'))), 2)
        args = (self.store, 'fixture', 'fixture-turn', 'original', 'not_executed', 'Local parser rejected the script.')
        self.assertFalse(verify_autonomous_action(*args))
        self.assertTrue(verify_autonomous_action(*args, allow_foreground=True))
        self.monitor.verify_tool_receipt('receipt:fixture-turn:original')
        self.assertEqual(self.monitor.snapshot()['classification'], 'safe_recovery')
        self.assertEqual([row['call_id'] for row in unresolved_foreground_actions(self.store, 'fixture')],
                         ['unrelated'])
        self.assertFalse(verify_autonomous_action(*args, allow_foreground=True))

    def test_orphaned_child_write_is_verifiable_only_after_child_exits(self):
        from veil.tools.tool_facts import unresolved_foreground_actions, verify_autonomous_action

        receipt = {'request_id': 'sub-example', 'subagent_id': 'sub-example', 'call_id': 'first',
                   'tool': 'write_file', 'state': '进行中', 'time': now(), 'side_effect': True}
        for row in (receipt, {**receipt, 'call_id': 'completed'},
                    {**receipt, 'call_id': 'completed', 'state': '成功'}):
            self.store.append('fixture/tools.jsonl', row)
        args = (self.store, 'fixture', 'sub-example', 'first', 'executed', 'The temporary file exists.')
        active = {'sub-example'}
        self.assertEqual(list(unresolved_foreground_actions(self.store, 'fixture', active_subagents=active)), [])
        self.assertFalse(verify_autonomous_action(*args, allow_foreground=True, active_subagents=active))
        self.assertEqual([r['call_id'] for r in unresolved_foreground_actions(self.store, 'fixture')], ['first'])
        self.assertTrue(verify_autonomous_action(*args, allow_foreground=True))
        self.assertEqual(list(unresolved_foreground_actions(self.store, 'fixture')), [])

    def test_review_queue_exposes_only_actionable_drafts_and_closes_the_exact_item(self):
        from veil.brain.experience_memory import ExperienceMemory
        from veil.brain.storage.brain_migrate import migrate_role
        from veil.brain.storage.brain_authority import initialize

        cfg = SimpleNamespace(id='fixture', memory={})
        initialize(self.store.root / cfg.id / 'brain.db')
        worker = ExperienceMemory(cfg, self.store, SimpleNamespace(clock=now), None, '', None, {})
        pending = {'ref': 'item-1', 'kind': 'entry', 'id': 'fixture-memory',
                   'title': 'A real review candidate', 'draft': 'Fictional draft', 'seen': 'Old private copy'}
        self.store.append(worker.path, {'kind': 'manual-review', 'source_key': 'synthetic-source',
                                        'time': '2026-12-11T12:00:00Z', 'items': [pending]})
        self.store.append(worker.path, {'kind': 'manual-review', 'source_key': 'other',
                                        'time': '2026-12-11T11:00:00Z',
                                        'items': [{**pending, 'draft': 'Keep the other draft'}]})
        self.store.append(worker.failures_path, {**pending, 'source_key': 'synthetic-source', 'stage': 'fix'})
        migrate_role(self.store, cfg.id)
        worker = ExperienceMemory(cfg, self.store, SimpleNamespace(clock=now), None, '', None, {})
        hub = Hub('Fixture', self.activity, media_root=self.root / 'media', data_root=self.store.root)
        hub.chat = SimpleNamespace(cfg=SimpleNamespace(id='fixture'), experience=worker)
        request = self._start_fixture_http(hub, '/api/diagnostics/memory-review')

        with self.assertRaises(HTTPError):
            request(token='invalid')
        rows = request()['items']
        self.assertEqual(len(rows), 3)
        candidate = next(row for row in rows if row['source_key'] == 'synthetic-source' and row['ref'] == 'item-1')
        self.assertEqual(candidate['draft'], 'Fictional draft')
        self.assertEqual(candidate['memory_id'], 'fixture-memory')
        action = {'action': 'dismiss', 'ref': candidate['ref'], 'source_key': candidate['source_key']}
        self.assertTrue(request(body=action)['ok'])
        self.assertEqual([row['draft'] for row in request()['items']], ['Keep the other draft'])
        restart = ExperienceMemory(cfg, Store(self.store.root), SimpleNamespace(clock=now), None, '', None, {})
        self.assertEqual(restart.recovery_summary()['historical'], 2)
        self.assertNotIn('Fictional draft', (self.store.root / worker.path).read_text(encoding='utf-8'))
        self.assertEqual(restart.failures(), [])
        with self.assertRaises(HTTPError) as error:
            request(body=action)
        self.assertEqual(error.exception.code, 409)

    def test_legacy_desktop_diagnostics_links_still_returns_an_empty_list(self):
        hub = Hub('Fixture', self.activity, data_root=self.store.root)
        hub.chat = SimpleNamespace(cfg=SimpleNamespace(id='fixture'), store=self.store)
        request = self._start_fixture_http(hub)
        self.assertEqual(request('/api/diagnostics/links'), {'items': []})

    def test_saved_sticker_does_not_verify_its_unrecorded_caption_or_allow_replay(self):
        from veil.tools.tool_facts import unresolved_autonomous_actions

        args = {'sticker': 'sample/frog', 'text': 'not recorded'}
        self.store.append('fixture/tools.jsonl', {
            'request_id': 'r', 'call_id': 'r:1:c', 'autonomy_run_id': 'old', 'time': now(),
            'state': '进行中', 'tool': 'send_message', 'side_effect': True,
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
        self.assertIn('unverified', guard('send_message', args, 'send_message', True))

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
