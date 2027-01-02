"""Ticket 432: read-only diagnostics (fictional data only, no model, no network)."""
import io
import json
import os
import shutil
import tempfile
import unittest
import uuid
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.system import diagnostics
from veil.system.diagnostics import (
    config_findings,
    overview,
    recent_issues,
    report_text,
)


def iso(minutes_ago=0):
    return (datetime.now().astimezone() - timedelta(minutes=minutes_ago)).isoformat(timespec='seconds')


def write_rows(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8') as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + '\n')
    return path


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    return path


class Base(unittest.TestCase):
    def setUp(self):
        # mkdtemp() creates 0700 folders that some restricted Windows sandboxes
        # cannot write into; a plain mkdir under the same temp root always works.
        base = Path(os.environ.get('VEIL_TEST_TMPDIR') or tempfile.gettempdir())
        self.root = base / ('veil-diag-' + uuid.uuid4().hex[:10])
        self.root.mkdir(parents=True)
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))
        self.role = 'test'
        self.role_root = self.root / self.role

    def tool_row(self, **kwargs):
        row = {'time': iso(5), 'tool': kwargs.pop('tool', 'peek_screen'),
               'path': 'x', 'state': kwargs.pop('state', '被拒绝'),
               'request_id': kwargs.pop('request_id', 'req-1')}
        row.update(kwargs)
        return row


class DenialTests(Base):
    def test_refusal_reports_the_stored_reason_without_attributing_it_to_a_pending_approval(self):
        write_json(self.role_root / 'pending-approvals.json', {'version': 1, 'items': [
            {'id': 'a1', 'run_id': 'wake-1', 'tool': 'browser', 'status': 'pending', 'created_at': iso(5)}]})
        write_rows(self.role_root / 'tools.jsonl', [
            self.tool_row(autonomy_run_id='wake-1', detail='Permission denied at fixture path.'),
            self.tool_row(autonomy_run_id='wake-1', tool='scribble', detail=''),
        ])
        result = overview(self.root, self.role)
        denial = {row['title']: row['detail'] for row in result['issues'] if row['kind'] == 'denial'}
        self.assertEqual(denial, {
            'peek_pc_screen 被拒绝': 'Permission denied at fixture path.',
            'scribble 被拒绝': '这条记录没有保留拒绝原因。',
        })
        self.assertNotIn('recovery', result)


class ConfigTests(Base):
    def test_a_group_over_budget_becomes_a_finding_with_its_tools(self):
        inventory = {'over': [{'kind': 'group', 'group': 'garden_more', 'bytes': 15911, 'limit': 12000}],
                     'rows': [{'name': 'mcp__galatea_garden__drift_bottle', 'group': 'garden_more'},
                              {'name': 'hold', 'group': None}]}
        findings = config_findings(inventory)
        finding = next(item for item in findings if item['id'] == 'budget-group-garden_more')
        self.assertIn('花园其他', finding['title'])
        self.assertIn('超出', finding['detail'])
        self.assertEqual(finding['tools'], ['mcp__galatea_garden__drift_bottle'])
        self.assertEqual(finding['level'], 'warning')

    def test_no_inventory_is_unknown_and_never_healthy(self):
        findings = config_findings(None)
        self.assertEqual(findings[0]['id'], 'budget-unknown')
        self.assertEqual(findings[0]['level'], 'unknown')

    def test_readiness_uses_the_active_provider_including_subscription_routes(self):
        provider = {'model': 'fixture', 'protocol': 'chatgpt_plan', 'base_url': 'https://example.invalid'}
        available = Mock(return_value=True)
        chat = SimpleNamespace(cfg=SimpleNamespace(provider=provider, models=SimpleNamespace(_key_available=available)))
        self.assertEqual(config_findings({}, chat), [])
        available.assert_called_once_with(provider)
        available.return_value = False
        self.assertEqual(config_findings({}, chat)[0]['id'], 'model-key-missing')


class IssueTests(Base):
    def test_provider_errors_only_confirm_recovery_after_reported_usage_on_the_same_request(self):
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': iso(30), 'model': 'm', 'status': 503, 'type': 'InternalServerError', 'detail': 'relay down'},
            {'time': iso(20), 'model': 'm', 'status': 401, 'type': 'AuthenticationError', 'detail': 'bad key',
             'request_id': 'req-9', 'kind': 'autonomy', 'run_id': 'wake-9'},
        ])
        write_rows(self.role_root / 'context-log.jsonl', [
            {'time': iso(5), 'request_id': 'different-request', 'sent': True, 'usage_status': 'reported'},
            {'time': iso(3), 'request_id': 'req-9', 'sent': True, 'usage_status': 'preflight'},
        ])
        rows = {row['request_id']: row for row in recent_issues(self.root, self.role, hours=72)}
        self.assertFalse(rows['']['confirmed'])
        self.assertIn('旧记录', rows['']['note'])
        self.assertTrue(rows['req-9']['confirmed'])
        self.assertEqual((rows['req-9']['run_id'], rows['req-9']['kind'], rows['req-9']['recovery']),
                         ('wake-9', 'model_error', 'unknown'))

        with (self.role_root / 'context-log.jsonl').open('a', encoding='utf-8') as handle:
            handle.write(json.dumps({'time': iso(1), 'request_id': 'req-9', 'sent': True,
                                     'usage_status': 'reported', 'kind': 'chat'}) + '\n')
        recovered = next(row for row in recent_issues(self.root, self.role) if row['request_id'] == 'req-9')
        self.assertEqual(recovered['recovery'], 'confirmed')

    def test_module_and_both_reports_agree_on_a_retained_response_without_usage(self):
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': iso(9), 'status': 503, 'type': 'fixture', 'request_id': 'req-first'}])
        write_rows(self.role_root / 'context-log.jsonl', [
            {'time': iso(8), 'request_id': 'req-first', 'kind': 'tool_step_context', 'usage_status': 'missing',
             'sent': True, 'latency_seconds': 1.25},
            *[{'time': iso(7), 'request_id': 'unrelated', 'sent': False}] * 205])
        for compact in (False, True):
            result = overview(self.root, self.role, failures_only=compact)
            issue, = result['issues']
            self.assertEqual(issue['recovery'], 'confirmed')
            if not compact:
                model = next(m for m in result['modules'] if m['id'] == 'model')
                self.assertEqual(model['state'], 'observed')

    def test_autonomy_failure_and_budget_pose_are_kept_apart(self):
        write_rows((self.role_root / 'autonomy.jsonl'), [
            {'started_at': iso(60), 'finished_at': iso(50), 'result': '失败',
             'result_reason': '请求失败，接口返回 HTTP 401'},
            {'started_at': iso(40), 'finished_at': iso(35), 'result': '搁置',
             'result_reason': '后台预算不足'}])
        rows = recent_issues(self.root, self.role, hours=72)
        kinds = {row['kind'] for row in rows}
        self.assertIn('autonomy_失败', kinds)
        self.assertIn('autonomy_搁置', kinds)
        self.assertIn('预算', next(row for row in rows if row['kind'] == 'autonomy_搁置')['detail'])

    def test_unknown_side_effect_requires_a_human_check(self):
        write_json((self.role_root / 'investigation-checkpoint.json'), {
            'id': 'c', 'goal': 'g', 'request_id': 'r', 'status': 'active', 'updated_at': iso(10),
            'evidence': [{'time': iso(8), 'tool': 'scribble', 'call': 'x', 'state': '结果未知',
                          'source': 's', 'evidence': 'e', 'read_only': False}]})
        rows = recent_issues(self.root, self.role, hours=72)
        row = next(item for item in rows if item['kind'] == 'unknown_side_effect')
        self.assertEqual(row['severity'], 'attention')
        self.assertIn('核对', row['note'])

        write_rows(self.role_root / 'tools.jsonl', [
            self.tool_row(state='出错', time=iso(10), detail='Fictional tool failure'),
            self.tool_row(state='被拒绝', time=iso(7), detail='Fictional permission check'),
            self.tool_row(tool='shell', state='出错', time=iso(5), foreground_unknown=True,
                          side_effect=True, detail='Fixture transport disconnected'),
        ])
        projected = next(item for item in recent_issues(self.root, self.role, limit=1))
        self.assertEqual(projected['kind'], 'unknown_side_effect')
        self.assertEqual(projected['detail'], 'Fixture transport disconnected')
        failures = recent_issues(self.root, self.role, hours=72, limit=1, failures_only=True)
        self.assertEqual([item['kind'] for item in failures], ['tool_error'])
        self.assertIn('Fictional tool failure', report_text(self.root, self.role,
                      issue_id=failures[0]['id'], failures_only=True))
        self.assertIn('Fictional permission check', report_text(self.root, self.role))
        report = report_text(self.root, self.role, failures_only=True)
        self.assertIn('Fictional tool failure', report)
        self.assertNotIn('Fictional permission check', report)
        self.assertNotIn('Fixture transport disconnected', report)

    def test_checkpoint_only_issue_traces_the_same_uncertain_call_without_private_evidence(self):
        item = {'time': iso(3), 'request_id': 'req-old', 'call_id': 'call-old', 'tool': 'scribble',
                'state': '结果未知', 'read_only': False, 'evidence': 'private checkpoint content'}
        write_json(self.role_root / 'investigation-checkpoint.json', {'evidence': [item, item]})
        issue, = overview(self.root, self.role)['issues']
        for ids in ({'request_id': issue['request_id']}, {'call_id': issue['call_id']}):
            chain = diagnostics.trace(self.root, self.role, **ids)
            self.assertTrue(chain['confirmed'])  # Association only; the action is still unconfirmed.
            receipt, = chain['tools']
            self.assertEqual((receipt['source'], receipt['state']), ('checkpoint', '结果未确认'))
            self.assertNotIn('private', json.dumps(chain))
        item.pop('request_id')
        write_json(self.role_root / 'investigation-checkpoint.json', {'evidence': [item]})
        self.assertFalse(overview(self.root, self.role)['issues'][0]['confirmed'])
        self.assertFalse(diagnostics.trace(self.root, self.role, call_id='call-old')['confirmed'])

    def test_checkpoint_uses_latest_exact_terminal_tool_receipt(self):
        unknown = {'time': iso(8), 'tool': 'write_file', 'call': 'saved-signature', 'state': '结果未知',
                   'source': 'Lab/demo', 'evidence': 'started', 'read_only': False}
        write_json(self.role_root / 'investigation-checkpoint.json', {
            'evidence': [{**unknown, 'request_id': 'known', 'call_id': 'same'},
                         {**unknown, 'request_id': 'other', 'call_id': 'same'},
                         {**unknown, 'request_id': 'different-tool', 'call_id': 'same'},
                         {**unknown, 'request_id': 'read-only', 'call_id': 'read', 'read_only': True}]})
        original = {'time': iso(8), 'tool': 'scribble', 'request_id': 'known', 'call_id': 'same'}
        write_rows(self.role_root / 'tools.jsonl', [
            {**original, 'state': '进行中'}, {**original, 'state': '结果未确认'},
            {**original, 'state': '已核实未执行'},
            {**original, 'request_id': 'different-tool', 'tool': 'shell', 'state': '已核实未执行'}])
        for data in (overview(self.root, self.role), overview(self.root, self.role, hub=SimpleNamespace())):
            waiting = [item for item in data['issues'] if item['kind'] == 'unknown_side_effect']
            self.assertEqual([item['request_id'] for item in waiting], ['other', 'different-tool'])
        self.assertEqual(report_text(self.root, self.role).count('scribble 的结果没有确认'), 2)

    def test_checkpoint_and_ledger_project_one_call_before_applying_the_time_window(self):
        ledger = self.role_root / 'tools.jsonl'
        checkpoint = self.role_root / 'investigation-checkpoint.json'
        call = {'time': iso(12), 'request_id': 'r', 'call_id': 'c', 'tool': 'scribble',
                'state': '结果未确认', 'detail': 'transport disconnected', 'side_effect': True}
        write_rows(ledger, [call])
        issue = overview(self.root, self.role)['issues'][0]
        legacy = {'time': iso(8), 'request_id': 'r', 'call_id': 'c', 'tool': 'write_file',
                  'state': '结果未知', 'read_only': False}
        write_json(checkpoint, {'evidence': [legacy, {**legacy, 'call_id': 'other'},
                                             {**legacy, 'tool': 'shell'}]})

        def waiting():
            return [row for row in overview(self.root, self.role, hours=1)['issues']
                    if row['kind'] == 'unknown_side_effect']

        rows = waiting()
        self.assertEqual(len(rows), 3)
        self.assertIn(issue, rows)
        self.assertEqual({row['call_id'] for row in rows}, {'c', 'other'})
        self.assertTrue(any(row['title'].startswith('shell') for row in rows))

        # An old receipt isn't made recent by a newer checkpoint, and later verification
        # settles that same call without suppressing other calls or tools.
        old = {**call, 'time': iso(80)}
        write_rows(ledger, [old])
        self.assertEqual(len(waiting()), 2)
        write_rows(ledger, [old, {**call, 'state': '已核实执行', 'verified_by': 'user', 'time': iso(1)}])
        self.assertEqual(len(waiting()), 2)



class ReportTests(Base):
    def test_the_offline_report_shows_sections_and_errors_without_private_chat(self):
        write_rows(self.role_root / 'chat.jsonl', [
            {'time': iso(5), 'role': 'user', 'content': 'PRIVATE-CHAT-TEXT', 'request_id': 'req-1'}])
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': iso(4), 'model': 'm', 'status': 503, 'type': 'X', 'detail': 'down', 'request_id': 'req-1'}])
        write_rows(self.role_root / 'tools.jsonl', [
            self.tool_row(detail='arguments are not a valid JSON object')])
        write_rows(self.role_root / 'autonomy.jsonl', [
            {'started_at': iso(30), 'finished_at': iso(20), 'result': '失败',
             'result_reason': '接口返回 HTTP 503'}])
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            self.assertEqual(diagnostics.main(['--data-root', str(self.root), '--role', self.role]), 0)
        text = buffer.getvalue()
        for marker in ('VEIL 诊断报告', '【模块状态】', '异常与拒绝',
                       'HTTP 503', '自主活动失败', 'arguments are not a valid JSON object'):
            self.assertIn(marker, text)
        self.assertNotIn('PRIVATE-CHAT-TEXT', text)

    def test_overview_reuses_persisted_evidence_and_live_probes(self):
        when = iso(2)
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': when, 'request_id': 'fixture-request', 'status': 503, 'type': 'offline-fixture'}])
        mcp = SimpleNamespace(view=Mock(return_value={'enabled': True, 'services': [
            {'id': 'test-local', 'status': 'error', 'enabled': True}]}),
            errors={'test-local': 'fixture disconnected'}, error_times={'test-local': when})
        experience = SimpleNamespace(status=Mock(return_value={'enabled': True, 'available': True, 'recovery': {}}))
        live = SimpleNamespace(ready=True, chat=SimpleNamespace(mcp_services=mcp, experience=experience))
        with patch.object(diagnostics, '_rows', wraps=diagnostics._rows) as read:
            data = overview(self.root, self.role, hub=live)
        paths = [call.args[0] for call in read.call_args_list]
        for source in ('tools.jsonl', 'provider-errors.jsonl', 'context-log.jsonl',
                       'autonomy.jsonl', 'memory/_agent/diagnostics.jsonl'):
            self.assertEqual(paths.count(self.root / self.role / source), 1, source)
        mcp.view.assert_not_called()
        experience.status.assert_not_called()
        self.assertTrue(any(row['kind'] == 'mcp_error' for row in data['issues']))
        self.assertTrue(any(row['request_id'] == 'fixture-request' for row in data['issues']))

    def test_offline_report_reads_current_evidence_without_caching_a_live_status(self):
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': iso(1), 'request_id': 'latest-error', 'status': 503, 'type': 'relay-down'}])
        text = report_text(self.root, self.role)
        self.assertIn('离线读取，实时状态未知', text)
        self.assertIn('latest-error', text)
        self.assertNotIn('已运行', text)


class ModuleTests(Base):
    def test_a_failed_tool_is_reported_with_evidence(self):
        write_rows((self.role_root / 'tools.jsonl'), [
            {'time': iso(30), 'tool': 'peek_screen', 'state': '成功', 'request_id': 'r'},
            {'time': iso(5), 'tool': 'peek_screen', 'state': '出错', 'detail': 'window',
             'request_id': 'r'}])
        modules = {module['id']: module for module in overview(self.root, self.role)['modules']}
        self.assertEqual(modules['tools']['state'], 'error')
        self.assertIn('peek_pc_screen', modules['tools']['reason'])
        self.assertTrue(modules['tools']['last_ok_at'])

    def test_tool_and_memory_module_states_follow_canonical_receipts(self):
        ledger = self.role_root / 'tools.jsonl'
        base = {'tool': 'hold', 'request_id': 'r', 'call_id': 'c'}
        unknown = {**base, 'time': iso(9), 'state': '出错', 'foreground_unknown': True}
        write_rows(ledger, [unknown, {**base, 'call_id': 'approval', 'time': iso(8),
                                     'state': '成功', 'fact_status': 'confirmation_required'}])

        def states():
            data = overview(self.root, self.role)
            return {row['id']: row['state'] for row in data['modules']}, {row['kind'] for row in data['issues']}

        modules, kinds = states()
        self.assertEqual((modules['tools'], modules['memory']), ('unknown', 'unknown'))
        self.assertEqual(kinds, {'unknown_side_effect', 'service_confirmation'})
        write_rows(ledger, [unknown, {**base, 'time': iso(1), 'state': '已核实执行', 'verified_by': 'user'}])
        modules, kinds = states()
        self.assertEqual((modules['tools'], modules['memory']), ('observed', 'observed'))
        self.assertEqual(kinds, set())

    def test_overview_never_raises_on_garbage(self):
        (self.root / self.role).mkdir(parents=True, exist_ok=True)
        (self.root / self.role / 'tools.jsonl').write_text('not json\n', encoding='utf-8')
        self.assertEqual(recent_issues(self.root, self.role), [])
        data = overview(self.root, self.role)
        self.assertIn('modules', data)
        self.assertIn('config', data)
        self.assertIn('counts', data)


class ReviewFixTests(Base):
    def test_live_failures_do_not_build_the_report_only_sections(self):
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': iso(4), 'status': 503, 'request_id': 'fixture-failure'}])
        hub = SimpleNamespace(chat=SimpleNamespace(experience=SimpleNamespace(
            status=Mock(side_effect=AssertionError('report-only computation')))))
        write_rows(self.role_root / 'autonomy.jsonl', [{
            'started_at': iso(4), 'result': '搁置', 'awaiting_delivery': True,
            'tools': [{'tool': 'bubble_up', 'queued_ids': ['pending']}] }])
        from veil.system import diagnostic_report
        with patch.object(diagnostic_report, 'read_observations', wraps=diagnostic_report.read_observations) as reads:
            result = overview(self.root, self.role, hub=hub, failures_only=True)
        self.assertTrue(all(call.kwargs.get('limit') for call in reads.call_args_list))
        self.assertTrue({'config', 'modules'}.isdisjoint(result))
        self.assertIn('fixture-failure', {row['request_id'] for row in result['issues']})
        self.assertNotIn('recovery', result)
        hub.chat.experience.status.assert_not_called()

    def test_run_trace_uses_its_own_requests_and_redacts_details(self):
        write_rows((self.role_root / 'tools.jsonl'), [
            {'time': iso(30), 'tool': 'tool-a', 'state': '成功', 'request_id': 'req-A',
             'autonomy_run_id': 'wake-1', 'call_id': 'c1'},
            {'time': iso(20), 'tool': 'tool-b', 'state': '出错', 'request_id': 'req-B',
             'autonomy_run_id': 'wake-1', 'call_id': 'c2',
             'detail': 'api_key=abcd1234 https://user:pass@127.0.0.1/x'},
            {'time': iso(10), 'tool': 'tool-c', 'state': '成功', 'request_id': 'req-C',
             'autonomy_run_id': 'wake-2', 'call_id': 'c3'}])
        write_rows((self.role_root / 'context-log.jsonl'), [
            {'time': iso(29), 'request_id': 'req-A', 'autonomy_run_id': 'wake-1',
             'kind': 'autonomy', 'sent': True},
            {'time': iso(19), 'request_id': 'req-B', 'autonomy_run_id': 'wake-1',
             'kind': 'tool_step_context', 'sent': True}])
        write_rows((self.role_root / 'chat.jsonl'), [
            {'time': iso(25), 'role': 'user', 'content': 'UNRELATED-CHAT',
             'request_id': 'req-C'}])
        chain = diagnostics.trace(self.root, self.role, run_id='wake-1')
        self.assertEqual(sorted(chain['request_ids']), ['req-A', 'req-B'])
        self.assertEqual([tool['tool'] for tool in chain['tools']], ['tool-a', 'tool-b'])
        self.assertEqual(chain['messages'], [])
        self.assertEqual(len(chain['model_calls']), 2)
        text = json.dumps(chain, ensure_ascii=False)
        self.assertNotIn('abcd1234', text)
        self.assertNotIn('user:pass', text)
        self.assertIn('[已隐藏]', text)

    def test_trace_survives_malformed_historical_tool_name(self):
        write_rows(self.role_root / 'tools.jsonl', [
            {'time': iso(5), 'request_id': 'req-A', 'tool': ['broken'], 'state': '成功'},
            {'time': iso(4), 'request_id': 'req-A', 'tool': 'legacy', 'canonical_name': {'bad': 1}},
            {'time': iso(3), 'request_id': 'req-A', 'tool': 'write_file', 'state': '成功'}])
        chain = diagnostics.trace(self.root, self.role, request_id='req-A')
        self.assertEqual([r['tool'] for r in chain['tools']], ['', '', 'scribble'])

    def test_missing_or_unrelated_ids_do_not_confirm_a_trace(self):
        write_rows(self.role_root / 'tools.jsonl', [
            {'request_id': 'req-A', 'autonomy_run_id': 'wake-a', 'tool': 'first'},
            {'request_id': 'req-B', 'autonomy_run_id': 'wake-b', 'tool': 'second'}])
        absent = diagnostics.trace(self.root, self.role, request_id='missing')
        self.assertFalse(absent['confirmed'])
        mixed = diagnostics.trace(self.root, self.role, request_id='req-B', run_id='wake-a')
        self.assertFalse(mixed['confirmed'])
        self.assertEqual(mixed['tools'], [])
        self.assertEqual(mixed['request_ids'], [])

    def test_reused_call_id_needs_its_request_and_missing_evidence_remains_unknown(self):
        path = self.role_root / 'tools.jsonl'
        write_rows(path, [{'time': iso(4), 'request_id': rid, 'call_id': call, 'tool': rid,
                           'state': '成功', 'autonomy_run_id': 'shared-wake'}
                          for rid, call in (('req-one', 'same'), ('req-two', 'same'), ('req-one', 'another'))])
        ambiguous = diagnostics.trace(self.root, self.role, call_id='same')
        self.assertFalse(ambiguous['confirmed'])
        self.assertEqual(ambiguous['tools'], [])
        exact = diagnostics.trace(self.root, self.role, request_id='req-one', call_id='same')
        self.assertEqual(exact['request_ids'], ['req-one'])
        self.assertEqual([(t['tool'], t['call_id']) for t in exact['tools']], [('req-one', 'same')])
        self.assertFalse(diagnostics.trace(self.root, self.role, request_id='req-one', call_id='missing')['confirmed'])
        write_rows(self.role_root / 'provider-errors.jsonl',
                   [{'time': iso(5), 'request_id': 'older', 'status': 503}] +
                   [{'time': iso(4), 'request_id': 'recent', 'status': 503}] * 400)
        write_json(self.role_root / 'investigation-checkpoint.json', {'evidence': 123})
        self.assertTrue(diagnostics.trace(self.root, self.role, request_id='recent')['confirmed'])
        outside = diagnostics.trace(self.root, self.role, request_id='older')
        self.assertFalse(outside['confirmed'])
        self.assertIn('记录窗口', outside['note'])
        path.unlink()
        path.mkdir()  # An unreadable ledger is not evidence that the tool never ran.
        unknown = diagnostics.trace(self.root, self.role, request_id='req-one')
        self.assertFalse(unknown['confirmed'])
        self.assertIn('不能据此判断是否执行', unknown['note'])

    def test_corrupt_offline_dream_settings_are_unknown(self):
        path = self.role_root / 'cognitive-consolidation.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{bad json', encoding='utf-8')
        def current():
            return next(x['state'] for x in overview(self.root, self.role)['modules'] if x['id'] == 'consolidation')
        self.assertEqual(current(), 'unknown')
        write_json(path, {'enabled': False})
        self.assertEqual(current(), 'paused')

    def test_trace_limits_request_and_bare_call_to_their_own_records(self):
        write_rows((self.role_root / 'tools.jsonl'), [
            {'time': iso(30), 'tool': 'tool-a', 'state': '成功', 'request_id': 'req-A'},
            {'time': iso(10), 'tool': 'tool-b', 'state': '成功', 'request_id': 'req-B'},
            {'time': iso(20), 'tool': 'standalone', 'state': '成功', 'call_id': 'call-only'}])
        write_rows((self.role_root / 'chat.jsonl'), [
            {'time': iso(31), 'role': 'user', 'content': 'one', 'request_id': 'req-A'},
            {'time': iso(11), 'role': 'user', 'content': 'two', 'request_id': 'req-B'}])
        write_rows(self.root / self.role / 'context-log.jsonl', [
            {'time': iso(29), 'request_id': 'req-A', 'kind': 'chat', 'sent': True}])
        write_rows(self.root / 'costs.jsonl', [
            {'id': 'req-A', 'type': 'reserve', 'character': self.role, 'amount': 0.04, 'category': 'chat', 'model': 'fixture'},
            {'id': 'req-A', 'type': 'dispatch'}, {'id': 'req-A', 'type': 'settle', 'amount': 0.02},
            {'id': 'req-B', 'type': 'reserve', 'character': 'other', 'amount': 0.03},
            {'id': 'req-B', 'type': 'settle', 'amount': 0.03}])
        chain = diagnostics.trace(self.root, self.role, request_id='req-A')
        self.assertEqual([row['amount'] for row in chain['costs']], [0.04, None, 0.02])
        self.assertEqual([(row['category'], row['model']) for row in chain['costs']], [('chat', 'fixture')] * 3)
        self.assertEqual(chain['context'][0]['kind'], 'chat')
        self.assertEqual(chain['request_ids'], ['req-A'])
        self.assertEqual(len(chain['messages']), 1)
        self.assertEqual([tool['tool'] for tool in chain['tools']], ['tool-a'])
        chain = diagnostics.trace(self.root, self.role, call_id='call-only')
        self.assertFalse(chain['confirmed'])
        self.assertEqual([tool['tool'] for tool in chain['tools']], ['standalone'])
        self.assertEqual(chain['context'], [])
        self.assertEqual(chain['messages'], [])
        self.assertFalse(diagnostics.trace(self.root, self.role, call_id='missing')['confirmed'])

    def test_trace_costs_require_a_visible_reservation_for_the_current_role(self):
        from veil.core.budget import Budget
        from veil.system.ledger_recovery import Store

        store = Store(self.root)
        budget = Budget(store)
        ours = budget.reserve_amount(self.role, 'own-fixture', '0.20', 'fixture')
        theirs = budget.reserve_amount('other', 'other-fixture', '0.30', 'fixture')
        for reservation in (ours, theirs):
            budget.mark_dispatched(reservation[0])
            budget.settle_estimate(reservation, settled_amount='0.10')
        own = diagnostics.trace(self.root, self.role, request_id=ours[0])
        self.assertTrue(own['confirmed'])
        self.assertEqual([row['type'] for row in own['costs']], ['reserve', 'dispatch', 'settle'])
        self.assertEqual(own['costs'][-1]['amount'], '0.10')
        for role, other_id in ((self.role, theirs[0]), ('other', ours[0])):
            foreign = diagnostics.trace(self.root, role, request_id=other_id)
            self.assertFalse(foreign['confirmed'])
            self.assertNotIn('costs', foreign)
        store.append('costs.jsonl', {'id': 'old-orphan', 'type': 'settle', 'amount': '0.40'})
        old = diagnostics.trace(self.root, self.role, request_id='old-orphan')
        self.assertFalse(old['confirmed'])
        self.assertNotIn('costs', old)
        store.append('costs.jsonl', {'id': 'no-owner', 'type': 'reserve', 'amount': '0.20'})
        legacy = diagnostics.trace(self.root, self.role, request_id='no-owner')
        self.assertFalse(legacy['confirmed'])
        self.assertNotIn('costs', legacy)

    def test_redaction_covers_key_values_and_url_credentials(self):
        text = diagnostics.redact_text(
            'api_key=abcd1234 password: "hunter2" https://user:pass@example.test/x '
            'sk-abcdefghijklmnop Bearer abcdefghijkl')
        for secret in ('abcd1234', 'hunter2', 'user:pass', 'sk-abcdefghijklmnop', 'abcdefghijkl'):
            self.assertNotIn(secret, text)
        self.assertIn('[已隐藏]', text)




    def test_mcp_issue_ids_do_not_change_between_refreshes(self):
        first = diagnostics.recent_issues(self.root, self.role,
                                          mcp_errors={'galatea': 'start timeout'})
        second = diagnostics.recent_issues(self.root, self.role,
                                           mcp_errors={'galatea': 'start timeout'})
        mcp_first = [row for row in first if row['kind'] == 'mcp_error']
        mcp_second = [row for row in second if row['kind'] == 'mcp_error']
        self.assertEqual(len(mcp_first), 1)
        self.assertEqual(mcp_first[0]['id'], mcp_second[0]['id'])
        # the same message on another service is a different record
        other = diagnostics.recent_issues(self.root, self.role,
                                         mcp_errors={'nowhere': 'start timeout'})
        self.assertNotEqual(mcp_first[0]['id'],
                            [row for row in other if row['kind'] == 'mcp_error'][0]['id'])

    def test_a_partial_data_size_is_not_reported_as_the_total(self):
        folder = self.root / self.role
        folder.mkdir(parents=True, exist_ok=True)
        for index in range(3):
            (folder / ('f' + str(index))).write_bytes(b'x' * 10)
        total, complete = diagnostics._dir_size(folder, limit=2)
        self.assertFalse(complete)
        self.assertEqual(total, 20)
        service = diagnostics.service_info(folder, self.role)
        self.assertFalse(service['data_bytes_complete'])
        text = diagnostics.report_text(folder, self.role, hours=24)
        self.assertIn('至少', text)

    def test_mcp_rows_do_not_pretend_the_refresh_time_is_the_event_time(self):
        rows = diagnostics.recent_issues(self.root, self.role,
                                         mcp_errors={'galatea': 'start timeout'})
        row = [item for item in rows if item['kind'] == 'mcp_error'][0]
        self.assertEqual(row['time'], '')
        self.assertTrue(row['observed_at'])
        from veil.system.diagnostic_report import _issue_line
        line = _issue_line(row)
        self.assertIn('时间未知', line)
        self.assertIn('本次运行内', line)

    def test_service_info_formats_float_started_at_and_reads_git_worktree(self):
        repo = self.root / 'repo'
        common_git = repo / '.git'
        wt_git = common_git / 'worktrees' / 'wt1'
        (common_git / 'refs' / 'heads').mkdir(parents=True)
        (common_git / 'refs' / 'remotes' / 'origin').mkdir(parents=True)
        wt_git.mkdir(parents=True)
        (common_git / 'refs' / 'heads' / 'feat').write_text('1234567890abcdef1234567890abcdef12345678\n', encoding='utf-8')
        (common_git / 'refs' / 'remotes' / 'origin' / 'main').write_text('fedcba0987654321fedcba0987654321fedcba09\n', encoding='utf-8')
        (wt_git / 'HEAD').write_text('ref: refs/heads/feat\n', encoding='utf-8')
        (wt_git / 'commondir').write_text('../..\n', encoding='utf-8')
        wt = self.root / 'wt1'
        wt.mkdir()
        (wt / '.git').write_text(f'gitdir: {wt_git}\n', encoding='utf-8')

        self.assertEqual(diagnostics._git_info(wt), ('1234567890ab', 'feat', 'fedcba098765'))
        hub = SimpleNamespace(started_at=1700000000.5, ready=True, stopped=False, chat=None)
        info = diagnostics.service_info(self.root, self.role, hub=hub)
        self.assertTrue(info['started_at'])
        self.assertIsInstance(info['uptime_seconds'], int)


class S2MaintenanceClosureTests(Base):
    def test_background_outcomes_without_tool_calls_reach_status_and_failure_report(self):
        from veil.autonomy.wake_record import finish_turn

        wake = {'started_at': iso(8), 'finished_at': iso(7), 'tools': []}
        finish_turn(wake, None, '', SimpleNamespace(name='Fixture'), SimpleNamespace(enabled=lambda: True),
                    interrupted=False, budget_exhausted=False)
        write_rows(self.role_root / 'autonomy.jsonl', [wake])
        glance = {'started_at': iso(4), 'finished_at': iso(3), 'result': '失败', 'result_reason': 'fixture offline'}
        write_json(self.role_root / 'glance-last.json', {'activity': glance})
        write_json(self.role_root / 'cognitive-consolidation.json', {'enabled': True})
        dream_file = self.role_root / 'cognitive-consolidation-state.json'
        for result in ('failed', 'completed'):
            dream = {'last_status': result, 'last_run_at': iso(1), 'last_run_id': 'cons-test',
                     'last_success_at': iso(2) if result == 'completed' else '', 'last_reason': 'fixture'}
            write_json(dream_file, dream)
            data = overview(self.root, self.role)
            modules = {row['id']: row for row in data['modules']}
            self.assertEqual(modules['autonomy']['last_ok_at'], wake['finished_at'])
            self.assertEqual(modules['glance']['last_fail_at'], glance['finished_at'])
            self.assertEqual(modules['consolidation']['state'], 'error' if result == 'failed' else 'observed')
            errors = {row['run_id']: row for row in recent_issues(self.root, self.role, failures_only=True)}
            self.assertEqual(errors['glance:' + glance['started_at']]['detail'], 'fixture offline')
            self.assertEqual('cons-test' in errors, result == 'failed')

    def test_historical_success_is_not_live_status(self):
        write_rows((self.role_root / 'context-log.jsonl'), [
            {'time': iso(20), 'request_id': 'req-1', 'sent': True, 'usage_status': 'reported'}])
        write_rows((self.role_root / 'tools.jsonl'), [
            {'time': iso(15), 'tool': 'hold', 'state': '成功', 'request_id': 'req-1'}])
        write_rows((self.role_root / 'autonomy.jsonl'), [
            {'started_at': iso(12), 'finished_at': iso(10), 'result': '失败', 'result_reason': 'model 503'}])
        write_json((self.role_root / 'mcp-services.json'), {
            'enabled': True, 'services': [{'id': 'garden', 'enabled': True}]})

        empty = {m['id']: m['state'] for m in overview(self.root, 'empty-role')['modules']}
        self.assertEqual((empty['model'], empty['memory'], empty['tools']), ('unknown', 'unknown', 'unknown'))
        self.assertNotIn('running', set(empty.values()))
        offline = {m['id']: m for m in overview(self.root, self.role)['modules']}
        self.assertEqual(offline['model']['state'], 'observed')
        self.assertEqual(offline['memory']['state'], 'observed')
        self.assertEqual(offline['tools']['state'], 'observed')
        self.assertEqual(offline['autonomy']['state'], 'error')
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': iso(5), 'model': 'm', 'status': 503, 'type': 'X', 'detail': 'down'}])
        with_err = {m['id']: m for m in overview(self.root, self.role)['modules']}
        self.assertEqual(with_err['model']['state'], 'error')
        self.assertEqual(with_err['autonomy'], offline['autonomy'])

    def test_audit_fault_gaps_recovery_and_secret_redaction(self):
        write_json((self.role_root / 'health-reports/scheduler-status.json'), {
            'status': 'error', 'time': iso(5), 'schedule': 'every_6h',
            'error_type': 'SqliteError', 'detail': 'locked https://u:p@host/db?token=fictional_tok'})
        write_json((self.role_root / 'cognitive-consolidation.json'), {'enabled': True})
        write_json((self.role_root / 'cognitive-consolidation-state.json'), {
            'last_run_at': iso(4), 'last_status': 'error', 'consecutive_failures': 2,
            'last_reason': 'JSON {"api_key": "sk-fictional1234567890"}'})
        write_rows((self.role_root / 'experience-memory.jsonl'), [
            {'time': iso(3), 'kind': 'error', 'reason': 'AIzaSyFictionalKey1234567890123456'}])
        write_rows(self.role_root / 'experience-memory-failures.jsonl', [
            {'time': iso(6), 'kind': 'entry', 'stage': 'tidy', 'problem': 'too long',
             'title': 'MEMORY-TITLE-TEXT', 'draft': 'MEMORY-DRAFT-TEXT',
             'output': 'MODEL-OUTPUT-TEXT', 'model': 'fake'}])
        diagnostics.service_error_path(self.root).write_text('后台异常 RuntimeError: boom', encoding='utf-8')
        (self.root / 'web_service_traceback.txt').write_text(
            'Traceback:\n  File "veil/x.py", line 1\nRuntimeError: Authorization: secret999\n',
            encoding='utf-8')
        write_json((self.role_root / 'pending-approvals.json'), {
            'version': 1, 'items': [{'id': 'a1', 'status': 'pending', 'prompt': 'approve?', 'created_at': iso(2)}]})
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': iso(20), 'model': 'm', 'status': 503, 'type': 'X', 'detail': 'down', 'request_id': 'req-rec'}])
        write_rows((self.role_root / 'context-log.jsonl'), [
            {'time': iso(5), 'request_id': 'req-rec', 'sent': True, 'usage_status': 'reported'}])

        issues = diagnostics.recent_issues(
            self.root, self.role, hours=72,
            mcp_errors={'garden': 'x-api-key=fictional_mcp_secret'},
            mcp_error_times={'garden': iso(6)},
        )
        kinds = {row['kind'] for row in issues}
        self.assertTrue({'health_scheduler_error', 'consolidation_error', 'crash', 'mcp_error'} <= kinds)
        mcp_issue = next(row for row in issues if row['kind'] == 'mcp_error')
        self.assertTrue(mcp_issue['time'])

        data = overview(self.root, self.role)
        self.assertEqual('confirmed', next(row for row in data['issues'] if row['request_id'] == 'req-rec')['recovery'])
        self.assertNotIn('recovery', data)

        text = report_text(self.root, self.role, hours=72)
        for secret in ('u:p@', 'fictional_tok', 'sk-fictional1234567890', 'AIzaSyFictionalKey1234567890123456', 'secret999'):
            self.assertNotIn(secret, text)
        for private in ('MEMORY-TITLE-TEXT', 'MEMORY-DRAFT-TEXT', 'MODEL-OUTPUT-TEXT'):
            self.assertNotIn(private, text)
        self.assertIn('[已隐藏]', text)
        self.assertIn('web_service_traceback.txt', '\n'.join(str(i) for i in issues))

    def test_pr512_review_fixes_filtered_copy_approval_privacy_and_manual_actions(self):
        # 1. A 4-day-old (96h) error must be copyable with hours=168 and missing issue_id returns empty string.
        old_when = (datetime.now().astimezone() - timedelta(hours=96)).isoformat(timespec='seconds')
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': old_when, 'model': 'm', 'status': 502, 'type': 'BadGateway',
             'detail': 'old relay fail', 'request_id': 'req-4days'},
            # A newer model error whose next turn used a different request_id and succeeded:
            {'time': iso(10), 'model': 'm', 'status': 503, 'type': 'Transient',
             'detail': 'transient err', 'request_id': 'req-old-id'},
        ])
        write_rows((self.role_root / 'context-log.jsonl'), [
            {'time': iso(5), 'request_id': 'req-new-id', 'sent': True, 'usage_status': 'reported'},
        ])
        # 2. Pending approval with private prompt text: prompt must NEVER appear in report or manual_actions.
        write_rows((self.role_root / 'tools.jsonl'), [
            {'time': iso(3), 'tool': 'scribble', 'state': '被拒绝', 'autonomy_run_id': 'wake-appr',
             'detail': 'needs approval'},
        ])
        write_json((self.role_root / 'pending-approvals.json'), {
            'version': 1, 'items': [{
                'id': 'a1', 'run_id': 'wake-appr', 'tool': 'scribble', 'status': 'pending',
                'prompt': 'PRIVATE-APPROVAL-PROMPT-TEXT', 'created_at': iso(3),
            }],
        })

        issues_168 = diagnostics.recent_issues(self.root, self.role, hours=168)
        old_issue = next(row for row in issues_168 if row['request_id'] == 'req-4days')
        diagnostics.service_error_path(self.root).write_text('UNRELATED-CRASH', encoding='utf-8')
        (self.root / 'web_service_traceback.txt').write_text('Traceback UNRELATED-STACK', encoding='utf-8')
        for hub in (None, SimpleNamespace()):
            single_168 = report_text(self.root, self.role, hub=hub, hours=168, issue_id=old_issue['id'])
            self.assertNotIn('UNRELATED', single_168)
            self.assertIn('UNRELATED-STACK', report_text(self.root, self.role, hub=hub))
        self.assertIn('问题详情', single_168)
        self.assertIn('req-4days', single_168)
        self.assertEqual(report_text(self.root, self.role, hours=72, issue_id=old_issue['id']), '')
        self.assertEqual(report_text(self.root, self.role, hours=168, issue_id='nonexistent-id'), '')

        # Historical failures are preserved as evidence, not published as a to-do list.
        ov = overview(self.root, self.role, hours=72)
        self.assertIn('req-old-id', {row['request_id'] for row in ov['issues']})
        self.assertNotIn('recovery', ov)
        full = report_text(self.root, self.role, hours=168)
        self.assertNotIn('PRIVATE-APPROVAL-PROMPT-TEXT', full)
        self.assertNotIn('PRIVATE-APPROVAL-PROMPT-TEXT', json.dumps(ov, ensure_ascii=False))


if __name__ == '__main__':
    unittest.main()

