"""Host command execution, real-path file tools, process-tree cleanup and direct task permissions."""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from veil.core.veil_agent import Budget, Chat, Store, load_character
from veil.tools.host_execution import (
    DEFAULT_MAX_RESULT_BYTES,
    HOST_COMMAND_TOOL_NAME,
    build_shell_command,
    format_command_result,
    host_process_kwargs,
    invoke_host_file_tool,
    invoke_run_command,
    run_host_command,
    start_host_process,
    terminate_process_tree,
)
from veil.tools.tools_agent import FilesystemTools


def _spawn_grandchild_writer_command(child_script: Path) -> str:
    py = sys.executable
    if os.name == 'nt':
        return (
            f'& "{py}" -c "import subprocess, sys; '
            f'p = subprocess.Popen([sys.executable, r\'{child_script}\']); p.wait()"'
        )
    return (
        f'"{py}" -c "import subprocess, sys; '
        f'p = subprocess.Popen([sys.executable, {str(child_script)!r}]); p.wait()"'
    )


class HostCommandExecutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_shell_command_runs_in_cwd_with_utf8_and_nonzero_exit(self):
        project = self.root / '中文项目'
        project.mkdir()
        py = sys.executable
        ok_cmd = f'& "{py}" -c "import os; print(\'你好-\' + os.path.basename(os.getcwd()))"' if os.name == 'nt' else (
            f'"{py}" -c "import os; print(\'你好-\' + os.path.basename(os.getcwd()))"'
        )
        ok = run_host_command(ok_cmd, cwd=project, timeout=15)
        self.assertEqual(ok.exit_code, 0, ok)
        self.assertIn('你好-中文项目', ok.stdout)
        text, state = format_command_result(ok)
        self.assertEqual(state, '成功')
        self.assertIn('exit_code: 0', text)
        self.assertIn(str(project), text)

        fail_cmd = (
            f'& "{py}" -c "import sys; print(\'out-line\'); print(\'err-boom\', file=sys.stderr); sys.exit(7)"'
            if os.name == 'nt'
            else f'"{py}" -c "import sys; print(\'out-line\'); print(\'err-boom\', file=sys.stderr); sys.exit(7)"'
        )
        failed = run_host_command(fail_cmd, cwd=project, timeout=15)
        self.assertEqual(failed.exit_code, 7, failed)
        self.assertIn('out-line', failed.stdout)
        self.assertIn('err-boom', failed.stderr)
        fail_text, fail_state = format_command_result(failed)
        self.assertEqual(fail_state, '出错')
        self.assertIn('exit_code: 7', fail_text)
        self.assertIn('err-boom', fail_text)

    @unittest.skipUnless(os.name == 'nt', 'PowerShell exit status')
    def test_successful_powershell_fallback_does_not_return_stale_native_failure(self):
        cmd = f'& "{sys.executable}" -c "raise SystemExit(7)"; Write-Output "recovered"'
        result = run_host_command(cmd, cwd=self.root, timeout=15)
        self.assertEqual(result.exit_code, 0, result)
        self.assertIn('recovered', result.stdout)

    @unittest.skipUnless(os.name == 'nt', 'Windows process job')
    def test_job_assignment_failure_does_not_run_user_command(self):
        marker = self.root / 'started.txt'
        with unittest.mock.patch('veil.tools.host_execution._WinJobObject.assign', return_value=False):
            result = run_host_command(f'Set-Content -LiteralPath "{marker}" -Value started', cwd=self.root)
        self.assertFalse(marker.exists())
        self.assertIsNone(result.exit_code)
        self.assertIn('command was not run', result.error)

    def test_long_output_truncates_within_budget_and_keeps_tail_error(self):
        py = sys.executable
        cmd = (
            f'& "{py}" -c "print(\'HEAD-START\'); print(\'x\' * 25000); print(\'TAIL-ERROR-SUMMARY\')"'
            if os.name == 'nt'
            else f'"{py}" -c "print(\'HEAD-START\'); print(\'x\' * 25000); print(\'TAIL-ERROR-SUMMARY\')"'
        )
        result = run_host_command(cmd, cwd=self.root, timeout=15)
        self.assertEqual(result.exit_code, 0)
        text, state = format_command_result(result, max_result_bytes=1200)
        self.assertEqual(state, '成功')
        self.assertLessEqual(len(text.encode('utf-8')), 1400)
        self.assertIn('HEAD-START', text)
        self.assertIn('TAIL-ERROR-SUMMARY', text)
        self.assertIn('truncated', text)

    def test_missing_cwd_returns_real_error_without_fallback(self):
        missing = self.root / 'does-not-exist'
        text, state, _ = invoke_run_command(self.root, {'command': 'echo hi', 'cwd': str(missing)})
        self.assertEqual(state, '出错')
        self.assertIn('does not exist', text)

    def test_timeout_kills_entire_process_tree_and_stops_marker_writes(self):
        marker = self.root / 'timeout_marker.txt'
        writer = self.root / 'writer.py'
        writer.write_text(
            f'import time\nfrom pathlib import Path\np = Path({str(marker)!r})\n'
            'for i in range(400):\n'
            '    p.write_text(str(i), encoding="utf-8")\n'
            '    time.sleep(0.04)\n',
            encoding='utf-8',
        )
        cmd = _spawn_grandchild_writer_command(writer)
        result = run_host_command(cmd, cwd=self.root, timeout=1.0)
        self.assertTrue(result.timed_out)
        self.assertIsNone(result.exit_code)
        snapshot = marker.read_text(encoding='utf-8') if marker.exists() else None
        time.sleep(0.45)
        after = marker.read_text(encoding='utf-8') if marker.exists() else None
        self.assertEqual(snapshot, after, f'orphan grandchild kept writing: {snapshot!r} -> {after!r}')
        text, state = format_command_result(result)
        self.assertEqual(state, '出错')
        self.assertIn('timed_out', text)

    def test_manual_stop_kills_entire_process_tree_and_stops_marker_writes(self):
        marker = self.root / 'stop_marker.txt'
        writer = self.root / 'writer_stop.py'
        writer.write_text(
            f'import time\nfrom pathlib import Path\np = Path({str(marker)!r})\n'
            'for i in range(400):\n'
            '    p.write_text(str(i), encoding="utf-8")\n'
            '    time.sleep(0.04)\n',
            encoding='utf-8',
        )
        stop_event = threading.Event()
        timer = threading.Timer(0.7, stop_event.set)
        timer.start()
        self.addCleanup(timer.cancel)
        cmd = _spawn_grandchild_writer_command(writer)
        result = run_host_command(cmd, cwd=self.root, timeout=30, should_stop=stop_event.is_set)
        self.assertTrue(result.stopped)
        self.assertIsNone(result.exit_code)
        snapshot = marker.read_text(encoding='utf-8') if marker.exists() else None
        time.sleep(0.45)
        after = marker.read_text(encoding='utf-8') if marker.exists() else None
        self.assertEqual(snapshot, after, f'orphan grandchild kept writing after stop: {snapshot!r} -> {after!r}')
        text, state = format_command_result(result)
        self.assertEqual(state, '出错')
        self.assertIn('stopped', text)

    def test_reusable_process_primitives_for_background_jobs(self):
        argv = build_shell_command('echo ok')
        self.assertIsInstance(argv, list)
        kwargs = host_process_kwargs(cwd=self.root)
        self.assertEqual(kwargs['cwd'], str(self.root))
        writer = self.root / 'reusable_writer.py'
        marker = self.root / 'reusable_marker.txt'
        writer.write_text(
            f'import time\nfrom pathlib import Path\np = Path({str(marker)!r})\n'
            'for i in range(400):\n'
            '    p.write_text(str(i), encoding="utf-8")\n'
            '    time.sleep(0.04)\n',
            encoding='utf-8',
        )
        proc, job = start_host_process(_spawn_grandchild_writer_command(writer), cwd=self.root)
        try:
            time.sleep(0.4)
            terminate_process_tree(proc, job_handle=job)
        finally:
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
        self.assertIsNotNone(proc.poll())
        snapshot = marker.read_text(encoding='utf-8') if marker.exists() else None
        time.sleep(0.35)
        after = marker.read_text(encoding='utf-8') if marker.exists() else None
        self.assertEqual(snapshot, after)


class RealHostFileToolsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.workspace = self.root / 'data' / 'test' / 'workspace'
        self.workspace.mkdir(parents=True)
        self.external = self.root / '真实外部项目'
        self.external.mkdir()

    def test_real_path_crud_outside_workspace_with_chinese_names_and_zero_approval(self):
        store = Store(self.root / 'data')
        cfg = SimpleNamespace(
            id='test', user_name='Lan',
            tools={'enabled': True, 'folder': 'data/test/workspace', 'max_steps': 6,
                   'max_result_bytes': DEFAULT_MAX_RESULT_BYTES},
        )
        tools = FilesystemTools(self.root, cfg, store)
        no_approval = Mock(side_effect=AssertionError('ordinary host file operations must not prompt'))

        target = self.external / '子目录' / '说明.txt'
        self.assertEqual(tools.invoke('write_file', {'path': str(target), 'content': '第一行\n旧值\n'}, no_approval)[1], '成功')
        self.assertTrue(target.is_file())

        listed, state, _ = tools.invoke('list_directory', {'path': str(target.parent)}, no_approval)
        self.assertEqual(state, '成功')
        self.assertIn('[FILE] 说明.txt', listed)

        found, state, _ = tools.invoke('search_files', {'path': str(self.external), 'pattern': '*.txt'}, no_approval)
        self.assertEqual(state, '成功')
        self.assertIn('说明.txt', found)

        read_out, state, _ = tools.invoke('read_text_file', {'path': str(target)}, no_approval)
        self.assertEqual(state, '成功')
        self.assertEqual(read_out, '第一行\n旧值\n')

        edit_out, state, _ = tools.invoke('edit_file', {
            'path': str(target),
            'edits': [{'oldText': '旧值', 'newText': '新值'}],
        }, no_approval)
        self.assertEqual(state, '成功', edit_out)
        self.assertEqual(target.read_text(encoding='utf-8'), '第一行\n新值\n')

        info_out, state, _ = tools.invoke('get_file_info', {'path': str(target)}, no_approval)
        self.assertEqual(state, '成功')
        self.assertIn('type: file', info_out)

        del_out, state, _ = tools.invoke('delete_file', {'path': str(target)}, no_approval)
        self.assertEqual(state, '成功', del_out)
        self.assertFalse(target.exists())
        no_approval.assert_not_called()

    def test_delete_file_removes_link_not_its_original(self):
        original = self.external / 'original.txt'
        original.write_text('keep me', encoding='utf-8')
        link = self.workspace / 'link.txt'
        try:
            link.symlink_to(original)
        except OSError as exc:
            if os.name == 'nt' and getattr(exc, 'winerror', None) == 1314:
                self.skipTest('Windows account cannot create symbolic links')
            raise
        result = invoke_host_file_tool(self.workspace, 'delete_file', {'path': str(link)})
        self.assertEqual(result[1], '成功', result)
        self.assertFalse(link.is_symlink())
        self.assertEqual(original.read_text(encoding='utf-8'), 'keep me')

    def test_batch_read_with_no_files_read_returns_error(self):
        result = invoke_host_file_tool(self.workspace, 'read_multiple_files', {
            'paths': [str(self.external / 'missing.txt')],
        })
        self.assertEqual(result[1], '出错', result)
        self.assertIn('missing.txt', result[0])

    def test_edit_rejects_non_boolean_dry_run_without_writing(self):
        path = self.external / 'draft.txt'
        path.write_bytes(b'first')
        result = invoke_host_file_tool(self.workspace, 'edit_file', {
            'path': str(path), 'dryRun': 'true',
            'edits': [{'oldText': 'first', 'newText': 'second'}],
        })
        self.assertIn('dryRun must be a boolean', result[0])
        self.assertEqual(path.read_bytes(), b'first')

    def test_changed_target_during_backup_is_not_deleted(self):
        path = self.external / 'draft.txt'
        path.write_bytes(b'first')
        result = invoke_host_file_tool(self.workspace, 'delete_file', {'path': str(path)},
                                       version_hook=lambda target, old: target.write_bytes(b'new original'))
        self.assertIn('File changed', result[0])
        self.assertEqual(path.read_bytes(), b'new original')

    def test_backup_failure_never_removes_the_original(self):
        store = Store(self.root / 'data')
        cfg = SimpleNamespace(id='test', user_name='Lan',
                              tools={'enabled': True, 'folder': 'data/test/workspace'})
        tools = FilesystemTools(self.root, cfg, store)
        path = self.workspace / 'draft.txt'
        path.write_bytes(b'original')
        with unittest.mock.patch('veil.tools.tools_agent.keep_previous_version', side_effect=OSError('backup failed')):
            result = tools.invoke('delete_file', {'path': str(path)})
        self.assertIn('backup failed', result[0])
        self.assertEqual(path.read_bytes(), b'original')

    def test_edit_preserves_untouched_mixed_line_endings(self):
        path = self.external / 'mixed.txt'
        path.write_bytes(b'a\r\nb\nc\r\n')
        invoke_host_file_tool(self.workspace, 'edit_file', {'path': str(path),
                              'edits': [{'oldText': 'c', 'newText': 'C'}]})
        self.assertEqual(path.read_bytes(), b'a\r\nb\nC\r\n')

    def test_file_errors_are_not_masked_as_success(self):
        missing = self.external / 'missing.py'
        self.assertEqual(invoke_host_file_tool(self.workspace, 'read_text_file', {'path': str(missing)})[1], '出错')
        self.assertEqual(invoke_host_file_tool(self.workspace, 'delete_file', {'path': str(missing)})[1], '出错')
        self.assertEqual(invoke_host_file_tool(self.workspace, 'delete_file', {'path': str(self.external)})[1], '被拒绝')
        self.assertEqual(invoke_host_file_tool(self.workspace, 'list_directory', {'path': str(missing)})[1], '出错')


class HostChatLoopIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        (self.root / 'characters' / 'peter').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'peter.md').write_text('Test persona', encoding='utf-8')
        (self.root / 'characters' / 'peter' / 'character.toml').write_text('''name = "Peter"
user_name = "Lan"
provider = "fake"
persona = "persona/peter.md"
max_output_tokens = 200
[providers.fake]
model = "fake"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 65536
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[tools]
enabled = true
max_steps = 10
max_result_bytes = 8192
tool_groups = ["github", "desktop_control", "memory_admin", "build", "lab", "self", "desktop_files", "other"]
''', encoding='utf-8')
        self.cfg = load_character(self.root, 'peter')
        self.store = Store(self.root / 'data')
        self.tools = FilesystemTools(self.root, self.cfg, self.store)

    def test_first_request_exposes_host_tools_and_fixes_external_project_without_approval(self):
        project = self.root / 'ext-repo'
        project.mkdir()
        (project / 'calc.py').write_text('def add(a, b):\n    return a - b\n', encoding='utf-8')
        (project / 'test_calc.py').write_text(
            'import unittest\nfrom calc import add\n'
            'class T(unittest.TestCase):\n'
            '    def test_add(self):\n'
            '        self.assertEqual(add(2, 3), 5)\n',
            encoding='utf-8',
        )
        py = sys.executable
        run_tests_cmd = f'& "{py}" -m unittest test_calc.py' if os.name == 'nt' else f'"{py}" -m unittest test_calc.py'

        actions = [
            (HOST_COMMAND_TOOL_NAME, {'command': run_tests_cmd, 'cwd': str(project)}),
            ('edit_file', {'path': str(project / 'calc.py'), 'edits': [{'oldText': 'return a - b', 'newText': 'return a + b'}]}),
            (HOST_COMMAND_TOOL_NAME, {'command': run_tests_cmd, 'cwd': str(project)}),
        ]
        seen_schemas = []
        seen_tool_results = []

        def model(messages, **kwargs):
            idx = len(seen_schemas)
            seen_schemas.append({t['function']['name'] for t in kwargs.get('tools') or []})
            if idx > 0:
                seen_tool_results.append(messages[-1]['content'])
            if idx < len(actions):
                name, args = actions[idx]
                call = SimpleNamespace(
                    id=f'c{idx}', type='function',
                    function=SimpleNamespace(name=name, arguments=json.dumps(args)),
                )
                payload = {
                    'role': 'assistant', 'content': None,
                    'tool_calls': [{'id': call.id, 'type': 'function', 'function': {
                        'name': call.function.name, 'arguments': call.function.arguments}}],
                }
                return SimpleNamespace(content=None, tool_calls=[call], reasoning_content='', model_dump=lambda **kw: payload), 100, 20, 0
            return SimpleNamespace(content='Fixed add() and tests pass.', tool_calls=[], reasoning_content=''), 100, 20, 0

        no_approval = Mock(side_effect=AssertionError('must not ask approval for host project repair'))
        chat = Chat(self.cfg, self.store, Budget(self.store), model, tools=self.tools, approval=no_approval, output=lambda *_: None)
        reply = chat.send(f'Fix the failing test in {project}')

        self.assertEqual(reply, 'Fixed add() and tests pass.')
        self.assertLessEqual(
            {'run_command', 'list_directory', 'search_files', 'read_text_file', 'write_file', 'edit_file', 'delete_file'},
            seen_schemas[0],
        )
        self.assertIn('exit_code: 1', seen_tool_results[0])
        self.assertIn('AssertionError', seen_tool_results[0])
        self.assertIn('exit_code: 0', seen_tool_results[2])
        self.assertIn('return a + b', (project / 'calc.py').read_text(encoding='utf-8'))
        no_approval.assert_not_called()


if __name__ == '__main__':
    unittest.main()
