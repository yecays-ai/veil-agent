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
from veil.system.diagnostics import (classify_denial, config_findings, links, module_states, overview,
                         recent_issues, report_text)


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

    def tool_row(self, **kwargs):
        row = {'time': iso(5), 'tool': kwargs.pop('tool', 'peek_screen'),
               'path': 'x', 'state': kwargs.pop('state', '被拒绝'),
               'request_id': kwargs.pop('request_id', 'req-1')}
        row.update(kwargs)
        return row


class ReaderTests(Base):
    def test_a_torn_last_line_is_ignored_instead_of_raising(self):
        path = self.root / 'tools.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'n': 1}) + '\n' + json.dumps({'n': 2}) + '\n{"n": 3',
                         encoding='utf-8')
        rows = diagnostics._rows(path, 10)
        self.assertEqual([row['n'] for row in rows], [1, 2])

    def test_missing_files_read_as_empty_lists(self):
        self.assertEqual(diagnostics._rows(self.root / 'nope.jsonl', 5), [])
        self.assertIsNone(diagnostics._json(self.root / 'nope.json', None))


class DenialTests(Base):
    def test_pending_approval_uses_the_wake_id_and_says_so(self):
        write_json((Path(self.root) / self.role / 'pending-approvals.json'),
                   {'version': 1, 'items': [{'id': 'a1', 'run_id': 'wake-1', 'status': 'pending',
                                             'prompt': 'may I', 'created_at': iso(4)}]})
        row = self.tool_row(autonomy_run_id='wake-1', detail='')
        result = classify_denial(row, diagnostics._approvals(self.root, self.role))
        self.assertEqual((result['code'], result['subclass']), ('pending', 'waiting'))
        self.assertEqual(result['confidence'], 'exact')
        self.assertIn('run_id 相同', result['evidence'])

    def test_a_denial_without_any_reason_stays_unknown(self):
        result = classify_denial(self.tool_row(detail=''), [])
        self.assertEqual(result['code'], 'unknown')
        self.assertIn('没有原因文本', result['evidence'])
        self.assertEqual(result['confidence'], 'none')

    def test_a_different_wake_is_never_matched_by_time(self):
        write_json((Path(self.root) / self.role / 'pending-approvals.json'),
                   {'version': 1, 'items': [{'id': 'a1', 'run_id': 'other-wake',
                                             'status': 'pending', 'prompt': 'x',
                                             'created_at': iso(5)}]})
        result = classify_denial(self.tool_row(autonomy_run_id='wake-2', detail=''),
                                 diagnostics._approvals(self.root, self.role))
        self.assertEqual(result['code'], 'unknown')

    def test_replay_guard_and_arguments_are_told_apart(self):
        replay = self.tool_row(tool='write_file', detail=(
            'This side effect was already completed, rejected, stopped, or has an unknown '
            'outcome; do not replay it automatically.'))
        self.assertEqual(classify_denial(replay, [])['code'], 'safety')
        args = self.tool_row(detail='The program rejected this call because the arguments '
                                    'are not a valid JSON object.')
        self.assertEqual(classify_denial(args, [])['code'], 'args')

    def test_a_successful_row_is_not_classified(self):
        self.assertIsNone(classify_denial(self.tool_row(state='成功'), []))


class ConfigTests(Base):
    def inventory(self, over, rows, always_on=1000, limit=36000):
        return {'rows': rows, 'always_on_bytes': always_on,
                'budget': {'always_on': limit, 'tool': 1500, 'group': 12000}, 'over': over}

    def test_a_group_over_budget_becomes_a_finding_with_its_tools(self):
        inventory = self.inventory(
            [{'kind': 'group', 'group': 'garden_more', 'bytes': 15911, 'limit': 12000}],
            [{'tool': 'mcp__galatea_garden__drift_bottle', 'group': 'garden_more'},
             {'tool': 'hold', 'group': None}])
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

    def test_always_on_near_the_limit_is_a_notice(self):
        findings = config_findings(self.inventory([], [], always_on=33934, limit=36000))
        self.assertIn('budget-always-on-near', [item['id'] for item in findings])

    def test_a_missing_model_key_is_reported_without_reading_it(self):
        cfg = SimpleNamespace(root=str(self.root), provider={'model': 'fake', 'base_url': 'https://example.invalid',
                                        'api_key_env': 'VEIL_TEST_KEY_THAT_IS_NOT_SET'})
        chat = SimpleNamespace(cfg=cfg)
        findings = config_findings(self.inventory([], []), chat=chat)
        self.assertIn('model-key-missing', [item['id'] for item in findings])
        (self.root / '.env').write_text('VEIL_TEST_KEY_THAT_IS_NOT_SET=fictional-key\n', encoding='utf-8')
        findings = config_findings(self.inventory([], []), chat=chat)
        self.assertNotIn('model-key-missing', [item['id'] for item in findings])
        self.assertNotIn('fictional-key', str(findings))


class IssueTests(Base):
    def test_provider_errors_merge_and_old_rows_are_unconfirmed(self):
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': iso(30), 'model': 'm', 'status': 503, 'type': 'InternalServerError',
             'detail': 'relay down'},
            {'time': iso(10), 'model': 'm', 'status': 401, 'type': 'AuthenticationError',
             'detail': 'bad key', 'request_id': 'req-9', 'kind': 'autonomy', 'run_id': 'wake-9'}])
        rows = recent_issues(self.root, self.role, hours=72)
        old = next(row for row in rows if row['request_id'] == '')
        new = next(row for row in rows if row['request_id'] == 'req-9')
        self.assertFalse(old['confirmed'])
        self.assertIn('旧记录', old['note'])
        self.assertTrue(new['confirmed'])
        self.assertEqual(new['run_id'], 'wake-9')
        self.assertEqual(new['kind'], 'model_error')

    def test_preflight_does_not_confirm_recovery(self):
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': iso(20), 'model': 'm', 'status': 503, 'type': 'X', 'detail': 'down',
             'request_id': 'req-1'}])
        write_rows((Path(self.root) / self.role / 'context-log.jsonl'), [
            {'time': iso(5), 'request_id': 'req-1', 'sent': True, 'usage_status': 'preflight',
             'kind': 'chat'}])
        issue = next(row for row in recent_issues(self.root, self.role) if row.get('request_id') == 'req-1')
        self.assertEqual(issue['recovery'], 'unknown')

    def test_a_later_success_on_the_same_request_confirms_recovery(self):
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': iso(20), 'model': 'm', 'status': 503, 'type': 'X', 'detail': 'down',
             'request_id': 'req-1'}])
        write_rows((Path(self.root) / self.role / 'context-log.jsonl'), [
            {'time': iso(5), 'request_id': 'req-1', 'sent': True, 'usage_status': 'reported',
             'kind': 'chat'}])
        rows = recent_issues(self.root, self.role, hours=72)
        self.assertEqual(rows[0]['recovery'], 'confirmed')

    def test_autonomy_failure_and_budget_pose_are_kept_apart(self):
        write_rows((Path(self.root) / self.role / 'autonomy.jsonl'), [
            {'started_at': iso(60), 'finished_at': iso(50), 'result': '失败',
             'result_reason': '请求失败，接口返回 HTTP 401'},
            {'started_at': iso(40), 'finished_at': iso(35), 'result': '搁置',
             'result_reason': '后台预算不足'}])
        rows = recent_issues(self.root, self.role, hours=72)
        kinds = {row['kind'] for row in rows}
        self.assertIn('autonomy_失败', kinds)
        self.assertIn('autonomy_搁置', kinds)
        self.assertIn('预算', next(row for row in rows if row['kind'] == 'autonomy_搁置')['detail'])

    def test_denials_carry_their_class_into_the_timeline(self):
        write_rows((Path(self.root) / self.role / 'tools.jsonl'), [
            self.tool_row(detail='arguments are not a valid JSON object')])
        rows = recent_issues(self.root, self.role, hours=72)
        denial = next(row for row in rows if row['kind'] == 'denial')
        self.assertEqual(denial['denial']['code'], 'args')
        self.assertEqual(denial['denial']['label'], '参数错误')

    def test_unknown_side_effect_requires_a_human_check(self):
        write_json((Path(self.root) / self.role / 'investigation-checkpoint.json'), {
            'id': 'c', 'goal': 'g', 'request_id': 'r', 'status': 'active', 'updated_at': iso(10),
            'evidence': [{'time': iso(8), 'tool': 'write_file', 'call': 'x', 'state': '结果未知',
                          'source': 's', 'evidence': 'e', 'read_only': False}]})
        rows = recent_issues(self.root, self.role, hours=72)
        row = next(item for item in rows if item['kind'] == 'unknown_side_effect')
        self.assertEqual(row['severity'], 'attention')
        self.assertIn('核对', row['note'])

    def test_broken_files_do_not_raise(self):
        (self.root / self.role).mkdir(parents=True, exist_ok=True)
        ((Path(self.root) / self.role / 'tools.jsonl')).write_text('not json\n', encoding='utf-8')
        ((Path(self.root) / self.role / 'runtime-status.json')).write_text('{', encoding='utf-8')
        self.assertEqual(recent_issues(self.root, self.role), [])


class ReportTests(Base):
    def test_the_report_has_all_sections_and_no_chat_text(self):
        write_rows((Path(self.root) / self.role / 'chat.jsonl'), [
            {'time': iso(5), 'role': 'user', 'content': 'PRIVATE-CHAT-TEXT',
             'request_id': 'req-1'}])
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': iso(4), 'model': 'm', 'status': 503, 'type': 'X', 'detail': 'down',
             'request_id': 'req-1'}])
        write_rows((Path(self.root) / self.role / 'tools.jsonl'), [
            self.tool_row(detail='arguments are not a valid JSON object')])
        text = report_text(self.root, self.role, hours=72)
        for marker in ('VEIL 诊断报告', '[1] 版本与系统', '[2] 模块状态', '[3] 配置校验异常',
                       '[4] 后台活动失败', '[5] 授权与拒绝分类', '[6] 最近异常明细', '[7] 维护入口'):
            self.assertIn(marker, text)
        self.assertNotIn('PRIVATE-CHAT-TEXT', text)
        self.assertIn('参数错误', text)

    def test_the_cli_prints_a_report_without_the_service(self):
        write_rows((Path(self.root) / self.role / 'autonomy.jsonl'), [
            {'started_at': iso(30), 'finished_at': iso(20), 'result': '失败',
             'result_reason': '接口返回 HTTP 503'}])
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = diagnostics.main(['--data-root', str(self.root), '--role', self.role])
        self.assertEqual(code, 0)
        self.assertIn('VEIL 诊断报告', buffer.getvalue())
        self.assertIn('HTTP 503', buffer.getvalue())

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
                       'autonomy.jsonl', 'memory/_agent/diagnostics.jsonl', 'experience-memory.jsonl'):
            self.assertEqual(paths.count(self.root / self.role / source), 1, source)
        mcp.view.assert_called_once()
        experience.status.assert_called_once()
        self.assertEqual({row['id']: row['state'] for row in data['modules']}['mcp'], 'error')
        self.assertTrue(any(row['kind'] == 'mcp_error' for row in data['issues']))
        self.assertTrue(any(row['request_id'] == 'fixture-request' for row in data['issues']))

    def test_offline_cli_keeps_version_and_config_but_refreshes_observable_facts(self):
        write_json((Path(self.root) / self.role / diagnostics.SNAPSHOT_NAME), {
            'generated_at': 'old-live-snapshot',
            'service': {'commit': 'fixture-version', 'role': self.role, 'ready': True, 'uptime_seconds': 123},
            'config': [{'id': 'prior-config', 'level': 'info', 'title': 'old configuration'}],
            'modules': [{'id': 'desktop', 'state': 'connected'}],
        })
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': iso(1), 'request_id': 'request-since-snapshot', 'status': 503, 'type': 'relay-down'}])
        args = ['--data-root', str(self.root), '--role', self.role]
        with patch.object(diagnostics, '_live_module_facts', wraps=diagnostics._live_module_facts) as live:
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(diagnostics.main([*args, '--json']), 0)
            data = json.loads(out.getvalue())
            self.assertEqual(data['snapshot_at'], 'old-live-snapshot')
            self.assertEqual(data['service']['commit'], 'fixture-version')
            self.assertNotIn('ready', data['service'])
            self.assertEqual(data['config'][0]['id'], 'prior-config')
            states = {row['id']: row['state'] for row in data['modules']}
            self.assertEqual(states['desktop'], 'unknown')
            self.assertEqual(states['model'], 'error')
            self.assertTrue(any(row['request_id'] == 'request-since-snapshot' for row in data['issues']))
            text = io.StringIO()
            with redirect_stdout(text):
                self.assertEqual(diagnostics.main(args), 0)
            self.assertIn('离线读取，实时状态未知', text.getvalue())
            self.assertIn('request-since-snapshot', text.getvalue())
            self.assertNotIn('已运行', text.getvalue())
            self.assertTrue(all(call.args == (None,) for call in live.call_args_list))

    def test_snapshot_is_written_once_and_then_reused(self):
        first = diagnostics.snapshot_if_stale(self.root, self.role, {'generated_at': 'x'})
        second = diagnostics.snapshot_if_stale(self.root, self.role, {'generated_at': 'y'})
        self.assertTrue(first)
        self.assertFalse(second)

    def test_links_wait_for_the_memory_page_and_never_guess_a_url(self):
        items = links(self.root, self.role)
        memory = next(item for item in items if item['id'] == 'memory')
        self.assertEqual(memory['state'], 'not_ready')
        cfg = SimpleNamespace(memory={'maintenance_url': 'http://127.0.0.1:8123/'})
        ready = next(item for item in links(self.root, self.role, cfg) if item['id'] == 'memory')
        self.assertEqual(ready['state'], 'ready')


    def test_memory_drafts_never_reach_the_report(self):
        write_rows((Path(self.root) / self.role / 'experience-memory-failures.jsonl'), [
            {'time': iso(6), 'kind': 'entry', 'stage': 'tidy', 'problem': 'too long',
             'title': 'MEMORY-TITLE-TEXT', 'draft': 'MEMORY-DRAFT-TEXT',
             'output': 'MODEL-OUTPUT-TEXT', 'model': 'fake'}])
        text = report_text(self.root, self.role, hours=72)
        self.assertNotIn('MEMORY-TITLE-TEXT', text)
        self.assertNotIn('MEMORY-DRAFT-TEXT', text)
        self.assertNotIn('MODEL-OUTPUT-TEXT', text)
        self.assertIn('too long', text)

    def test_obvious_secrets_are_hidden_in_the_report(self):
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': iso(4), 'model': 'm', 'status': 401, 'type': 'X',
             'detail': 'bad key sk-abcdefghijklmnopqrstuv wx', 'request_id': 'req-1'}])
        text = report_text(self.root, self.role, hours=72)
        self.assertNotIn('sk-abcdefghijklmnopqrstuv', text)
        self.assertIn('[已隐藏]', text)


class ModuleTests(Base):
    def test_overview_reads_one_health_snapshot_for_card_and_modules(self):
        from unittest.mock import patch
        with patch.object(diagnostics, '_brain_health_snapshot', wraps=diagnostics._brain_health_snapshot) as read:
            overview(self.root, self.role)
        read.assert_called_once_with(self.root, self.role)

    def test_an_empty_data_folder_is_unknown_not_running(self):
        modules = module_states(self.root, self.role)
        states = {module['id']: module['state'] for module in modules}
        self.assertEqual(states['model'], 'unknown')
        self.assertEqual(states['memory'], 'unknown')
        self.assertEqual(states['tools'], 'unknown')
        self.assertNotIn('running', set(states.values()))

    def test_a_failed_tool_is_reported_with_evidence(self):
        write_rows((Path(self.root) / self.role / 'tools.jsonl'), [
            {'time': iso(30), 'tool': 'peek_screen', 'state': '成功', 'request_id': 'r'},
            {'time': iso(5), 'tool': 'peek_screen', 'state': '出错', 'detail': 'window',
             'request_id': 'r'}])
        modules = {module['id']: module for module in module_states(self.root, self.role)}
        self.assertEqual(modules['tools']['state'], 'error')
        self.assertIn('peek_screen', modules['tools']['reason'])
        self.assertTrue(modules['tools']['last_ok_at'])

    def test_overview_never_raises_on_garbage(self):
        (self.root / self.role).mkdir(parents=True, exist_ok=True)
        (self.root / self.role / 'runtime-status.json').write_text('[]', encoding='utf-8')
        data = overview(self.root, self.role)
        self.assertIn('modules', data)
        self.assertIn('config', data)
        self.assertIn('counts', data)


class ReviewFixTests(Base):
    def test_an_expired_approval_is_not_reported_as_waiting(self):
        write_json((Path(self.root) / self.role / 'pending-approvals.json'), {'version': 1, 'items': [
            {'id': 'a1', 'run_id': 'wake-1', 'status': 'pending', 'prompt': 'x',
             'expires_at': (datetime.now().astimezone() - timedelta(hours=1)).isoformat()}]})
        result = classify_denial(self.tool_row(autonomy_run_id='wake-1', detail=''),
                                 diagnostics._approvals(self.root, self.role))
        self.assertEqual(result['code'], 'expired')
        self.assertNotIn('等你批准', result['label'])
        self.assertIn('过期', result['label'])

    def test_a_row_without_any_structured_id_is_never_confirmed(self):
        row = diagnostics._issue(iso(1), 'tools', 'tool_error', 'error', 'x', confirmed=True)
        self.assertFalse(row['confirmed'])

    def test_run_trace_uses_its_own_requests_and_redacts_details(self):
        write_rows((Path(self.root) / self.role / 'tools.jsonl'), [
            {'time': iso(30), 'tool': 'tool-a', 'state': '成功', 'request_id': 'req-A',
             'autonomy_run_id': 'wake-1', 'call_id': 'c1'},
            {'time': iso(20), 'tool': 'tool-b', 'state': '出错', 'request_id': 'req-B',
             'autonomy_run_id': 'wake-1', 'call_id': 'c2',
             'detail': 'api_key=abcd1234 https://user:pass@127.0.0.1/x'},
            {'time': iso(10), 'tool': 'tool-c', 'state': '成功', 'request_id': 'req-C',
             'autonomy_run_id': 'wake-2', 'call_id': 'c3'}])
        write_rows((Path(self.root) / self.role / 'context-log.jsonl'), [
            {'time': iso(29), 'request_id': 'req-A', 'autonomy_run_id': 'wake-1',
             'kind': 'autonomy', 'sent': True},
            {'time': iso(19), 'request_id': 'req-B', 'autonomy_run_id': 'wake-1',
             'kind': 'tool_step_context', 'sent': True}])
        write_rows((Path(self.root) / self.role / 'chat.jsonl'), [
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

    def test_trace_for_one_request_keeps_that_turn_only(self):
        write_rows((Path(self.root) / self.role / 'tools.jsonl'), [
            {'time': iso(30), 'tool': 'tool-a', 'state': '成功', 'request_id': 'req-A'},
            {'time': iso(10), 'tool': 'tool-b', 'state': '成功', 'request_id': 'req-B'}])
        write_rows((Path(self.root) / self.role / 'chat.jsonl'), [
            {'time': iso(31), 'role': 'user', 'content': 'one', 'request_id': 'req-A'},
            {'time': iso(11), 'role': 'user', 'content': 'two', 'request_id': 'req-B'}])
        chain = diagnostics.trace(self.root, self.role, request_id='req-A')
        self.assertEqual(chain['request_ids'], ['req-A'])
        self.assertEqual(len(chain['messages']), 1)
        self.assertEqual([tool['tool'] for tool in chain['tools']], ['tool-a'])

    def test_retired_channel_model_calls_remain_visible_in_old_traces(self):
        for kind in ('qq', 'codex'):
            with self.subTest(kind=kind):
                write_rows((Path(self.root) / self.role / 'context-log.jsonl'), [
                    {'time': iso(29), 'request_id': 'req-old', 'kind': kind, 'sent': True}])
                chain = diagnostics.trace(self.root, self.role, request_id='req-old')
                self.assertEqual([row['kind'] for row in chain['model_calls']], [kind])

    def test_redaction_covers_key_values_and_url_credentials(self):
        text = diagnostics.redact_text(
            'api_key=abcd1234 password: "hunter2" https://user:pass@example.test/x '
            'sk-abcdefghijklmnop Bearer abcdefghijkl')
        for secret in ('abcd1234', 'hunter2', 'user:pass', 'sk-abcdefghijklmnop', 'abcdefghijkl'):
            self.assertNotIn(secret, text)
        self.assertIn('[已隐藏]', text)


    def test_ids_allow_the_real_wake_format(self):
        self.assertTrue(diagnostics.valid_id('2026-11-23T23:36:01.806219+08:00'))
        self.assertTrue(diagnostics.valid_id('glance:2026-11-23T23:36:01.806219+08:00'))
        self.assertTrue(diagnostics.valid_id(
            '917705bd7bf240ecbd369bfff667f066:0:toolu_334f086065f83d43'))
        self.assertFalse(diagnostics.valid_id('a b'))
        self.assertFalse(diagnostics.valid_id('x' * 121))


    def test_a_bare_call_id_does_not_pull_in_every_other_row(self):
        write_rows((Path(self.root) / self.role / 'tools.jsonl'), [
            {'time': iso(30), 'tool': 'tool-a', 'state': '成功', 'call_id': 'call-1'},
            {'time': iso(20), 'tool': 'tool-b', 'state': '成功', 'call_id': 'call-2'}])
        write_rows((Path(self.root) / self.role / 'context-log.jsonl'), [
            {'time': iso(29), 'request_id': 'req-A', 'kind': 'chat', 'sent': True}])
        chain = diagnostics.trace(self.root, self.role, call_id='call-1')
        self.assertEqual([tool['tool'] for tool in chain['tools']], ['tool-a'])
        self.assertEqual(chain['context'], [])
        self.assertEqual(chain['messages'], [])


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

    def test_an_old_snapshot_with_only_role_still_shows_the_character(self):
        write_json((Path(self.root) / self.role / diagnostics.SNAPSHOT_NAME), {
            'generated_at': iso(5),
            'service': {'role': 'peter', 'commit': 'abc'},
            'modules': [], 'config': [], 'issues': []})
        text = diagnostics.report_text(self.root, self.role, hours=24)
        self.assertIn('角色：peter', text)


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


class SyncTests(unittest.TestCase):
    def test_group_labels_cover_every_registered_group(self):
        from veil.tools import tool_groups
        registered = set(tool_groups.GROUP_SUMMARIES)
        missing = registered - set(diagnostics.GROUP_LABELS)
        self.assertEqual(missing, set(), 'add the Chinese label for these groups')
        extra = set(diagnostics.GROUP_LABELS) - registered - {'social'}
        self.assertEqual(extra, set(), 'these group labels no longer exist')


class S2MaintenanceClosureTests(Base):
    def test_historical_success_is_observed_not_running_and_live_mcp_desktop_checked(self):
        write_rows((Path(self.root) / self.role / 'context-log.jsonl'), [
            {'time': iso(20), 'request_id': 'req-1', 'sent': True, 'usage_status': 'reported'}])
        write_rows((Path(self.root) / self.role / 'tools.jsonl'), [
            {'time': iso(15), 'tool': 'hold', 'state': '成功', 'request_id': 'req-1'}])
        write_rows((Path(self.root) / self.role / 'autonomy.jsonl'), [
            {'started_at': iso(12), 'finished_at': iso(10), 'result': '失败', 'result_reason': 'model 503'}])
        write_json((Path(self.root) / self.role / 'mcp-services.json'), {
            'enabled': True, 'services': [{'id': 'garden', 'enabled': True}]})

        offline = {m['id']: m for m in module_states(self.root, self.role)}
        self.assertEqual(offline['model']['state'], 'observed')
        self.assertEqual(offline['memory']['state'], 'observed')
        self.assertEqual(offline['tools']['state'], 'observed')
        self.assertEqual(offline['autonomy']['state'], 'error')
        self.assertEqual(offline['mcp']['state'], 'unknown')
        self.assertEqual(offline['desktop']['state'], 'unknown')
        self.assertIn('model', offline['autonomy']['depends_on'])
        self.assertEqual(offline['autonomy']['upstream_issues'], [])

        # Upstream error in model propagates into autonomy's upstream_issues.
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': iso(5), 'model': 'm', 'status': 503, 'type': 'X', 'detail': 'down'}])
        with_err = {m['id']: m for m in module_states(self.root, self.role)}
        self.assertEqual(with_err['model']['state'], 'error')
        self.assertTrue(with_err['autonomy']['upstream_issues'])

        fake_mcp = SimpleNamespace(
            errors={}, error_times={}, recovered={'garden': {'attempts': 2, 'wall_at': iso(1)}},
            view=lambda: {'enabled': True, 'services': [{'id': 'garden', 'enabled': True, 'status': 'connected'}]},
        )
        fake_hub = SimpleNamespace(
            ready=True, stopped=False, started_at=0, last_client_seen=__import__('time').time(),
            activity=SimpleNamespace(enabled=lambda: True),
            autonomy=SimpleNamespace(status=lambda: {}),
            glance=SimpleNamespace(status=lambda: {'glance_enabled': True}),
            chat=SimpleNamespace(
                cfg=SimpleNamespace(id=self.role, autonomy={}, provider=None),
                mcp_services=fake_mcp,
                memory=object(),
                experience=None,
                budget=SimpleNamespace(
                    store=SimpleNamespace(root=self.root),
                    category_totals=lambda _role: (0, 0),
                ),
            ),
        )
        online = {m['id']: m for m in module_states(self.root, self.role, hub=fake_hub)}
        self.assertEqual(online['mcp']['state'], 'connected')
        self.assertEqual(online['desktop']['state'], 'connected')
        self.assertEqual(online['chat']['state'], 'running')

    def test_audit_fault_gaps_recovery_and_secret_redaction(self):
        write_json((Path(self.root) / self.role / 'health-reports/scheduler-status.json'), {
            'status': 'error', 'time': iso(5), 'schedule': 'every_6h',
            'error_type': 'SqliteError', 'detail': 'locked https://u:p@host/db?token=fictional_tok'})
        write_json((Path(self.root) / self.role / 'cognitive-consolidation.json'), {'enabled': True})
        write_json((Path(self.root) / self.role / 'cognitive-consolidation-state.json'), {
            'last_run_at': iso(4), 'last_status': 'error', 'consecutive_failures': 2,
            'last_reason': 'JSON {"api_key": "sk-fictional1234567890"}'})
        write_rows((Path(self.root) / self.role / 'experience-memory.jsonl'), [
            {'time': iso(3), 'kind': 'error', 'reason': 'AIzaSyFictionalKey1234567890123456'}])
        diagnostics.service_error_path(self.root).write_text('后台异常 RuntimeError: boom', encoding='utf-8')
        (self.root / 'web_service_traceback.txt').write_text(
            'Traceback:\n  File "veil/x.py", line 1\nRuntimeError: Authorization: secret999\n',
            encoding='utf-8')
        write_json((Path(self.root) / self.role / 'pending-approvals.json'), {
            'version': 1, 'items': [{'id': 'a1', 'status': 'pending', 'prompt': 'approve?', 'created_at': iso(2)}]})
        write_rows(diagnostics.provider_path(self.root, self.role), [
            {'time': iso(20), 'model': 'm', 'status': 503, 'type': 'X', 'detail': 'down', 'request_id': 'req-rec'}])
        write_rows((Path(self.root) / self.role / 'context-log.jsonl'), [
            {'time': iso(5), 'request_id': 'req-rec', 'sent': True, 'usage_status': 'reported'}])

        issues = diagnostics.recent_issues(
            self.root, self.role, hours=72,
            mcp_errors={'garden': 'x-api-key=fictional_mcp_secret'},
            mcp_error_times={'garden': iso(6)},
        )
        kinds = {row['kind'] for row in issues}
        self.assertTrue({'health_scheduler_error', 'consolidation_error', 'experience_run_error', 'crash', 'mcp_error'} <= kinds)
        mcp_issue = next(row for row in issues if row['kind'] == 'mcp_error')
        self.assertTrue(mcp_issue['time'])

        data = overview(self.root, self.role)
        self.assertTrue(data['recovery']['auto_recovered'])
        self.assertTrue(data['recovery']['manual_actions'])

        text = report_text(self.root, self.role, hours=72)
        for secret in ('u:p@', 'fictional_tok', 'sk-fictional1234567890', 'AIzaSyFictionalKey1234567890123456', 'secret999'):
            self.assertNotIn(secret, text)
        self.assertIn('[8] 自动恢复与待人工处理', text)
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
        write_rows((Path(self.root) / self.role / 'context-log.jsonl'), [
            {'time': iso(5), 'request_id': 'req-new-id', 'sent': True, 'usage_status': 'reported'},
        ])
        # 2. Pending approval with private prompt text: prompt must NEVER appear in report or manual_actions.
        write_rows((Path(self.root) / self.role / 'tools.jsonl'), [
            {'time': iso(3), 'tool': 'write_file', 'state': '被拒绝', 'autonomy_run_id': 'wake-appr',
             'detail': 'needs approval'},
        ])
        write_json((Path(self.root) / self.role / 'pending-approvals.json'), {
            'version': 1, 'items': [{
                'id': 'a1', 'run_id': 'wake-appr', 'status': 'pending',
                'prompt': 'PRIVATE-APPROVAL-PROMPT-TEXT', 'created_at': iso(3),
            }],
        })

        issues_168 = diagnostics.recent_issues(self.root, self.role, hours=168)
        old_issue = next(row for row in issues_168 if row['request_id'] == 'req-4days')
        single_168 = report_text(self.root, self.role, hours=168, issue_id=old_issue['id'])
        self.assertIn('[问题详情]', single_168)
        self.assertIn('req-4days', single_168)
        self.assertEqual(report_text(self.root, self.role, hours=72, issue_id=old_issue['id']), '')
        self.assertEqual(report_text(self.root, self.role, hours=168, issue_id='nonexistent-id'), '')

        # 3. Historical unconfirmed-recovery model_error must stay in issues, NOT enter manual_actions;
        # pending approval enters manual_actions with tool name only, zero prompt leak.
        ov = overview(self.root, self.role, hours=72)
        manual_titles = [item['title'] for item in ov['recovery']['manual_actions']]
        self.assertTrue(any('write_file' in t for t in manual_titles), manual_titles)
        self.assertFalse(any('HTTP 503' in t for t in manual_titles), manual_titles)
        full = report_text(self.root, self.role, hours=168)
        self.assertNotIn('PRIVATE-APPROVAL-PROMPT-TEXT', full)
        self.assertNotIn('PRIVATE-APPROVAL-PROMPT-TEXT', json.dumps(ov, ensure_ascii=False))


if __name__ == '__main__':
    unittest.main()

