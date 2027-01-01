"""Runtime safety status with fictional events only; no model or paid service."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request, urlopen

from tests.timeline_support import historical_user_receipt
from veil.autonomy.investigation_checkpoint import InvestigationCheckpoint
from veil.brain.brain_health import _save_scheduler_status, save_health_settings
from veil.core.agent_types import now
from veil.core.facts import tool_arguments_hash
from veil.core.veil_agent import ActivityState, Store
from veil.server.web_agent import Hub, start_server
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

    def test_diagnostics_failure_issue_traces_original_provider_record(self):
        from veil.system import diagnostics, request_snapshots

        hub = Hub('Fixture', self.activity, media_root=self.root / 'media', data_root=self.store.root)
        hub.chat = SimpleNamespace(cfg=SimpleNamespace(id='fixture'), store=self.store)
        request = self._start_fixture_http(hub)
        failure = dict(time=now(), model='fixture-model', kind='autonomy', status=503,
                       type='ServiceUnavailable', detail='service unavailable api_key=fixturesecret123',
                       request_id='req-failure', run_id='wake-failure')
        self.store.append('fixture/provider-errors.jsonl', failure)
        self.store.append('fixture/provider-errors.jsonl',
                          dict(failure, request_id='other-req', run_id='other-run', detail='unrelated error'))
        self.store.append('other/provider-errors.jsonl', dict(failure, detail='other role error'))

        issues = request('/api/diagnostics/overview?failures=1')['issues']
        issue = next(row for row in issues if row.get('request_id') == 'req-failure')
        for path in ('request_id=' + issue['request_id'], 'run_id=' + issue['run_id'],
                     'request_id=req-failure&run_id=wake-failure'):
            data = request('/api/diagnostics/trace?' + path)
            self.assertTrue(data['chain']['confirmed'])
            self.assertEqual(data['chain']['note'], '')
            self.assertEqual(data['snapshots'], [])
            [observed] = data['chain']['provider_failures']
            self.assertEqual(observed['status'], 503)
            self.assertIn('service unavailable', observed['detail'])
            self.assertNotIn('fixturesecret123', json.dumps(data))
        mixed = request('/api/diagnostics/trace?request_id=req-failure&run_id=other-run')
        self.assertFalse(mixed['chain']['confirmed'])
        self.assertEqual(mixed['chain']['provider_failures'], [])
        run_only = dict(failure, request_id='', run_id='run-only')
        self.store.append('fixture/provider-errors.jsonl', run_only)
        self.assertEqual(request('/api/diagnostics/trace?run_id=run-only')['chain']['provider_failures'][0]['status'], 503)

        request_snapshots.save(self.store.root, 'fixture', {
            'request_id': 'req-failure', 'step': 1, 'autonomy_run_id': 'wake-failure',
            'blocks': [{'text': 'private snapshot content'}],
        })
        data = request('/api/diagnostics/trace?request_id=req-failure')
        self.assertEqual(data['snapshots'][0]['blocks'], 1)
        self.assertEqual(data['chain']['provider_failures'][0]['status'], 503)
        self.assertNotIn('private snapshot content', json.dumps(data))
        self.assertEqual(diagnostics.trace(self.store.root, 'fixture', request_id='req-failure')['snapshots'],
                         data['snapshots'])

    def test_diagnostics_tool_issue_traces_only_the_clicked_call(self):
        from urllib.parse import urlencode

        hub = Hub('Fixture', self.activity, media_root=self.root / 'media', data_root=self.store.root)
        hub.chat = SimpleNamespace(cfg=SimpleNamespace(id='fixture'), store=self.store)
        request = self._start_fixture_http(hub)
        for req, call, tool in [('aa', 'cc', 'target'), ('aa', 'dd', 'sibling'), ('bb', 'cc', 'other')]:
            self.store.append('fixture/tools.jsonl', {'time': now(), 'tool': tool, 'state': '失败',
                              'request_id': req, 'call_id': call, 'autonomy_run_id': 'wake'})
        chosen = next(row for row in request('/api/diagnostics/overview?failures=1')['issues']
                      if row['title'].startswith('target'))
        query = urlencode({key: chosen[key] for key in ('request_id', 'run_id', 'call_id')})
        chain = request('/api/diagnostics/trace?' + query)['chain']
        self.assertTrue(chain['confirmed'])
        self.assertEqual([row['tool'] for row in chain['tools']], ['target'])
        self.assertEqual(chain['request_ids'], ['aa'])

    def test_diagnostics_duplicate_provider_call_keeps_distinct_tool_outcomes(self):
        from veil.system import diagnostics

        identity = {'time': now(), 'request_id': 'fixture-turn', 'call_id': '2:provider-repeat',
                    'autonomy_run_id': 'fixture-wake', 'side_effect': True}
        self.store.append('fixture/tools.jsonl', {**identity, 'tool': 'append_file', 'state': '进行中'})
        self.store.append('fixture/tools.jsonl', {**identity, 'tool': 'read_notes', 'state': '成功'})
        issues = diagnostics.overview(self.store.root, 'fixture')['issues']
        unknown, = [issue for issue in issues if issue['kind'] == 'unknown_side_effect']
        self.assertIn('append_file', unknown['title'])
        chain = diagnostics.trace(self.store.root, 'fixture', request_id=unknown['request_id'],
                                  run_id=unknown['run_id'], call_id=unknown['call_id'])
        self.assertTrue(chain['confirmed'])
        self.assertIn('多个工具', chain['note'])
        self.assertEqual({item['tool'] for item in chain['tools']}, {'append_file', 'read_notes'})

    def test_diagnostics_wake_trace_reads_multiple_requests_in_one_bounded_snapshot_window(self):
        from veil.system import request_snapshots

        hub = Hub('Fixture', self.activity, media_root=self.root / 'media', data_root=self.store.root)
        hub.chat = SimpleNamespace(cfg=SimpleNamespace(id='fixture'), store=self.store)
        request = self._start_fixture_http(hub)
        for rid in ('first', 'second'):
            self.store.append('fixture/context-log.jsonl', {'time': now(), 'request_id': rid,
                              'autonomy_run_id': 'multi-wake', 'kind': 'autonomy', 'sent': True})
            for step in range(1, 6):
                request_snapshots.save(self.store.root, 'fixture', {
                    'request_id': rid, 'step': step, 'autonomy_run_id': 'multi-wake',
                    'blocks': [{'text': 'private snapshot content'}],
                })
        request_snapshots.save(self.store.root, 'other', {
            'request_id': 'first', 'step': 10, 'autonomy_run_id': 'multi-wake'})
        data = request('/api/diagnostics/trace?run_id=multi-wake')
        self.assertEqual(len(data['snapshots']), 8)
        self.assertEqual({row['request_id'] for row in data['snapshots']}, {'first', 'second'})
        self.assertNotIn('private snapshot content', json.dumps(data))
        self.assertIn('8', data['chain']['snapshot_note'])
        data = request('/api/diagnostics/trace?request_id=first&run_id=multi-wake')
        self.assertEqual([row['request_id'] for row in data['snapshots']], ['first'] * 5)

    def test_diagnostics_snapshot_alone_proves_its_recorded_run_and_role(self):
        from veil.system import request_snapshots

        hub = Hub('Fixture', self.activity, media_root=self.root / 'media', data_root=self.store.root)
        hub.chat = SimpleNamespace(cfg=SimpleNamespace(id='fixture'), store=self.store)
        request = self._start_fixture_http(hub)
        for role, rid, run in (('fixture', 'snapshot-only', 'snapshot-wake'),
                               ('other', 'other-request', 'snapshot-wake'),
                               ('fixture', 'old-format', None)):
            record = request_snapshots.build([{'role': 'user', 'content': 'private fixture'}], {},
                                             request_id=rid, kind='autonomy', model='fixture', autonomy_run_id=run)
            request_snapshots.save(self.store.root, role, record)
        for query in ('request_id=snapshot-only', 'request_id=snapshot-only&run_id=snapshot-wake',
                      'run_id=snapshot-wake'):
            data = request('/api/diagnostics/trace?' + query)
            self.assertTrue(data['chain']['confirmed'])
            self.assertEqual(data['chain']['request_ids'], ['snapshot-only'])
            self.assertEqual([row['request_id'] for row in data['snapshots']], ['snapshot-only'])
            self.assertNotIn('private fixture', json.dumps(data))
        for query in ('request_id=snapshot-only&run_id=wrong', 'run_id=wrong',
                      'request_id=old-format&run_id=snapshot-wake', 'request_id=other-request&run_id=snapshot-wake',
                      'request_id=other-request'):
            data = request('/api/diagnostics/trace?' + query)
            self.assertFalse(data['chain']['confirmed'])
            self.assertEqual(data['snapshots'], [])

    def test_diagnostics_snapshot_run_discovery_is_bounded_without_losing_exact_request_read(self):
        from os import utime

        from veil.system import request_snapshots

        hub = Hub('Fixture', self.activity, media_root=self.root / 'media', data_root=self.store.root)
        hub.chat = SimpleNamespace(cfg=SimpleNamespace(id='fixture'), store=self.store)
        request = self._start_fixture_http(hub)
        old = request_snapshots.build([], {}, request_id='older-request', kind='autonomy', model='fixture',
                                      autonomy_run_id='older-wake')
        request_snapshots.save(self.store.root, 'fixture', old)
        directory = request_snapshots.folder(self.store.root, 'fixture')
        old_path = next(directory.glob('older-request.*.json'))
        utime(old_path, (1, 1))
        # Simulate the retained files of more recent requests; no provider calls.
        for i in range(request_snapshots.TRACE_SCAN_LIMIT):
            rid, step = f'newer-{i // 12}', i % 12 + 1
            (directory / f'{rid}.{step}.json').write_text(
                json.dumps({'request_id': rid, 'step': step, 'autonomy_run_id': 'newer-wake'}), encoding='utf-8')
        data = request('/api/diagnostics/trace?run_id=older-wake')
        self.assertFalse(data['chain']['confirmed'])
        self.assertIn('400', data['chain']['snapshot_note'])
        self.assertEqual(data['snapshots'], [])
        exact = request('/api/diagnostics/trace?request_id=older-request&run_id=older-wake')
        self.assertTrue(exact['chain']['confirmed'])
        self.assertEqual([row['request_id'] for row in exact['snapshots']], ['older-request'])

    def test_diagnostics_trace_matches_only_exact_glance_and_dream_fact(self):
        from veil.system import diagnostics

        stamp = now()
        self.store.replace('fixture/glance-last.json', {'activity': {
            'started_at': stamp, 'result': '失败', 'result_reason': 'image_unsupported',
            'note': 'private glance note', 'tools': [], 'foreground': {},
        }})
        self.store.append('fixture/cognitive-consolidation-runs.jsonl', {
            'run_id': 'cons-log', 'started_at': stamp, 'finished_at': stamp, 'status': 'failed',
            'reason': 'ledger_unavailable', 'note': 'private dream note',
        })
        self.store.replace('fixture/cognitive-consolidation-state.json', {
            'last_run_id': 'cons-state', 'last_status': 'failed', 'last_run_at': stamp,
            'last_reason': 'inputs_unavailable',
        })
        for run_id, field, reason in (('glance:' + stamp, 'glance', 'image_unsupported'),
                                      ('cons-log', 'dream', 'ledger_unavailable'),
                                      ('cons-state', 'dream', 'inputs_unavailable')):
            chain = diagnostics.trace(self.store.root, 'fixture', run_id=run_id)
            self.assertTrue(chain['confirmed'])
            self.assertIn(reason, json.dumps(chain[field]))
            self.assertNotIn('private', json.dumps(chain))
        self.store.replace('fixture/glance-last.json', {'activity': {
            'started_at': stamp, 'result': '完成', 'result_reason': 'private glance note', 'note': 'private glance note'}})
        self.assertNotIn('private', json.dumps(diagnostics.trace(self.store.root, 'fixture', run_id='glance:' + stamp)))
        # A replaced glance has no historical result row. Its original provider
        # failure remains attributable without claiming the latest glance was that run.
        self.store.append('fixture/provider-errors.jsonl', {
            'time': stamp, 'run_id': 'glance:previous', 'request_id': 'old-glance-request',
            'status': 503, 'detail': 'fixture lost connection',
        })
        old = diagnostics.trace(self.store.root, 'fixture', run_id='glance:previous')
        self.assertTrue(old['confirmed'])
        self.assertNotIn('glance', old)
        self.assertEqual(old['provider_failures'][0]['status'], 503)
        self.assertIn('不在当前记录窗口', old['note'])
        for run_id in ('glance:old', 'cons-old'):
            self.assertFalse(diagnostics.trace(self.store.root, 'fixture', run_id=run_id)['confirmed'])

    def test_diagnostics_trace_projects_late_delivery_from_matching_receipt(self):
        from veil.system import diagnostics

        stamp = now()
        self.store.append('fixture/autonomy.jsonl', {
            'started_at': stamp, 'result': '\u6401\u7f6e', 'awaiting_delivery': True,
            'tools': [{'tool': 'bubble_up', 'state': '\u5df2\u6682\u7f13', 'queued_ids': ['queued']}],
        })
        self.store.append('fixture/chat.jsonl', {'message_id': 'queued', 'autonomy_run_id': 'unrelated'})
        before = diagnostics.trace(self.store.root, 'fixture', run_id=stamp)
        self.assertEqual(before['autonomy']['result'], '\u6401\u7f6e')
        self.store.append('fixture/chat.jsonl', {'message_id': 'queued', 'autonomy_run_id': stamp})
        after = diagnostics.trace(self.store.root, 'fixture', run_id=stamp)
        self.assertEqual(after['autonomy']['result'], '\u5df2\u7ed3\u675f')
        self.assertEqual(self.store.read('fixture/autonomy.jsonl')[-1]['result'], '\u6401\u7f6e')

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
