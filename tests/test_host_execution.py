"""Host command execution, real-path file tools, process-tree cleanup and direct task permissions."""

from tests.chat_fixture import _call, _text_message, tool_response, write_character
from tests.file_tool_fixture import file_tool_options
from veil.chat import tool_schemas as chat_tools
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.brain.memory_native import NativeMemoryTools
from veil.tools.tools_agent import mount_tools
from veil.core.veil_agent import Budget, Chat, Store, load_character
from veil.tools.host_execution import (
    DEFAULT_MAX_RESULT_BYTES,
    HOST_COMMAND_TOOL_NAME,
    format_command_result,
    invoke_run_command,
    run_host_command,
    start_host_process,
    terminate_process_tree,
)
from veil.tools.host_files import invoke_host_file_tool
from veil.tools.tools_agent import FilesystemTools


def _spawn_grandchild_writer_command(child_script: Path) -> str:
    # The Windows venv launcher can outlive its interpreter and hold the test cwd.
    py = sys._base_executable if os.name == 'nt' else sys.executable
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

    @unittest.skipUnless(os.name == 'nt', 'PowerShell syntax is verified by its own parser')
    def test_syntax_rejection_never_marks_a_partial_execution_as_not_run(self):
        malformed = 'Set-Content -LiteralPath not-created -Value unseen\n)\n'
        _result, state, _summary = invoke_run_command(self.root, {'command': malformed})
        self.assertEqual(state, '被拒绝')
        self.assertFalse((self.root / 'not-created').exists())
        nested = "Set-Content -LiteralPath created -Value visible\n[ScriptBlock]::Create(')')"
        _result, state, _summary = invoke_run_command(self.root, {'command': nested})
        self.assertEqual(state, '\u51fa\u9519')
        self.assertTrue((self.root / 'created').exists())

    def test_long_timeout_is_available_only_in_background(self):
        jobs = Mock()
        result = invoke_run_command(self.root, {'command': 'build', 'timeout': 7200, 'background': True}, jobs=jobs)
        self.assertEqual(result[1], '成功')
        jobs.start.assert_called_once_with('build', self.root, 7200, None, detach=False, label='')
        invoke_run_command(self.root, {'command': 'build', 'background': True}, jobs=jobs)
        jobs.start.assert_called_with('build', self.root, None, None, detach=False, label='')
        result = invoke_run_command(self.root, {'command': 'build', 'timeout': 1800}, jobs=jobs)
        self.assertEqual(result[1], '被拒绝')

    def test_unrepresentable_timeout_does_not_start_a_job_or_process(self):
        jobs = Mock()
        timeout = 10**400
        result = invoke_run_command(self.root, {'command': 'build', 'timeout': timeout, 'background': True},
                                    jobs=jobs)
        self.assertEqual(result[1], '被拒绝')
        jobs.start.assert_not_called()
        with patch('veil.tools.host_execution.start_host_process') as start:
            failure = run_host_command('build', cwd=self.root, timeout=timeout)
        self.assertFalse(failure.started)
        start.assert_not_called()

    def test_runner_cleans_up_if_stop_check_raises_after_launch(self):
        py = sys.executable
        invocation = f'"{py}" -c "import time; time.sleep(30)"'
        if os.name == 'nt':
            invocation = '& ' + invocation
        launched = []
        def launch(*args, **kwargs):
            proc, job = start_host_process(*args, **kwargs)
            launched.append(proc)
            return proc, job

        check_stop = Mock(side_effect=[False, RuntimeError('stop check failed')])
        with patch('veil.tools.host_execution.start_host_process', side_effect=launch):
            with self.assertRaisesRegex(RuntimeError, 'stop check failed'):
                run_host_command(invocation, cwd=self.root, timeout=60, should_stop=check_stop)
        proc, = launched
        self.assertIsNotNone(proc.poll())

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

    @unittest.skipUnless(os.name == 'nt', 'PowerShell cmdlet errors')
    def test_unhandled_cmdlet_failure_cannot_be_hidden_by_a_final_message(self):
        cmd = 'Get-Content missing-404.txt; Write-Output finished'
        text, state, _ = invoke_run_command(self.root, {'command': cmd})
        self.assertEqual(state, '出错')
        self.assertIn('missing-404.txt', text)
        recovered = 'try { Get-Content missing-404.txt } catch { Write-Output recovered }'
        self.assertEqual(invoke_run_command(self.root, {'command': recovered})[1], '成功')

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
        self.assertLessEqual(len(text.encode('utf-8')), 1200)
        self.assertIn('HEAD-START', text)
        self.assertIn('TAIL-ERROR-SUMMARY', text)
        self.assertEqual(text.result_state, '已截断')
        self.assertIn('truncated', text)

        result.stderr = '错' * 400
        result.exit_code = 7
        text, state = format_command_result(result, max_result_bytes=256)
        self.assertLessEqual(len(text.encode()), 256)
        self.assertEqual((state, text.result_state), ('出错', '已截断'))

    def test_stopped_before_launch_does_not_report_terminating_a_process(self):
        text, state, _ = invoke_run_command(self.root, {'command': 'echo ok'}, should_stop=lambda: True)
        self.assertEqual(state, '被拒绝')
        self.assertIn('command not started', text)
        self.assertNotIn('terminated', text)

    def _child_script(self, name, ready):
        writer = self.root / name
        writer.write_text(
            'import os, time\nfrom pathlib import Path\n'
            f'ready = Path({str(ready)!r})\n'
            'ready.write_text(str(os.getpid()), encoding="ascii")\n'
            'end = time.monotonic() + 60\n'
            'while time.monotonic() < end and not ready.with_suffix(".stop").exists(): time.sleep(.05)\n',
            encoding='utf-8')
        return writer

    def _child_command(self, *, wait=True):
        ready = self.root / 'child-ready'
        writer = self._child_script('child.py', ready)
        command = _spawn_grandchild_writer_command(writer)
        if not wait:
            command = command.replace('; p.wait()', '')
        return ready, command

    def _app_command(self):
        ready = self.root / 'app-ready'
        writer = self._child_script('app with spaces.py', ready)
        marker = str(ready).replace("'", "''")
        script = str(writer).replace("'", "''")
        working = str(self.root.parent).replace("'", "''")
        return ready, (
            f"Start-Process -FilePath '{sys.executable}' -ArgumentList '\"{script}\"' "
            f"-WorkingDirectory '{working}' -WindowStyle Hidden; "
            f"while (!(Test-Path -LiteralPath '{marker}') -or "
            f"(Get-Item -LiteralPath '{marker}').Length -eq 0) {{ Start-Sleep -Milliseconds 20 }}"
        )

    def _assert_child_exited(self, ready):
        self.assertTrue(ready.exists(), 'child never started')
        pid = int(ready.read_text(encoding='ascii'))
        if os.name == 'nt':
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            handle = kernel.OpenProcess(0x100000, False, pid)
            if not handle:
                self.assertEqual(ctypes.get_last_error(), 87, 'could not verify process exit')
                return
            try:
                self.assertEqual(kernel.WaitForSingleObject(handle, 3000), 0, f'child {pid} did not exit')
            finally:
                kernel.CloseHandle(handle)
        else:
            # A reparented child can remain a zombie in CI; it cannot execute.
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                    stat_file = Path(f'/proc/{pid}/stat')
                    if sys.platform.startswith('linux') and stat_file.read_text().rsplit(')', 1)[1].strip().startswith('Z'):
                        return
                except (ProcessLookupError, FileNotFoundError):
                    return
                time.sleep(0.02)
            self.fail(f'child {pid} was still running')

    def _assert_child_alive(self, ready):
        self.assertTrue(ready.exists(), 'child never started')
        pid = int(ready.read_text(encoding='ascii'))
        if os.name == 'nt':
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            handle = kernel.OpenProcess(0x100000, False, pid)
            self.assertTrue(handle, f'could not open child {pid}')
            try:
                self.assertEqual(kernel.WaitForSingleObject(handle, 0), 0x102, f'child {pid} exited')
            finally:
                kernel.CloseHandle(handle)
        else:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                self.fail(f'child {pid} exited')

    def _stop_child(self, ready):
        if not ready.exists():
            return
        ready.with_suffix('.stop').touch()
        self._assert_child_exited(ready)

    def _wait_ready(self, ready):
        deadline = time.monotonic() + 6
        while (not ready.exists() or not ready.stat().st_size) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready.exists() and ready.stat().st_size, 'child never wrote its pid')

    def test_output_reader_start_failure_stops_the_real_process_tree(self):
        import threading
        from unittest.mock import patch

        start = threading.Thread.start
        for fail_stream in ('stdout', 'stderr'):
            with self.subTest(stream=fail_stream):
                ready, cmd = self._child_command()
                ready.unlink(missing_ok=True)
                launched = []

                def launch(*args, **kwargs):
                    proc, job = start_host_process(*args, **kwargs)
                    launched.append((proc, job))
                    return proc, job

                def start_reader(reader):
                    if reader._args[-1] != fail_stream:
                        return start(reader)
                    deadline = time.monotonic() + 10
                    while not (ready.exists() and ready.stat().st_size):
                        self.assertLess(time.monotonic(), deadline, 'child never started')
                        time.sleep(.02)
                    raise RuntimeError('simulated output reader startup failure')

                try:
                    with patch('veil.tools.host_execution.start_host_process', side_effect=launch), \
                         patch.object(threading.Thread, 'start', start_reader):
                        result = run_host_command(cmd, cwd=self.root, timeout=15)
                    self.assertIn('output reader', result.error or '')
                    self.assertIsNone(result.exit_code)
                    self._assert_child_exited(ready)
                    self.assertTrue(all(pipe.closed for pipe in (launched[0][0].stdout, launched[0][0].stderr)))
                finally:
                    for proc, job in launched:
                        if proc.poll() is None:
                            terminate_process_tree(proc, job_handle=job)
                            proc.stdout.close()
                            proc.stderr.close()

    def test_timeout_kills_entire_process_tree(self):
        ready, cmd = self._child_command()
        result = run_host_command(cmd, cwd=self.root, timeout=4)
        self.assertTrue(result.timed_out, result)
        self.assertIsNone(result.exit_code)
        self._assert_child_exited(ready)
        self.assertIn('timed_out', format_command_result(result)[0])

    def test_manual_stop_kills_entire_process_tree(self):
        ready, cmd = self._child_command()
        result = run_host_command(cmd, cwd=self.root, timeout=15,
                                  should_stop=lambda: ready.exists() and ready.stat().st_size > 0)
        self.assertTrue(result.stopped, result)
        self.assertIsNone(result.exit_code)
        self._assert_child_exited(ready)

    @unittest.skipUnless(os.name == 'nt', 'Windows app launch')
    def test_detach_keeps_started_app_and_cleans_output_threads(self):
        ready, cmd = self._app_command()
        try:
            result = run_host_command(cmd, cwd=self.root, timeout=4, detach=True)
            self.assertEqual(result.exit_code, 0, result)
            self.assertFalse(result.timed_out, result)
            self.assertTrue(result.cleanup_confirmed, result)
            self._wait_ready(ready)
            self._assert_child_alive(ready)
        finally:
            self._stop_child(ready)

    def test_detach_returns_while_child_still_holds_output_pipes(self):
        ready, command = self._child_command(wait=False)
        try:
            result = run_host_command(command, cwd=self.root, timeout=None, detach=True)
            self.assertEqual(result.exit_code, 0, result)
            self.assertLess(result.duration_seconds, 4, result)
            self.assertTrue(result.cleanup_confirmed, result)
            self._wait_ready(ready)
            self._assert_child_alive(ready)
        finally:
            self._stop_child(ready)

    def test_detach_does_not_release_children_after_a_failed_launcher(self):
        ready, _ = self._child_command()
        launcher = self.root / 'failed-launch.py'
        launcher.write_text(
            "import subprocess, sys, time\nfrom pathlib import Path\n"
            "subprocess.Popen([sys.executable, 'child.py'])\n"
            "while not Path('child-ready').exists(): time.sleep(0.02)\n"
            "print('fixture failed', flush=True)\nsys.exit(7)\n", encoding='utf-8')
        command = f'"{sys.executable}" failed-launch.py'
        if os.name == 'nt':
            command = '& ' + command
        try:
            result = run_host_command(command, cwd=self.root, timeout=5, detach=True)
            self.assertEqual(result.exit_code, 7, result)
            self.assertIn('fixture failed', result.stdout)
            self._assert_child_exited(ready)
        finally:
            self._stop_child(ready)

    @unittest.skipUnless(os.name == 'nt', 'Windows job cleanup')
    def test_managed_normal_exit_still_cleans_children(self):
        ready, cmd = self._app_command()
        try:
            result = run_host_command(cmd, cwd=self.root, timeout=4)
            self.assertEqual(result.exit_code, 0, result)
            self.assertFalse(result.timed_out, result)
            self._wait_ready(ready)
            self._assert_child_exited(ready)
        finally:
            self._stop_child(ready)

    def test_detach_still_cleans_tree_on_timeout(self):
        ready, cmd = self._child_command()
        result = run_host_command(cmd, cwd=self.root, timeout=4, detach=True)
        self.assertTrue(result.timed_out, result)
        self.assertIsNone(result.exit_code)
        self._assert_child_exited(ready)

    def test_background_detach_is_forwarded_to_job_manager(self):
        jobs = Mock()
        jobs.start.return_value = '{"job_id": "host-test"}'
        _, state, _ = invoke_run_command(self.root, {'command': 'echo ok', 'background': True, 'detach': True},
                                         jobs=jobs)
        self.assertEqual(state, '成功')
        jobs.start.assert_called_once()
        self.assertTrue(jobs.start.call_args.kwargs['detach'])

    def test_subagent_cannot_detach_a_process(self):
        from veil.tools.host_turn import subagent_scope

        with subagent_scope('sub-test'), patch('veil.tools.host_execution.run_host_command') as run:
            for background in (False, True):
                text, state, _ = invoke_run_command(
                    self.root, {'command': 'echo ok', 'detach': True, 'background': background}, jobs=Mock())
                self.assertEqual(state, '被拒绝')
                self.assertIn('parent task', text)
        run.assert_not_called()

    def test_background_handoff_and_stop_agree_and_restart_does_not_claim_a_stop(self):
        from veil.tools.host_jobs import ActiveJob, HostJobs

        notices = SimpleNamespace(path=self.root / 'notices.json', add=lambda *args, **kwargs: None)
        jobs = HostJobs(notices)
        jobs.root.mkdir()
        job = 'host-' + 'a' * 16
        data = {'job_id': job, 'execution_task_id': 'test', 'status': 'running'}
        active = jobs.active[job] = ActiveJob()
        jobs._save(data)
        release = Mock(return_value=True)

        def stop():
            return json.loads(jobs.control({'action': 'stop', 'job_id': job}, owner=True)[0])

        self.assertEqual(stop()['status'], 'stopping')
        self.assertEqual(jobs._detach_handoff(data, active, release), 'stopped')
        release.assert_not_called()
        active.cancel.clear()
        self.assertEqual(jobs._detach_handoff(data, active, release), 'released')
        self.assertEqual(stop()['stop_outcome'], 'app_already_detached')
        self.assertEqual(jobs.active_count(), 0)
        self.assertEqual(jobs.active_context(), '')
        self.assertFalse(active.cancel.is_set())
        self.assertFalse(jobs.stop_all())
        restarted = HostJobs(notices)
        record = restarted.snapshot()[0]
        self.assertEqual(record['status'], 'unknown')
        self.assertIn('Check the app', record['error'])

    def test_job_list_continues_and_task_scope_precedes_limit(self):
        from veil.tools.host_jobs import HostJobs
        from veil.tools.job_control import job_control, task_jobs
        host = HostJobs(SimpleNamespace(path=self.root / 'notices.json'))
        jobs = SimpleNamespace(host_jobs=host)
        host.root.mkdir(exist_ok=True)
        for i in range(30):
            job = f'host-{i:016x}'
            host._save(dict(job_id=job, status='done', cwd=f'project-{i}', execution_task_id='previous' if not i else 'next'))
            os.utime(host._path(job), (1700000000 + i,) * 2)
        first = json.loads(job_control(jobs, {'action': 'list'}, owner=True)[0])
        more = dict(action='list', offset=first['next_offset'])
        self.assertEqual(job_control(jobs, more, owner=True)[1], '被拒绝')
        last = json.loads(job_control(jobs, dict(more, version=first['version']), owner=True)[0])
        small = json.loads(job_control(jobs, {'action': 'list', 'limit': 2}, owner=True)[0])
        self.assertEqual(small, {'jobs': first['jobs'][:2], 'next_offset': 2, 'version': first['version']})
        self.assertIsNone(last['next_offset'])
        self.assertEqual(len(first['jobs'] + last['jobs']), 30)
        self.assertEqual(last['jobs'][-1]['cwd'], 'project-0')
        with patch.object(host, '_record', wraps=host._record) as read:
            self.assertEqual(last['jobs'][-1]['job_id'], task_jobs(jobs, 'previous')[0]['job_id'])
            self.assertEqual(read.call_count, 1)
        from veil.tools.subagents import Subagents
        subs = jobs.subagents = Subagents(host.notices)
        sub = 'sub-' + 'a' * 16
        subs.root.mkdir(exist_ok=True)
        subs._save(dict(job_id=sub, subagent_id=sub, execution_task_id='next', status='running', label='research'))
        subs.active[sub] = Mock()
        top = json.loads(job_control(jobs, {'action': 'list', 'limit': 1}, owner=True)[0])
        self.assertEqual(top['jobs'][0]['label'], 'research')
        page = dict(action='list', offset=top['next_offset'], version=top['version'])
        self.assertEqual(job_control(jobs, page, owner=True)[1], '成功')
        subs.active.clear()
        self.assertEqual(job_control(jobs, page, owner=True)[1], '被拒绝')
        self.assertEqual(json.loads(job_control(jobs, {'action': 'list'}, owner=True)[0])['jobs'], first['jobs'])
        self.assertEqual(json.loads(job_control(jobs, {'action': 'list'}, task_id='previous')[0])['jobs'], [])

    @unittest.skipUnless(os.name == 'nt', 'Windows app launch')
    def test_background_app_handoff_leaves_app_running_and_reports_late_stop(self):
        from veil.tools.host_jobs import HostJobs
        from veil.tools.host_turn import execution_task

        ready, command = self._app_command()
        jobs = HostJobs(SimpleNamespace(path=self.root / 'notices.json', add=lambda *args, **kwargs: None))
        try:
            with execution_task('test'):
                job = json.loads(jobs.start(command, self.root, 8, None, detach=True))['job_id']
            active = jobs.active.get(job)
            if active:
                self.assertTrue(active.done.wait(12), 'background launcher did not finish')
            row = jobs.snapshot()[0]
            self.assertEqual(row['status'], 'done', row)
            self.assertEqual(row['detach_state'], 'released')
            stop, _, _ = jobs.control({'action': 'stop', 'job_id': job}, owner=True)
            self.assertEqual(json.loads(stop)['stop_outcome'], 'app_already_detached')
            self._assert_child_alive(ready)
        finally:
            self._stop_child(ready)

    def test_background_job_record_decodes_gbk_on_both_streams(self):
        from veil.tools.host_jobs import HostJobs
        from veil.tools.host_turn import execution_task

        jobs = HostJobs(SimpleNamespace(path=self.root / 'notices.json', add=lambda *args, **kwargs: None))
        text = '价格：100元'
        raw = text.encode('gbk')
        for repeats in (1, 150):
            with self.subTest(repeats=repeats):
                code = f'import sys; data={raw!r}*{repeats}; sys.stdout.buffer.write(data); sys.stderr.buffer.write(data)'
                command = f'"{sys.executable}" -c "{code}"'
                if os.name == 'nt':
                    command = '& ' + command
                with execution_task('test'):
                    job = json.loads(jobs.start(command, self.root, 10, None))['job_id']
                if active := jobs.active.get(job):
                    self.assertTrue(active.done.wait(15))
                record = next(row for row in jobs.snapshot() if row['job_id'] == job)
                self.assertEqual(record['status'], 'done', record)
                for stream in ('stdout', 'stderr'):
                    self.assertEqual(record[f'{stream}_tail'], (text * repeats)[-400:])
                    args = {'action': 'output', 'job_id': job, 'stream': stream, 'max_bytes': 4}
                    start = (repeats - 1) * len(raw)
                    for offset, expected, next_offset in ((0, '价格', 4), (4, '：10', 8), (8, '0元', 11)):
                        page = json.loads(jobs.control({**args, 'offset': start + offset}, owner=True)[0])
                        self.assertEqual((page['output'], page['next_offset']), (expected, start + next_offset))

    def test_truncated_foreground_gbk_keeps_legal_leading_tail_byte(self):
        raw = '中文错误'.encode('gbk')
        code = f"import sys; sys.stdout.buffer.write(b'A'*4096+{raw!r}*256+b'done')"
        command = f'"{sys.executable}" -c "{code}"'
        if os.name == 'nt':
            command = '& ' + command
        result = run_host_command(command, cwd=self.root, timeout=10, max_capture_bytes=2048)
        self.assertEqual(result.exit_code, 0, result)
        self.assertEqual(result.stdout.splitlines()[-1], '错误' + '中文错误' * 127 + 'done')

    def test_background_utf8_tail_drops_a_split_character(self):
        code = "import sys; sys.stdout.buffer.write(chr(0x4e2d).encode()*1024)"
        command = f'"{sys.executable}" -c "{code}"'
        if os.name == 'nt':
            command = '& ' + command
        result = run_host_command(command, cwd=self.root, timeout=10, tail_only=True, max_capture_bytes=1024)
        self.assertEqual(result.exit_code, 0, result)
        self.assertEqual(result.stdout_bytes, 3072)
        self.assertEqual(result.stdout, '中' * 341)

    def test_background_runner_uses_the_same_timeout_result(self):
        from veil.tools.host_jobs import HostJobs
        from veil.tools.host_turn import execution_task

        notices = SimpleNamespace(path=self.root / 'notices.json', add=lambda *args, **kwargs: None)
        jobs = HostJobs(notices)
        sleep = ('import time; time.sleep(20)')
        command = (f'& "{sys.executable}" -c "{sleep}"' if os.name == 'nt'
                   else f'"{sys.executable}" -c "{sleep}"')
        with execution_task('host-timeout-test'):
            job = json.loads(jobs.start(command, self.root, 3, None))['job_id']
        active = jobs.active.get(job)
        if active:
            self.addCleanup(active.done.wait, 20)
        deadline = time.monotonic() + 20
        row = None
        while time.monotonic() < deadline:
            row = next((item for item in jobs.snapshot() if item['job_id'] == job), None)
            if row and row['status'] != 'running':
                break
            time.sleep(0.05)
        self.assertIsNotNone(row, 'background job record missing')
        self.assertEqual(row['status'], 'timed_out', row)

    @unittest.skipIf(os.name == 'nt', 'POSIX pipe lifetime tested separately from Windows Job Objects')
    def test_exited_shell_is_timed_out_while_child_still_holds_pipe(self):
        ready, cmd = self._child_command(wait=False)
        result = run_host_command(cmd, cwd=self.root, timeout=2)
        self.assertTrue(result.timed_out, result)
        self._assert_child_exited(ready)

class RealHostFileToolsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.workspace = self.root / 'data' / 'test' / 'workspace'
        self.workspace.mkdir(parents=True)
        self.external = self.root / '真实外部项目'
        self.external.mkdir()

    @unittest.skipIf(os.name == 'nt', 'POSIX file mode')
    def test_created_host_file_uses_the_same_mode_as_a_normal_file(self):
        normal = self.external / 'normal.txt'
        normal.write_text('baseline')
        target = self.external / 'written.txt'
        result, state, _ = invoke_host_file_tool(
            self.workspace, 'scribble', {'path': str(target), 'content': 'new'})
        self.assertEqual(state, '成功', result)
        self.assertEqual(target.stat().st_mode, normal.stat().st_mode)

    def test_real_path_crud_outside_workspace_with_chinese_names_and_zero_approval(self):
        store = Store(self.root / 'data')
        cfg = SimpleNamespace(
            id='test', user_name='Lan',
            tools={'enabled': True, 'host_execution': True, 'folder': 'data/test/workspace', 'max_steps': 6,
                   'max_result_bytes': DEFAULT_MAX_RESULT_BYTES},
        )
        tools = FilesystemTools(self.root, cfg, store)
        no_approval = Mock(side_effect=AssertionError('ordinary host file operations must not prompt'))

        target = self.external / '子目录' / '说明.txt'
        self.assertEqual(tools.invoke('scribble', {'path': str(target), 'content': '第一行\n旧值\n'}, no_approval, owner_host_turn=True)[1], '成功')
        self.assertTrue(target.is_file())

        listed, state, _ = tools.invoke('case_the_lab', {'path': str(target.parent)}, no_approval, owner_host_turn=True)
        self.assertEqual(state, '成功')
        self.assertIn(f'[FILE] {self.external / "子目录" / "说明.txt"}', listed)

        found, state, _ = tools.invoke('case_the_lab', {'operation': 'find', 'path': str(self.external), 'pattern': '*.txt'}, no_approval, owner_host_turn=True)
        self.assertEqual(state, '成功')
        self.assertIn('说明.txt', found)

        read_out, state, _ = tools.invoke('read_notes', {'path': str(target)}, no_approval, owner_host_turn=True)
        self.assertEqual(state, '成功')
        self.assertEqual(read_out, '第一行\n旧值\n')

        edit_out, state, _ = tools.invoke('scribble', {'operation': 'edit',
            'path': str(target),
            'edits': [{'oldText': '旧值', 'newText': '新值'}],
        }, no_approval, owner_host_turn=True)
        self.assertEqual(state, '成功', edit_out)
        self.assertEqual(target.read_text(encoding='utf-8'), '第一行\n新值\n')

        info_out, state, _ = tools.invoke('case_the_lab', {'operation': 'info', 'path': str(target)}, no_approval, owner_host_turn=True)
        self.assertEqual(state, '成功')
        self.assertIn('type: file', info_out)

        del_out, state, _ = tools.invoke('scribble', {'operation': 'delete', 'path': str(target)}, no_approval, owner_host_turn=True)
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

    def test_directory_pages_preserve_complete_paths(self):
        import re
        for i in range(230):
            (self.workspace / (str(i) + '蓝' * 20 + '.txt')).touch()
        for operation in ('case_the_lab', 'search_files', 'directory_tree'):
            args = {'pattern': '*.txt'} if operation == 'search_files' else {}
            names = []
            while True:
                result, state, _ = invoke_host_file_tool(self.workspace, operation, args)
                self.assertEqual(state, '成功')
                names.extend(Path(line.removeprefix('[FILE] ')).name for line in result.splitlines() if line.endswith('.txt'))
                match = re.search(r'continue with offset=(\d+)', result)
                if not match:
                    break
                args['offset'] = int(match[1])
            self.assertCountEqual(names, [p.name for p in self.workspace.glob('*.txt')])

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
        def fail_copy(source, backup):
            backup.write(source.read(2))
            raise OSError('backup failed')

        with unittest.mock.patch('veil.tools.host_files.shutil.copyfileobj', side_effect=fail_copy):
            result = tools.invoke('scribble', {'operation': 'delete', 'path': str(path)})
        self.assertIn('backup failed', result[0])
        self.assertEqual(path.read_bytes(), b'original')
        self.assertEqual(list((store.root / 'test' / 'own-work-versions').rglob('*-draft.txt')), [])

    def test_new_file_preserves_user_create_at_commit(self):
        path = self.external / 'draft.txt'
        commit = os.rename if os.name == 'nt' else os.link

        def user_saves_before_commit(temp, target):
            path.write_bytes(b'user draft')
            return commit(temp, target)

        with unittest.mock.patch.object(os, commit.__name__, side_effect=user_saves_before_commit):
            result = invoke_host_file_tool(self.workspace, 'scribble', {'path': str(path), 'content': 'Peter draft'})
        self.assertNotEqual(result[1], '成功')
        self.assertEqual(path.read_bytes(), b'user draft')

    def test_append_does_not_follow_a_replacement_at_open(self):
        path = self.external / 'draft.txt'
        path.write_bytes(b'old')
        open_fd = os.open

        def replacement_before_open(target, flags):
            path.rename(path.with_suffix('.old'))
            path.write_bytes(b'user draft')
            return open_fd(target, flags)

        with unittest.mock.patch.object(os, 'open', side_effect=replacement_before_open):
            result = invoke_host_file_tool(self.workspace, 'append_file', {'path': str(path), 'content': ' more'})
        self.assertEqual(result[1], '被拒绝', result)
        self.assertEqual(path.read_bytes(), b'user draft')
        self.assertEqual(path.with_suffix('.old').read_bytes(), b'old')

    def test_ambiguous_overlapping_edit_leaves_source_untouched(self):
        path = self.external / 'draft.txt'
        path.write_bytes(b'aaa\n')
        result = invoke_host_file_tool(self.workspace, 'edit_file', {'path': str(path),
                                      'edits': [{'oldText': 'aa', 'newText': 'b'}]})
        self.assertEqual(result[1], '被拒绝', result)
        self.assertEqual(path.read_bytes(), b'aaa\n')

    def test_edit_starting_at_a_newline_counts_each_line_break_once(self):
        path = self.external / 'draft.txt'
        edits = [{'oldText': '\nsecond', 'newText': '\nchanged'}]
        for sep in (b'\r\n', b'\n'):
            with self.subTest(sep=sep):
                path.write_bytes(sep.join((b'first', b'second')))
                result = invoke_host_file_tool(self.workspace, 'edit_file',
                                               {'path': str(path), 'edits': edits})
                self.assertEqual(path.read_bytes(), sep.join((b'first', b'changed')), result)
        duplicate = b'first\r\nsecond\nsecond'
        path.write_bytes(duplicate)
        result = invoke_host_file_tool(self.workspace, 'edit_file', {'path': str(path), 'edits': edits})
        self.assertIn('must match exactly one place', result[0])
        self.assertEqual(path.read_bytes(), duplicate)

    def test_edit_preserves_untouched_mixed_line_endings(self):
        path = self.external / 'mixed.txt'
        path.write_bytes(b'a\r\nb\nc\r\n')
        invoke_host_file_tool(self.workspace, 'edit_file', {'path': str(path),
                              'edits': [{'oldText': 'c', 'newText': 'C'}]})
        self.assertEqual(path.read_bytes(), b'a\r\nb\nC\r\n')

    def test_file_errors_are_not_masked_as_success(self):
        missing = self.external / 'missing.py'
        self.assertEqual(invoke_host_file_tool(self.workspace, 'read_notes', {'path': str(missing)})[1], '出错')
        self.assertEqual(invoke_host_file_tool(self.workspace, 'delete_file', {'path': str(missing)})[1], '被拒绝')
        self.assertEqual(invoke_host_file_tool(self.workspace, 'delete_file', {'path': str(self.external)})[1], '被拒绝')
        self.assertEqual(invoke_host_file_tool(self.workspace, 'case_the_lab', {'path': str(missing)})[1], '出错')


class HostChatLoopIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.cfg = write_character(self.root, role='peter', input_tokens=65536, output_tokens=200,
                                        model='fake', persona='Test persona', character='user_name = "Lan"', config='''[tools]
enabled = true
host_execution = true
max_steps = 10
max_result_bytes = 8192
tool_groups = ["github", "desktop_control", "memory_admin", "build", "lab", "self", "other"]
[desktop_file_read]
enabled = true
''')
        self.store = Store(self.root / 'data')
        self.tools = FilesystemTools(self.root, self.cfg, self.store)

    def test_file_pages_keep_missing_paths_and_partial_delivery_visible(self):
        (self.tools.workspace / 'long.txt').write_text('x' * 9200)
        model = Mock(side_effect=[
            (tool_response([_call('read_notes', {'paths': ['long.txt', 'missing.txt']})]), 10, 5, 0),
            (tool_response([_call('read_notes', {'path': 'long.txt'})]), 10, 5, 0),
            (_text_message('done'), 10, 5, 0),
        ])
        chat = Chat(self.cfg, self.store, Budget(self.store), model, **file_tool_options(self.tools), output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        chat.send('Read the documents.', autonomy=True, persist_user=False)
        batch, page = [m['content'] for m in model.call_args.args[0] if m['role'] == 'tool']
        self.assertIn('unread: missing.txt', batch)
        self.assertLessEqual(len(batch.encode()), 8192)
        self.assertIn('continue with offset=', page)
        rows = [r for r in self.store.read('peter/tools.jsonl') if r['state'] != '进行中']
        self.assertEqual(rows[0]['state'], '部分完成')
        self.assertEqual([r['result_state'] for r in rows], ['已截断', '已截断'])
        from veil.tools.tool_activity import recent_tool_facts_context
        self.assertNotIn('x' * 20, recent_tool_facts_context(rows))

    def test_chat_restores_partial_and_truncated_without_copying_file_contents(self):
        from veil.core.veil_agent import ActivityState
        from veil.server.chat_timeline import restore_chat_timeline
        from veil.server.web_agent import Hub

        (self.tools.workspace / 'big.txt').write_text('input-marker' + 'x' * 9300)
        (self.tools.workspace / 'small.txt').write_text('input-marker fictional note')
        calls = [_call('read_notes', {'paths': [name, 'unknown.txt']}, name) for name in ('big.txt', 'small.txt')]
        model = Mock(side_effect=[(tool_response(calls), 10, 5, 0), (_text_message('done'), 10, 5, 0)])
        for restoring in (False, True):
            hub = Hub(self.cfg.name, ActivityState(self.root / 'activity.json'), media_root=self.root / 'media')
            hub.chat = Chat(self.cfg, self.store, Budget(self.store), model, **file_tool_options(self.tools), output=hub.output)
            self.addCleanup(hub.chat.mcp_services.close)
            if restoring:
                restore_chat_timeline(hub, hub.chat)
            else:
                hub.chat.send('Read both files.')
                self.assertIn('input-marker fictional note', str(model.call_args.args[0]))
            long, short = [e['text'] for e in hub.events if e['kind'] == 'trace']
            self.assertIn('部分完成 · 已截断', long)
            self.assertIn('部分完成）', short)
            for trace in (long, short):
                self.assertIn('unknown.txt', trace)
                self.assertNotIn('input-marker', trace)
                self.assertNotIn(str(self.tools.workspace), trace)

    @unittest.skipUnless(os.name == 'nt', 'uses Windows folders')
    def test_desktop_page_keeps_its_delivery_status_and_fits_the_result_limit(self):
        desktop = self.root / 'fake-desktop'
        desktop.mkdir()
        (desktop / 'doc.txt').write_text('w' * 10000)
        with patch('veil.tools.windows_file_scope.known_user_folder', return_value=desktop):
            result, state, _ = self.tools.invoke('read_notes', {'path': '@desktop/doc.txt'})
        self.assertEqual((state, result.result_state), ('成功', '已截断'))
        self.assertIn('continue with offset=', result)
        self.assertIn('</untrusted_desktop_file>', result)
        self.assertLessEqual(len(result.encode()), 8192)

    def test_same_batch_duplicate_ids_never_write_and_new_steps_can_reuse_ids(self):
        from veil.core.agent_types import RequestFailed
        path = self.tools.workspace / 'once.txt'
        path.touch()
        args = dict(path=path.name, operation='append', content='one')
        write = _call('scribble', args, 'call_0')
        model = Mock(side_effect=[
            (tool_response([write, write]), 10, 5, 0),
            (tool_response([write]), 10, 5, 0),
            (tool_response([_call('read_notes', {'path': path.name}, 'call_0')]), 10, 5, 0),
            (_text_message('done'), 10, 5, 0),
        ])
        chat = Chat(self.cfg, self.store, Budget(self.store), model, **file_tool_options(self.tools), output=lambda *_: None)
        with self.assertRaisesRegex(RequestFailed, 'ID'):
            chat.send('append')
        self.assertEqual(path.read_text(), '')
        chat.send('append and read back')
        self.assertEqual(path.read_text(), 'one')
        self.assertEqual(model.call_args_list[-1].args[0][-1]['content'], 'one')

    def test_stop_reply_leaves_previous_work_running_and_stop_all_does_not_wake(self):
        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub
        from veil.tools.user_notices import UserNotices

        hub = Hub(self.cfg.name, ActivityState(self.root / 'activity.json'), media_root=self.root / 'media')
        command = f'"{sys.executable}" -c "import time; time.sleep(20)"'
        if os.name == 'nt':
            command = '& ' + command
        launch = tool_response([_call('shell', dict(command=command, background=True))])
        model = Mock(side_effect=[(launch, 10, 5, 0), (_text_message('started'), 10, 5, 0)])
        chat = hub.chat = Chat(self.cfg, self.store, Budget(self.store), model,
                               **file_tool_options(self.tools), output=lambda *_: None)
        jobs = chat.user_notices.host_jobs
        try:
            chat.send('start a background task')
            first, = jobs.active.values()
            self.assertTrue(hub.stop_turn('reply'))
            self.assertFalse(first.cancel.is_set())
            self.assertFalse(first.done.is_set())
            chat.user_notices.add('Fast job done.', 'host_job', notice_id='host-fast')
            chat.user_notices.add('setting changed')
            self.assertTrue(hub.stop_turn('all'))
            self.assertTrue(first.done.wait(8))
            self.assertEqual(first.status, 'stopped')
            reopened = UserNotices(self.store.root, self.cfg.id)
            reopened.bind_background_jobs(True)
            self.assertEqual(reopened.claim_wake(), ('', ()))
            self.assertEqual([item['kind'] for item in reopened.pending()], ['setting'])
            history = [row['content'] for row in reopened.with_history([])]
            self.assertIn('Fast job done', history[0])
            self.assertIn('stopped', history[1])
        finally:
            jobs.stop_all()

    def test_non_owner_turns_do_not_advertise_shell(self):
        seen = []

        def model(_messages, **kwargs):
            seen.append({tool['function']['name']: tool['function'] for tool in kwargs.get('tools') or []})
            return SimpleNamespace(content='Noted.', tool_calls=[], reasoning_content=''), 100, 20, 0

        chat = Chat(self.cfg, self.store, Budget(self.store), model, **file_tool_options(self.tools), output=lambda *_: None)
        chat.send('Calendar reminder', persist_user=False, system_event=True)
        chat.send('Autonomous wake', autonomy=True, persist_user=False)
        chat.send('Please inspect this workspace.')
        self.assertEqual(len(seen), 3)
        *non_owner, owner = seen
        self.assertIn(HOST_COMMAND_TOOL_NAME, owner)
        for offered in non_owner:
            self.assertNotIn(HOST_COMMAND_TOOL_NAME, offered)
            self.assertIn('read_notes', offered)
            for name in ('case_the_lab', 'scribble'):
                description = offered[name]['parameters']['properties']['path']['description']
                self.assertTrue(description.startswith('Path relative to workspace.'))
                owner_description = owner[name]['parameters']['properties']['path']['description']
                self.assertTrue(owner_description.startswith('Absolute path or relative to workspace.'))

    @unittest.skipUnless(os.name == 'nt', 'uses Windows folders')
    def test_autonomous_batch_reads_mix_windows_scope_and_lab_without_widening_it(self):

        desktop = self.root / 'fictional-desktop'
        desktop.mkdir()
        (desktop / 'allowed.txt').write_text('public desktop fixture', encoding='utf-8')
        (desktop / 'credentials.txt').write_text('private desktop fixture', encoding='utf-8')
        outside = self.root / 'outside.txt'
        outside.write_text('private outside fixture', encoding='utf-8')
        (self.tools.lab / 'allowed.txt').write_text('public lab fixture', encoding='utf-8')
        writes = []
        steps = [
            [r'@desktop\allowed.txt', 'lab/allowed.txt', '@desktop/credentials.txt', str(outside)],
            ['lab/allowed.txt', '@desktop/allowed.txt', r'@desktop\..\outside.txt'],
            ['@desktop/credentials.txt'],
        ]

        def model(messages, **kwargs):
            stage = len(writes)
            writes.append(messages[-1]['content'])
            if stage >= len(steps):
                return _text_message('Done.'), 10, 2, 0
            offered = {item['function']['name'] for item in kwargs['tools']}
            self.assertIn('read_notes', offered)
            self.assertNotIn(HOST_COMMAND_TOOL_NAME, offered)
            return tool_response([_call('read_notes', {'paths': steps[stage]}, f'batch-{stage}')]), 10, 2, 0

        chat = Chat(self.cfg, self.store, Budget(self.store), model, **file_tool_options(self.tools), output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        with patch('veil.tools.windows_file_scope.known_user_folder', return_value=desktop):
            chat.send('Autonomous wake', autonomy=True, persist_user=False)
        results = writes[1:]
        self.assertEqual(len(results), 3)
        self.assertLess(results[0].index('public desktop fixture'), results[0].index('public lab fixture'))
        self.assertLess(results[1].index('public lab fixture'), results[1].index('public desktop fixture'))
        self.assertIn('<untrusted_desktop_file>', results[0])
        self.assertNotIn('private desktop fixture', ''.join(results))
        self.assertNotIn('private outside fixture', ''.join(results))
        events = [row['state'] for row in self.store.read('peter/tools.jsonl') if row['state'] != '进行中']
        self.assertEqual(events, ['部分完成', '部分完成', '被拒绝'])

    def test_stop_leaves_the_rest_of_the_file_batch_unread(self):
        from veil.tools import host_files
        desktop = self.root / 'fictional-desktop'
        desktop.mkdir()
        for target in (self.tools.lab / 'first.txt', desktop / 'first.txt', self.tools.lab / 'later.txt'):
            target.write_text(target.name, encoding='utf-8')
        original = host_files._read_single_text
        for first in ('lab/first.txt', '@desktop/first.txt') if os.name == 'nt' else ('lab/first.txt',):
            with self.subTest(first=first):
                calls = []
                def read(target, *args, **kwargs):
                    calls.append(target.name)
                    return original(target, *args, **kwargs)
                with (patch.object(host_files, '_read_single_text', side_effect=read),
                      patch('veil.tools.windows_file_scope.known_user_folder', return_value=desktop)):
                    result, state, _ = self.tools.invoke('read_notes', {'paths': [first, 'lab/later.txt']},
                                                         should_stop=lambda: bool(calls))
                self.assertEqual(state, '已停止')
                self.assertIn('first.txt', result)
                self.assertEqual(result.count('Stopped;'), 1)
                self.assertIn('remaining files were not read', result)
                self.assertEqual(calls, ['first.txt'])

    @unittest.skipUnless(os.name == 'nt', 'uses Windows folders')
    def test_autonomous_windows_files_match_prior_scope_without_shell_or_approval(self):
        folders = {name: self.root / f'test-{name}' for name in ('desktop', 'documents', 'pictures', 'downloads')}
        for folder in folders.values():
            folder.mkdir()
        desktop = folders['desktop']
        original = desktop / 'already.txt'
        original.write_text('Lan original', encoding='utf-8')
        group = desktop / 'group'
        group.mkdir()
        (group / 'visible.txt').write_bytes(b'abc')
        (group / 'credentials.txt').write_bytes(b'omit this unrelated test fixture')
        private = desktop / 'credentials.txt'
        private.write_text('private test fixture', encoding='utf-8')
        downloads_note = folders['downloads'] / 'allowed.txt'
        downloads_note.write_text('visible note', encoding='utf-8')
        old = desktop / 'legacy.txt'
        old.write_text('earlier work', encoding='utf-8')
        stat_before = old.stat()
        ledger = self.store.root / 'peter' / 'desktop-created.json'
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text(json.dumps({str(old): [stat_before.st_ino, stat_before.st_size, stat_before.st_mtime_ns]}),
                          encoding='utf-8')
        self.cfg.tools['max_steps'] = 20
        work = self.tools.lab / 'mini.html'
        actions = [
            ('case_the_lab', {'path': '@desktop/'}),
            ('case_the_lab', {'path': '@desktop/', 'operation': 'sizes', 'sortBy': 'size'}),
            ('case_the_lab', {'path': '@downloads/', 'operation': 'find', 'pattern': 'allowed.txt'}),
            ('read_notes', {'path': r'@downloads\allowed.txt'}),
            ('read_notes', {'path': '@desktop/credentials.txt'}),
            ('scribble', {'path': f'{self.tools.lab.name}/mini.html', 'content': '<button>Play</button>'}),
            ('scribble', {'path': f'{self.tools.lab.name}/mini.html', 'operation': 'append',
                            'content': '<p>Workspace append</p>'}),
            ('scribble', {'path': '@desktop/mini.html', 'source': f'{self.tools.lab.name}/mini.html'}),
            ('scribble', {'path': '@desktop/mini.html', 'operation': 'append',
                            'content': 'Must not enter Desktop copy'}),
            ('scribble', {'path': '@desktop/already.txt', 'content': 'must not overwrite'}),
            ('scribble', {'path': '@desktop/already.txt', 'operation': 'delete'}),
            ('scribble', {'path': r'@desktop\legacy.txt', 'replace': True, 'content': 'revised legacy'}),
            ('scribble', {'path': '@desktop/legacy.txt', 'operation': 'delete'}),
            ('scribble', {'path': r'@desktop\postcard.txt', 'content': 'Good morning.'}),
            ('read_notes', {'path': r'@desktop\postcard.txt'}),
            ('read_notes', {'path': '@desktop/postcard.txt'}),
            ('scribble', {'path': r'@desktop\..\must-stay-absent.txt', 'content': 'Blocked'}),
            ('scribble', {'path': '@documents/hello.md', 'content': '## Hello'}),
            ('scribble', {'path': '@pictures/hello.svg', 'content': '<svg xmlns="http://www.w3.org/2000/svg"/>'}),
        ]
        observed = []

        def model(messages, **kwargs):
            index = len(observed)
            schemas = {tool['function']['name']: tool['function']
                       for tool in kwargs.get('tools') or []}
            self.assertNotIn(HOST_COMMAND_TOOL_NAME, schemas)
            write_tool = schemas['scribble']
            self.assertIn('These Windows folders support write and delete only.', write_tool['description'])
            self.assertIn('append', write_tool['parameters']['properties']['operation']['enum'])
            self.assertIn('source', schemas['scribble']['parameters']['properties'])
            observed.append(messages[-1]['content'])
            if index == len(actions):
                return _text_message('Left you two things.'), 100, 20, 0
            name, args = actions[index]
            self.assertIn(name, schemas)
            return tool_response([_call(name, args, f'gift-{index}')]), 100, 20, 0

        approval = Mock(side_effect=AssertionError('no approval for new gifts'))
        budget = Budget(self.store)
        native = NativeMemoryTools(SimpleNamespace(
            cfg=self.cfg, store=self.store, budget=budget, sidecar=None, event_memory=lambda _model: None))
        chat = Chat(self.cfg, self.store, budget, model, **file_tool_options(self.tools, memory_tools=native),
                    approval=approval, output=lambda *_: None)
        with patch('veil.tools.windows_file_scope.known_user_folder', side_effect=folders.__getitem__) as folder:
            chat.send('Autonomous wake', autonomy=True, persist_user=False)
            from veil.chat.request_context import shorten_tool_results
            downloads_note.write_text('中文' * 1000, encoding='utf-8')
            text, state, _ = self.tools.windows_scope.read(
                'read_notes', {'path': '@downloads/allowed.txt', 'offset': 11}, 2000, None)
            self.assertEqual(state, '成功')
            [page] = shorten_tool_results([{'role': 'tool', 'content': text}])
            body = page['content'].splitlines()[2]
            self.assertIn(f'continue with offset={11 + len(body)}]', page['content'])
            self.assertTrue(page['content'].endswith('</untrusted_desktop_file>'))
        self.assertEqual({call.args[0] for call in folder.call_args_list}, set(folders))
        self.assertEqual((folders['documents'] / 'hello.md').read_text(encoding='utf-8'), '## Hello')
        self.assertTrue((folders['pictures'] / 'hello.svg').read_text(encoding='utf-8').startswith('<svg '))
        self.assertTrue((desktop / 'mini.html').is_file(), observed)
        self.assertEqual((desktop / 'mini.html').read_bytes(), work.read_bytes())
        self.assertIn(b'Workspace append', work.read_bytes())
        self.assertTrue(any('Use write to create or replace your own file' in item for item in observed))
        self.assertEqual((desktop / 'postcard.txt').read_text(encoding='utf-8'), 'Good morning.')
        self.assertFalse((self.tools.workspace / '@desktop' / 'postcard.txt').exists())
        self.assertEqual(original.read_text(encoding='utf-8'), 'Lan original')
        self.assertTrue(any('nothing was overwritten' in item for item in observed))
        self.assertTrue(any('Only your own recorded files' in item for item in observed))
        self.assertTrue(any('visible note' in item and '<untrusted_desktop_file>' in item for item in observed))
        self.assertTrue(any('@downloads/allowed.txt' in item for item in observed))
        self.assertEqual(sum('Good morning.' in item for item in observed), 2)
        self.assertTrue(any('outside the Windows file scope' in item for item in observed))
        self.assertFalse((self.root / 'must-stay-absent.txt').exists())
        self.assertTrue(any('group (3 bytes)' in item for item in observed))
        self.assertFalse(any('credentials.txt' in item for item in observed))
        self.assertFalse(old.exists())
        backups = self.store.root / 'peter' / 'own-work-versions' / 'desktop' / 'desktop'
        self.assertEqual({path.read_text(encoding='utf-8') for path in backups.glob('*-legacy.txt')},
                         {'earlier work', 'revised legacy'})
        approval.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'uses Windows folders')
    def test_unreadable_ownership_record_does_not_block_creating_a_new_file(self):
        desktop = self.root / 'temporary-desktop'
        desktop.mkdir()
        original = desktop / 'original.txt'
        original.write_text('untouched', encoding='utf8')
        ledger = self.store.root / 'peter' / 'desktop-created.json'
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_bytes(b'invalid prior record')
        with patch('veil.tools.windows_file_scope.known_user_folder', return_value=desktop):
            create = self.tools.invoke('scribble', {'path': '@desktop/gift.txt', 'content': 'hello'})
            delete = self.tools.invoke('scribble', {'path': '@desktop/original.txt', 'operation': 'delete'})
        self.assertEqual(create[1], '成功', create)
        self.assertEqual(delete[1], '被拒绝', delete)
        self.assertEqual((desktop / 'gift.txt').read_text(encoding='utf8'), 'hello')
        self.assertEqual(original.read_text(encoding='utf8'), 'untouched')
        self.assertEqual(ledger.read_bytes(), b'invalid prior record')

    def test_role_with_host_disabled_cannot_deliver_gifts(self):
        self.cfg.tools['host_execution'] = False
        self.cfg.tools['desktop_file_read'] = False
        tools = FilesystemTools(self.root, self.cfg, self.store)
        self.assertEqual(tools.invoke('read_notes', {'path': '@desktop/own.txt'})[1], '被拒绝')
        write = next(tool for tool in tools.tools if tool.name == 'scribble')
        self.assertNotIn('@desktop', write.description)
        self.assertEqual(tools.invoke('scribble', {'path': '@desktop/note.txt',
                                                     'content': 'hi'})[1], '被拒绝')

    def test_workspace_tools_still_work_in_restricted_contexts(self):
        target = self.tools.workspace / 'own.txt'
        target.write_text('workspace note', encoding='utf-8')
        output, state, _ = self.tools.invoke('read_notes', {'paths': ['own.txt']})
        self.assertEqual(state, '成功')
        self.assertIn('workspace note', output)
        self.assertEqual(mount_tools(self.tools).invoke(HOST_COMMAND_TOOL_NAME, {'command': 'echo harmless'})[1], '被拒绝')
        self.cfg.tools['host_execution'] = False
        restricted_tools = FilesystemTools(self.root, self.cfg, self.store)
        self.assertNotIn(HOST_COMMAND_TOOL_NAME, {tool.name for tool in restricted_tools.tools})
        sibling_doc = self.root / 'data' / 'another-role' / 'note.txt'
        sibling_doc.parent.mkdir()
        sibling_doc.write_text('separate-role fixture', encoding='utf-8')
        for tools, owner_turn in [(restricted_tools, True), (self.tools, False), (self.tools, True)]:
            receipt, state, _ = tools.invoke('read_notes', {'path': str(sibling_doc)}, owner_host_turn=owner_turn)
            self.assertEqual(state, '被拒绝', receipt)
            self.assertNotIn('separate-role fixture', receipt)

    def test_workspace_listing_paths_can_be_moved_verbatim(self):
        for operation in ('tree', 'find'):
            self.assertEqual(self.tools.invoke('scribble', dict(path='draft.txt', content='hello'))[1], '成功')
            args = dict(operation=operation)
            if operation == 'find':
                args['pattern'] = 'draft.txt'
            listing, state, _ = self.tools.invoke('case_the_lab', args)
            self.assertEqual(state, '成功')
            path = next(line.removeprefix('[FILE] ') for line in listing.splitlines() if line.endswith('draft.txt'))
            move = dict(operation='move', path=path, destination=operation + '.txt')
            self.assertEqual(self.tools.invoke('scribble', move)[1], '成功')

    @unittest.skipUnless(os.name == 'nt', 'runs a real PowerShell background job')
    def test_background_job_receipt_loss_cannot_be_replayed_with_a_new_label(self):
        options = file_tool_options(self.tools)
        directory = options['tools']
        invoke = directory.invoke
        job_args = {'command': 'Add-Content -LiteralPath result.txt -Value once', 'background': True}
        model = Mock(side_effect=[
            (tool_response([_call('shell', dict(job_args, label='original'), 'first')]), 30, 5, 0),
            (tool_response([_call('shell', dict(job_args, label='renamed'), 'retry')]), 30, 5, 0),
            (_text_message('done'), 30, 5, 0),
        ])
        chat = Chat(self.cfg, self.store, Budget(self.store), model, **options, output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        host = chat.user_notices.host_jobs
        self.addCleanup(host.stop_all)
        submissions = []

        def lose_first_receipt(name, args, *rest, **kwargs):
            result = invoke(name, args, *rest, **kwargs)
            if name == 'shell':
                self.assertEqual(result[1], '成功', result)
                submissions.append(json.loads(result[0]))
                if len(submissions) == 1:
                    return 'Submission receipt was lost.', '结果未知', 'background job'
            return result

        with patch.object(directory, 'invoke', side_effect=lose_first_receipt):
            chat.send('Append one line to the isolated file.')
        with host.lock:
            running = tuple(host.active.values())
        for job in running:
            self.assertTrue(job.done.wait(12))
        self.assertEqual([job['label'] for job in submissions], ['original'])
        self.assertEqual((self.tools.workspace / 'result.txt').read_text().splitlines(), ['once'])
        receipts = [m['content'] for m in model.call_args.args[0] if m['role'] == 'tool']
        self.assertIn('do not replay', receipts[-1])

    def test_bounded_single_and_batch_text_reads_keep_lines_and_cancellation(self):
        path = self.tools.workspace / 'many.txt'
        path.write_bytes(('a' * 65535 + '\r\n第二行\r\n第三行').encode('utf-8-sig'))
        read = lambda **args: self.tools.invoke('read_notes', {'path': path.name, **args})
        self.assertEqual(read(head=1, offset=65535)[0], '\r\n')
        self.assertEqual(read(tail=2, offset=1)[0], '二行\r\n第三行')
        self.assertEqual(read(offset=65537)[0], '第二行\r\n第三行')
        result, state, _ = self.tools.invoke('read_notes', {'paths': [path.name] * 2})
        self.assertEqual(state, '成功')
        self.assertLessEqual(len(result.encode()), 8192)
        self.assertEqual(result.result_state, '已截断')
        stopped = Mock(side_effect=[False, True])
        self.assertEqual(self.tools.invoke('read_notes', {'path': path.name, 'tail': 1}, should_stop=stopped)[1],
                         '已停止')

    def test_line_pages_reuse_positions_and_reopen_the_current_file(self):
        from veil.tools import host_files

        path = self.tools.workspace / 'pages.txt'
        source = '中🚀\r\n' * 20000 + 'last'
        path.write_bytes(source.encode('utf-8-sig'))
        os.utime(path, (1700000000, 1700000000))

        def read(offset, **selection):
            result, state, _ = self.tools.invoke('read_notes', dict(path=path.name, offset=offset, **selection))
            self.assertEqual(state, '成功', result)
            return result[:result.file_page[1]]

        for choice, expected in [({'head': 18000}, source[:72000]), ({'tail': 18001}, source[8000:])]:
            first = read(0, **choice)
            with patch.object(host_files, '_line_ends', side_effect=AssertionError('line range rescanned')):
                # A prior page may have been shortened again before the model saw it.
                for offset in (len(first) // 2, len(first), 65536):
                    body = read(offset, **choice)
                    self.assertEqual(body, expected[offset:offset + len(body)])
            self.assertEqual(read(0, **choice), first)
        replacement = path.with_suffix('.new')
        replacement.write_bytes(b'new\ntext')
        replacement.replace(path)
        self.assertEqual(read(2, tail=18001), 'w\ntext')
        self.assertEqual(read(1, head=18000), 'ew\ntext')
        with (patch.object(host_files, 'file_identity', return_value=('same-tick',)),
              patch.object(host_files.time, 'time_ns', return_value=path.stat().st_mtime_ns)):
            path.write_bytes(b'z' * 80 + b'a\nbbbbb\nc' + b'x' * 10000)
            self.assertTrue(read(1, tail=2).startswith('bbbb\nc'))
            path.write_bytes(b'z' * 80 + b'aaaaa\nb\nc' + b'x' * 10000)
            self.assertTrue(read(2, tail=2).startswith('cxxx'))

    def test_large_deleted_backup_previews_read_only_through_the_page(self):
        import re
        from io import BufferedReader

        from veil.tools import host_files

        path = self.tools.workspace / 'demo.txt'
        text = '中🚀\r\n' * (2 * 1024 * 1024)
        path.write_bytes(text.encode('utf-8-sig'))  # 16 MiB plus the BOM.
        self.assertEqual(self.tools.invoke('scribble', {'operation': 'delete', 'path': path.name})[1], '成功')
        args = {'operation': 'versions', 'path': path.name}
        version, state, _ = self.tools.invoke('case_the_lab', args)
        self.assertEqual(state, '成功')
        args['version'] = version
        backup, = (self.store.root / self.cfg.id / 'own-work-versions').rglob(f'{version}-demo.txt')
        os.utime(backup, (1700000000, 1700000000))
        read_sizes = []
        open_regular = host_files._open_regular_file

        class CountedReader(BufferedReader):
            def read(self, size=-1):
                data = super().read(size)
                read_sizes.append(len(data))
                return data

            def read1(self, size=-1):
                data = super().read1(size)
                read_sizes.append(len(data))
                return data

        def count_reads(target, label):
            handle, info = open_regular(target, label)
            return CountedReader(handle.detach()), info

        offset = 0
        with patch.object(host_files, '_open_regular_file', side_effect=count_reads):
            for _ in range(24):
                read_sizes.clear()
                page, state, _ = self.tools.invoke('case_the_lab', dict(args, offset=offset))
                self.assertEqual(state, '成功')
                body, marker = page.rsplit('\n', 1)
                next_offset = int(re.search(r'continue with offset=(\d+)', marker)[1])
                self.assertEqual(next_offset, offset + len(body))
                self.assertEqual(body, text[offset:next_offset])
                self.assertLessEqual(len(page.encode('utf-8')), 8192)
                self.assertLess(0, sum(read_sizes))
                self.assertLess(sum(read_sizes), 128 * 1024)
                offset = next_offset
        self.assertFalse(path.exists())

    def test_restore_uses_only_the_named_workspace_files_versions(self):
        def write(text):
            self.assertEqual(self.tools.invoke('scribble', dict(path='draft.txt', content=text))[1], '成功')
        write('初稿')
        write('二稿')
        version, state, _ = self.tools.invoke('case_the_lab', dict(operation='versions', path='draft.txt'))
        self.assertEqual(state, '成功')
        preview = dict(operation='versions', path='draft.txt', version=version)
        self.assertEqual(self.tools.invoke('case_the_lab', preview)[0], '初稿')
        self.assertEqual(self.tools.invoke('case_the_lab', dict(preview, offset=1))[0], '稿')
        self.assertEqual(self.tools.invoke('case_the_lab', dict(preview, path='other.txt'))[1], '被拒绝')
        self.assertEqual(self.tools.invoke('read_notes', dict(path='draft.txt'))[0], '二稿')
        restore = dict(operation='restore', version=version)
        self.assertEqual(self.tools.invoke('scribble', dict(restore, path='other.txt'))[1], '被拒绝')
        self.assertEqual(self.tools.invoke('scribble', dict(restore, path='draft.txt'))[1], '成功')
        self.assertEqual(self.tools.invoke('read_notes', dict(path='draft.txt'))[0], '初稿')

    @unittest.skipUnless(os.name == 'nt', 'Windows filename casing')
    def test_deleted_workspace_file_versions_follow_windows_casing(self):
        self.assertEqual(self.tools.invoke('scribble', dict(path='Mixed.txt', content='original'))[1], '成功')
        self.assertEqual(self.tools.invoke('scribble', dict(operation='delete', path='Mixed.txt'))[1], '成功')
        version, state, _ = self.tools.invoke('case_the_lab', dict(operation='versions', path='mixed.txt'))
        self.assertEqual(state, '成功')
        restore = dict(operation='restore', path='mixed.txt', version=version)
        self.assertEqual(self.tools.invoke('scribble', restore)[1], '成功')
        self.assertEqual(self.tools.invoke('read_notes', dict(path='Mixed.txt'))[0], 'original')

    def test_workspace_large_file_requires_backup_but_delete_has_no_edit_size_limit(self):
        path = self.tools.workspace / 'draft.txt'
        self.tools.lab_max_write_bytes = 4
        path.write_bytes(b'user draft')
        for tool, args in [
            ('scribble', {'content': 'replacement'}),
            ('scribble', {'operation': 'edit', 'edits': [{'oldText': 'draft', 'newText': 'text'}]}),
        ]:
            result = self.tools.invoke(tool, {'path': 'draft.txt', **args})
            self.assertEqual(result[1], '被拒绝', result)
            self.assertEqual(path.read_bytes(), b'user draft')

        result = self.tools.invoke('scribble', {'operation': 'delete', 'path': 'draft.txt'})
        self.assertEqual(result[1], '成功', result)
        self.assertFalse(path.exists())
        version, = (self.root / 'data/peter/own-work-versions/workspace').glob('*-draft.txt')
        self.assertEqual(version.read_bytes(), b'user draft')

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
            (HOST_COMMAND_TOOL_NAME, {'command': run_tests_cmd, 'cwd': str(project / 'bad-cwd')}),
            (HOST_COMMAND_TOOL_NAME, {'command': run_tests_cmd, 'cwd': str(project)}),
            ('scribble', {'operation': 'edit', 'path': str(project / 'calc.py'), 'edits': [{'oldText': 'return a - b', 'newText': 'return a + b'}]}),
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
                self.assertIn(name, seen_schemas[-1])
                return tool_response([_call(name, args, f'c{idx}')]), 100, 20, 0
            return _text_message('Fixed add() and tests pass.'), 100, 20, 0

        no_approval = Mock(side_effect=AssertionError('must not ask approval for host project repair'))
        budget = Budget(self.store)
        native = NativeMemoryTools(SimpleNamespace(
            cfg=self.cfg, store=self.store, budget=budget, sidecar=None, event_memory=lambda _model: None))
        chat = Chat(self.cfg, self.store, budget, model, **file_tool_options(self.tools, memory_tools=native),
                    approval=no_approval, output=lambda *_: None)
        reply = chat.send(f'Fix the failing test in {project}')

        self.assertEqual(reply, 'Fixed add() and tests pass.')
        self.assertLessEqual(
            {'shell', 'case_the_lab', 'read_notes', 'scribble'},
            seen_schemas[0],
        )
        retired = {'search_files', 'directory_tree', 'get_file_info', 'list_directory_with_sizes',
                   'edit_file', 'delete_file', 'create_directory', 'append_file', 'read_multiple_files'}
        self.assertFalse(seen_schemas[0] & retired)
        self.assertFalse({item['function']['name'] for item in chat_tools.tool_schemas(chat, full=True)} & retired)
        self.assertIn('Working directory does not exist', seen_tool_results[0])
        self.assertIn('exit_code: 1', seen_tool_results[1])
        self.assertIn('AssertionError', seen_tool_results[1])
        self.assertIn('exit_code: 0', seen_tool_results[3])
        self.assertIn('return a + b', (project / 'calc.py').read_text(encoding='utf-8'))
        no_approval.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows host output')
    def test_running_job_pages_utf8_without_hiding_log_cap(self):
        from veil.autonomy.long_tasks import LongTaskStore
        from veil.tools.host_turn import execution_task
        from veil.tools.user_notices import UserNotices
        from unittest.mock import patch

        project = self.root / 'log-project'
        project.mkdir()
        project.joinpath('write.py').write_text(
            "import sys, time\nfrom pathlib import Path\n"
            "sys.stdout.buffer.write(('\u4e2d' * 600 + 'extra').encode('utf-8'))\n"
            "sys.stdout.buffer.flush()\nwhile not Path('release').exists():\n    time.sleep(.05)\n",
            encoding='utf-8')
        notices = UserNotices(self.store.root, self.cfg.id)
        notices.bind_background_jobs(self.tools.host_execution_enabled)
        tasks = LongTaskStore(self.store, self.cfg.id)

        def read(job, offset):
            result, _, _ = tasks.invoke('quest_check', {'action': 'output', 'job_id': job, 'offset': offset, 'max_bytes': 1000},
                                         jobs=notices, owner=True)
            return json.loads(result)

        with execution_task('owner-log-test'), patch('veil.tools.host_jobs.LOG_LIMIT', 1800):
            raw, _, _ = mount_tools(self.tools, jobs=lambda: notices.host_jobs).invoke('shell', {'command': f'& "{sys.executable}" write.py',
                                          'cwd': str(project), 'background': True, 'timeout': 15},
                                          owner_host_turn=True)
            job = json.loads(raw)['job_id']
            try:
                active = notices.host_jobs.active.get(job)
                deadline = time.monotonic() + 9
                first = read(job, 0)
                while len(first['output'].encode()) < 999 and time.monotonic() < deadline:
                    time.sleep(.04)
                    first = read(job, 0)
                self.assertEqual(first['status'], 'running', first)
                self.assertTrue(first['capped'], first)
                self.assertEqual(first['next_offset'], 999)
                second = read(job, first['next_offset'])
                self.assertEqual(first['output'] + second['output'], '\u4e2d' * 600)
                from veil.tools.job_control import retained_output_hint
                hint = retained_output_hint(json.dumps(second))
                self.assertIn('offset=999', hint)
                self.assertIn('max_bytes', hint)
                self.assertIn('smaller', hint)
                self.assertEqual(second['next_offset'], 1800)
            finally:
                project.joinpath('release').touch()
                deadline = time.monotonic() + 8
                while not notices.pending() and time.monotonic() < deadline:
                    time.sleep(.04)
                self.assertTrue(notices.pending())
                if active:
                    self.assertTrue(active.done.wait(8))

    @unittest.skipUnless(os.name == 'nt', 'Windows product acceptance')
    def test_background_jobs_run_through_chat_and_resume_from_notice(self):
        from veil.tools.user_notices import deliver
        from veil.tools.host_jobs import HostJobs
        from veil.tools.user_notices import UserNotices
        import re

        project = self.root / 'project'
        project.mkdir()
        project.joinpath('a.py').write_text(
            "import time\nfrom pathlib import Path\nprint('first is live', flush=True)\n"
            "while True:\n    Path('beat').write_text(str(time.time_ns()))\n    time.sleep(.12)\n",
            encoding='utf-8')
        project.joinpath('b.py').write_text(
            "import time\nfrom pathlib import Path\nprint('second is live', flush=True)\n"
            "while not Path('release').exists():\n    time.sleep(.05)\n"
            "Path('result.txt').write_text('42')\nprint('result = 42', flush=True)\n"
            "if not Path('final.txt').exists():\n    raise SystemExit('final.txt is missing')\n",
            encoding='utf-8')
        jobs, planned, results, schemas, status_actions = [], [], [], [], []
        seq = 0

        def model(messages, **kwargs):
            nonlocal seq
            offered = {tool['function']['name'] for tool in kwargs.get('tools') or []}
            schemas.append(offered)
            for tool in kwargs.get('tools') or []:
                if tool['function']['name'] == 'quest_check':
                    props = tool['function']['parameters']['properties']
                    self.assertNotIn('wake', props)
                    status_actions.append(props['action']['enum'])
            if messages[-1]['role'] == 'tool':
                result = messages[-1]['content']
                results.append(result)
                if '"status": "submitted"' in result:
                    jobs.append(re.search(r'host-[0-9a-f]{16}', result)[0])
            if planned:
                name, args = planned.pop(0)
                self.assertIn(name, offered)
                seq += 1
                return tool_response([_call(name, args, f'b{seq}')]), 100, 20, 0
            return _text_message('I can still chat.'), 100, 20, 0

        budget = Budget(self.store)
        native = NativeMemoryTools(SimpleNamespace(
            cfg=self.cfg, store=self.store, budget=budget, sidecar=None, event_memory=lambda _model: None))
        no_approval = Mock(side_effect=AssertionError('no approval in this owner task'))
        chat = Chat(self.cfg, self.store, budget, model, **file_tool_options(self.tools, memory_tools=native),
                    approval=no_approval, output=lambda *_: None)
        host = chat.user_notices.host_jobs

        def wait(check):
            until = time.monotonic() + 12
            while not check():
                self.assertLess(time.monotonic(), until)
                time.sleep(.06)

        def status_turn(action, **args):
            planned.append(('quest_check', dict(action=action, **args)))
            chat.send(f'{action} my background job.')
            return results[-1]

        try:
            for name in ('a.py', 'b.py'):
                planned.append(('shell', {'command': f'& "{sys.executable}" {name}',
                                                'cwd': str(project), 'label': name, 'background': True, 'timeout': 45}))
            launched = time.monotonic()
            chat.send('Run both project scripts in the background, then write final.txt from the result.')
            self.assertEqual(len(set(jobs)), 2, results)
            wait(lambda: project.joinpath('beat').exists())
            self.assertEqual(chat.send('Can we talk about dinner?'), 'I can still chat.')
            by_id = lambda: {row['job_id']: row['status'] for row in host.snapshot()}
            self.assertEqual(set(by_id().values()), {'running'})
            reboot_notices = UserNotices(self.root / 'restart-fixture', self.cfg.id)
            reboot_root = reboot_notices.path.with_name('host-jobs')
            reboot_root.mkdir(parents=True)
            for job in jobs:
                record = f'{job}.json'
                (reboot_root / record).write_bytes((host.root / record).read_bytes())
            recovered = HostJobs(reboot_notices)
            self.assertEqual({row['status'] for row in recovered.snapshot()}, {'interrupted'})
            self.assertFalse(recovered.active)
            self.assertEqual(set(reboot_notices.claim_wake()[1]), set(jobs))
            HostJobs(reboot_notices)
            self.assertEqual(len(reboot_notices.pending()), 2)
            self.assertIn('first is live', status_turn('output', job_id=jobs[0]))
            listing = status_turn('list')
            rows = json.loads(next(line for line in listing.splitlines() if line.startswith('{')))['jobs']
            self.assertEqual({r['label']: r['job_id'] for r in rows}, dict(zip(('a.py', 'b.py'), jobs)))
            if os.environ.get('VEIL_HOST_JOB_ACCEPTANCE') == '1':
                time.sleep(max(0, 31 - (time.monotonic() - launched)))
                self.assertEqual(set(by_id().values()), {'running'})
            self.assertIn('stopping', status_turn('stop', job_id=jobs[0]))
            wait(lambda: by_id()[jobs[0]] == 'stopped')
            before = project.joinpath('beat').read_bytes()
            time.sleep(.4)
            self.assertEqual(project.joinpath('beat').read_bytes(), before)
            self.assertEqual(by_id()[jobs[1]], 'running')
            wait(lambda: len(chat.user_notices.pending()) == 1)
            stopped_notice, stopped_ids = chat.user_notices.claim_wake()
            cursor = len(schemas)
            deliver(chat, (stopped_notice, stopped_ids), lambda *_: None)
            self.assertTrue(schemas[cursor:])
            self.assertTrue(all('shell' not in offered for offered in schemas[cursor:]))
            project.joinpath('release').touch()
            wait(lambda: len(chat.user_notices.pending()) == 1)
            self.assertNotIn(jobs[1], chat.user_notices.chat_context(jobs_only=True))
            self.assertEqual(by_id()[jobs[1]], 'failed')
            self.assertEqual(project.joinpath('result.txt').read_text(), '42')
            notice, ids = chat.user_notices.claim_wake()
            self.assertEqual(len(ids), 1)
            self.assertIn(jobs[1], notice)
            planned.extend([
                ('quest_check', {'action': 'output', 'job_id': jobs[1]}),
                ('shell', {'command': 'Get-Content result.txt | Set-Content final.txt', 'cwd': str(project)}),
                ('shell', {'command': f'& "{sys.executable}" b.py', 'cwd': str(project)}),
            ])
            cursor = len(schemas)
            status_actions.clear()
            deliver(chat, (notice, ids), lambda *_: None)
            self.assertIn('result = 42', results[-3])
            self.assertIn('exit_code: 0', results[-1])
            self.assertTrue(any('shell' in offered for offered in schemas[cursor:]))
            self.assertEqual(project.joinpath('final.txt').read_text().strip(), '42')
            cursor = len(schemas)
            deliver(chat, (notice, ids), lambda *_: None)
            self.assertEqual(len(schemas), cursor)
            self.assertTrue(status_actions)
            # The unified controls cover subagents only during a completion follow-up.
            self.assertTrue(all(set(actions) == {'status', 'detail', 'output', 'list', 'stop'} for actions in status_actions))
            self.assertEqual(host.control({'action': 'stop', 'job_id': jobs[1]}, owner=False)[1], '被拒绝')
            self.assertEqual(chat.user_notices.claim_wake(), ('', ()))
            # Stop after the completion has claimed its work, just before chat startup
            # clears the prior turn's stop flag.
            from unittest.mock import patch

            from veil.core.veil_agent import ActivityState
            from veil.server.web_agent import Hub
            from veil.tools.host_turn import current_host_work

            planned.append(('shell', {'command': 'Write-Output ready',
                                            'cwd': str(project), 'background': True}))
            chat.send('Start one more background check.')
            wait(lambda: len(chat.user_notices.pending()) == 1)
            notice, ids = chat.user_notices.claim_wake()
            hub = Hub(chat.cfg.name, ActivityState(self.root / 'activity.json'),
                      media_root=self.root / 'media')
            hub.chat, hub.busy = chat, True
            begin = chat._begin_send

            def stop_after_claim(*args, **kwargs):
                work = current_host_work()
                self.assertIsNotNone(work)
                self.assertTrue(hub.stop_turn())
                begin(*args, **kwargs)

            cursor = len(schemas)
            with patch.object(chat, '_begin_send', side_effect=stop_after_claim) as stopped:
                deliver(chat, (notice, ids), lambda *_: None)
            stopped.assert_called_once()
            self.assertTrue(schemas[cursor:])
            self.assertTrue(all('shell' not in offered for offered in schemas[cursor:]))
            self.assertFalse(host.claimed_resumes)
            self.assertEqual(chat.send('New owner turn.'), 'I can still chat.')
            self.assertIn('shell', schemas[-1])
            no_approval.assert_not_called()
        finally:
            for cancel in list(host.active.values()):
                cancel.set()
            wait(lambda: not host.active)


class HostImageAndLegacyTidyRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'characters' / 'test').mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona' / 'test.md').write_text('Test persona.', encoding='utf-8')
        (self.root / 'characters' / 'test' / 'character.toml').write_text('''name = "Test"
user_name = "Lan"
provider = "fake"
persona = "persona/test.md"
max_output_tokens = 200
[providers.fake]
model = "fake-vision"
input_modalities = ["text", "image"]
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 32768
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[tools]
enabled = true
host_execution = true
max_steps = 6
tool_groups = ["github", "desktop_control", "memory_admin", "build", "lab", "self", "other"]
''', encoding='utf-8')
        self.cfg = load_character(self.root, 'test')
        self.store = Store(self.root / 'data')
        self.tools = FilesystemTools(self.root, self.cfg, self.store)

    def _make_image(self, path, fmt='PNG', color=(18, 120, 220)):
        from PIL import Image
        img = Image.new('RGB', (16, 12), color)
        path.parent.mkdir(parents=True, exist_ok=True)
        img.save(path, format=fmt)
        return path

    def test_read_image_feeds_real_visual_input_to_next_model_step_without_approval(self):
        external_img = self._make_image(self.root / 'outside' / 'sample.png')
        no_approval = Mock(side_effect=AssertionError('look_pic must not ask for approval'))
        seen_messages = []
        seen_tools = []
        calls_left = [
            ('read_notes', {'image': True, 'path': str(external_img)}),
        ]

        def model(messages, **kwargs):
            seen_messages.append(messages)
            seen_tools.append([item['function']['name'] for item in kwargs.get('tools') or []])
            if calls_left:
                name, args = calls_left.pop(0)
                self.assertIn(name, seen_tools[-1])
                return tool_response([_call(name, args, f'img-{len(seen_tools)}')]), 20, 10, 0
            return _text_message('I see a 16x12 blue PNG image.'), 40, 10, 0

        chat = Chat(self.cfg, self.store, Budget(self.store), model, **file_tool_options(self.tools),
                    approval=no_approval, output=lambda *_: None)
        reply = chat.send(f'Look at {external_img}')
        self.assertIn('blue PNG', reply)
        no_approval.assert_not_called()
        self.assertNotIn('look_pic', seen_tools[0])
        self.assertIn('read_notes', seen_tools[0])
        for retired in ('windows_files', 'desktop_list', 'desktop_find_file', 'desktop_read_text_file',
                        'desktop_read_image', 'desktop_create_file', 'desktop_move_to_trash',
                        'desktop_tidy_apply', 'desktop_tidy_revert'):
            self.assertNotIn(retired, seen_tools[0])
        self.assertEqual(len(seen_messages), 2)
        image_parts = [
            part for msg in seen_messages[1] if msg.get('role') == 'user' and isinstance(msg.get('content'), list)
            for part in msg['content'] if isinstance(part, dict) and part.get('type') == 'image_url'
        ]
        self.assertEqual(len(image_parts), 1, seen_messages[1])
        import base64
        mime, encoded = image_parts[0]['image_url']['url'].split(',', 1)
        self.assertEqual(mime, 'data:image/png;base64')
        self.assertEqual(base64.b64decode(encoded), external_img.read_bytes())

    def test_oversize_image_leaves_a_receipt_that_fits_the_request(self):
        from veil.chat.request_context import TurnContext

        img = self._make_image(self.root / 'picture.png')
        result, state, _ = self.tools.invoke('read_notes', {'image': True, 'path': str(img)}, owner_host_turn=True)
        from veil.chat.turn import TurnState
        ctx = TurnContext('Look at the image.', role='peter', cfg=self.cfg, memory=None, history=[],
                          observed_ratio=None, opening_turn=False, turn=TurnState(), memory_query=None)
        ctx.messages = [{'role': 'user', 'content': 'Look at the image.'}]
        ctx.bind_tool_loop(Mock())
        receipt = 'Image not sent; the model has not seen it.'
        ctx.messages.append({'role': 'tool', 'tool_call_id': 'image-1', 'content': receipt})
        ctx.limit = ctx.request_size([])
        ctx.messages.pop()
        ctx.append_tool_result('image-1', SimpleNamespace(result=result, state=state), 'read_notes', [])

        self.assertEqual(ctx.messages[-1]['content'], receipt)
        self.assertEqual(ctx.pending_image_messages, [])
        self.assertLessEqual(ctx.request_size([]), ctx.limit)

    def test_read_image_supports_jpeg_webp_gif_and_rejects_non_image(self):
        for ext, fmt, mime in (
            ('.jpg', 'JPEG', 'image/jpeg'),
            ('.webp', 'WEBP', 'image/webp'),
            ('.gif', 'GIF', 'image/gif'),
        ):
            img = self._make_image(self.root / 'imgs' / f'pic{ext}', fmt=fmt)
            result, state, _ = self.tools.invoke('read_notes', {'image': True, 'path': str(img)}, owner_host_turn=True)
            self.assertEqual(state, '成功', (ext, result))
            self.assertTrue(getattr(result, 'image_data_uri', '').startswith(f'data:{mime};base64,'))

        bad = self.root / 'imgs' / 'fake.png'
        bad.write_text('not an image', encoding='utf-8')
        _, state, _ = self.tools.invoke('read_notes', {'image': True, 'path': str(bad)}, owner_host_turn=True)
        self.assertEqual(state, '被拒绝')

    @staticmethod
    def write_pdf(pdf, text):
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

        writer = PdfWriter()
        page = writer.add_blank_page(200, 200)
        page[NameObject('/Resources')] = DictionaryObject({
            NameObject('/Font'): DictionaryObject({NameObject('/F1'): DictionaryObject({
                NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'),
                NameObject('/BaseFont'): NameObject('/Helvetica'),
            })}),
        })
        contents = DecodedStreamObject()
        contents.set_data(f'BT /F1 12 Tf 10 100 Td ({text}) Tj ET'.encode())
        page.replace_contents(contents)
        writer.write(pdf)

    def test_host_read_keeps_docx_and_text_pdf_support(self):
        from docx import Document

        outside = self.root / 'documents'
        outside.mkdir()
        docx = outside / 'order.docx'
        word = Document()
        word.add_paragraph('Order details')
        table = word.add_table(rows=1, cols=2)
        table.rows[0].cells[0].text = 'Item'
        table.rows[0].cells[1].text = 'Lantern'
        word.save(docx)

        pdf = outside / 'receipt.pdf'
        self.write_pdf(pdf, 'Paid receipt')

        no_approval = Mock(side_effect=AssertionError('Reading documents must not ask for approval'))
        result, state, _ = self.tools.invoke('read_notes', {'paths': [str(docx), str(pdf)]},
                                             approval=no_approval, owner_host_turn=True)
        self.assertEqual(state, '成功')
        for text in ('Order details', 'Item | Lantern', 'Paid receipt'):
            self.assertIn(text, result)
        no_approval.assert_not_called()

    def test_long_docx_and_pdf_page_without_losing_text(self):
        import re
        from docx import Document

        word = Document()
        word.add_paragraph('\u4e2d' * 6000 + 'END WORD')
        docx = self.root / 'long.docx'
        word.save(docx)

        pdf = self.root / 'long.pdf'
        pdf_text = 'a' * 17000 + 'END PDF'
        self.write_pdf(pdf, pdf_text)

        for path, full_text in ((docx, '\u4e2d' * 6000 + 'END WORD'), (pdf, pdf_text)):
            received = ''
            for _ in range(5):
                piece, state, _ = self.tools.invoke(
                    'read_notes', {'path': str(path), 'offset': len(received), 'tail': 1},
                    owner_host_turn=True)
                self.assertEqual(state, '成功', piece)
                match = re.search(r'\n\[[^\n]+offset=(\d+)\]$', piece)
                received += piece[:match.start()] if match else piece
                if not match:
                    break
                self.assertEqual(int(match[1]), len(received))
            self.assertEqual(received, full_text)

    def test_restore_legacy_tidy_script_recovers_moved_trashed_wal_and_respects_conflicts(self):
        from scripts import restore_legacy_tidy as recovery

        folder = self.root / 'legacy-desktop'
        data = self.root / 'data' / 'peter'
        runs = data / 'desktop_tidy_runs.jsonl'
        tidy_id = 'tidy-20261214-120000-abcdef'
        trash = data / 'desktop_tidy_trash' / tidy_id
        cases = [
            ('report.txt', 'Docs/report.txt', 'report content'),
            ('old.txt', 'trash/old.txt', 'old trash content'),
            ('pic.txt', 'Images/pic.txt', 'wal moved content'),
            ('conflict.txt', 'Docs/conflict.txt', 'original moved away'),
        ]
        planned = []
        for source, destination, text in cases:
            is_trash = destination.startswith('trash/')
            target = trash / source if is_trash else folder / destination
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding='utf-8')
            planned.append(dict(source=source, destination=destination,
                                action='trash' if is_trash else 'move', trash_path=str(target) if is_trash else '',
                                fingerprint=recovery._fingerprint(target)))
        conflict = folder / 'conflict.txt'
        conflict.write_text('new file at original path', encoding='utf-8')
        runs.write_text(json.dumps({
            'tidy_id': tidy_id, 'status': 'doing', 'time': '2026-12-14T12:00:00+08:00',
            'folder': 'desktop', 'folder_root': str(folder), 'trash_base': str(trash),
            'summary': 'legacy desktop tidy', 'icon_snapshot_id': 'before-tidy-layout',
            'planned_moves': planned, 'skipped': [], 'revert': None,
            'moved': [{**entry, 'restored': False} for entry in planned if entry['source'] != 'pic.txt'],
        }) + '\n', encoding='utf-8')

        dry = recovery.restore_run(runs, tidy_id=tidy_id, apply=False)
        self.assertTrue(dry['partial'])
        self.assertEqual(len(dry['restored']), 3, dry)
        self.assertEqual(len(dry['conflicts']), 1)
        self.assertFalse((folder / 'report.txt').exists())

        applied = recovery.restore_run(runs, tidy_id=tidy_id, apply=True)
        self.assertTrue(applied['partial'])
        for source, _, text in cases[:3]:
            self.assertEqual((folder / source).read_text(encoding='utf-8'), text)
        self.assertEqual(conflict.read_text(encoding='utf-8'), 'new file at original path')
        self.assertEqual((folder / 'Docs/conflict.txt').read_text(encoding='utf-8'), 'original moved away')
        self.assertEqual(recovery.load_runs(runs)[0]['status'], 'reverted_partial')
        self.assertNotIn('desktop_icon_snapshot_to_restore', applied)

        conflict.unlink()
        completed = recovery.restore_run(runs, tidy_id=tidy_id, apply=True)
        self.assertTrue(completed['ok'], completed)
        self.assertEqual(completed['desktop_icon_snapshot_to_restore'], 'before-tidy-layout')

    def test_legacy_restore_leaves_a_target_with_a_changed_parent_alone(self):
        from scripts import restore_legacy_tidy as recovery
        import subprocess

        original = self.root / 'original'
        original.mkdir()
        alternate = self.root / 'alternate'
        alternate.mkdir()
        file = alternate / 'note.txt'
        file.write_text('leave in place', encoding='utf-8')
        junction = original / 'moved'
        if os.name == 'nt':
            subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(junction), str(alternate)],
                           check=True, capture_output=True)
        else:
            junction.symlink_to(alternate, target_is_directory=True)
        runs = self.root / 'desktop_tidy_runs.jsonl'
        record = {'tidy_id': 'tidy-test', 'folder_root': str(original), 'status': 'complete',
                  'moved': [{'source': 'note.txt', 'destination': 'moved/note.txt',
                             'fingerprint': recovery._fingerprint(file)}]}
        runs.write_text(json.dumps(record) + '\n', encoding='utf-8')

        result = recovery.restore_run(runs, tidy_id='tidy-test', apply=True)
        self.assertFalse(result['ok'])
        self.assertIn('junction', result['conflicts'][0]['reason'])
        self.assertEqual(file.read_text(encoding='utf-8'), 'leave in place')
        self.assertFalse((original / 'note.txt').exists())


    def test_legacy_tidy_restore_reverse_chain_and_posix_retry(self):
        import os
        from scripts import restore_legacy_tidy as recovery

        chain = self.root / 'chain'
        chain.mkdir()
        a, b, c = (chain / name for name in ('A.txt', 'B.txt', 'C.txt'))
        a.write_text('First', encoding='utf-8')
        b.write_text('Second', encoding='utf-8')
        first = {'source': b.name, 'destination': c.name, 'fingerprint': recovery._fingerprint(b)}
        b.rename(c)
        second = {'source': a.name, 'destination': b.name, 'fingerprint': recovery._fingerprint(a)}
        a.rename(b)
        runs = self.root / 'chain_runs.jsonl'
        recovery.save_runs(runs, [{'tidy_id': 'tidy-chain', 'folder_root': str(chain),
                                   'status': 'complete', 'moved': [first, second]}])
        log_before = runs.read_bytes()
        preview = recovery.restore_run(runs)
        self.assertTrue(preview['ok'], preview)
        self.assertFalse(a.exists())
        self.assertEqual(runs.read_bytes(), log_before)
        applied = recovery.restore_run(runs, apply=True)
        self.assertTrue(applied['ok'], applied)
        self.assertEqual((a.read_text(encoding='utf-8'), b.read_text(encoding='utf-8')), ('First', 'Second'))
        self.assertFalse(c.exists())

        retry_dir = self.root / 'retry'
        retry_dir.mkdir()
        orig, moved = retry_dir / 'original.txt', retry_dir / 'moved.txt'
        orig.write_text('Keep this', encoding='utf-8')
        entry = {'source': orig.name, 'destination': moved.name, 'fingerprint': recovery._fingerprint(orig)}
        orig.rename(moved)
        retry_runs = self.root / 'retry_runs.jsonl'
        recovery.save_runs(retry_runs, [{'tidy_id': 'tidy-retry', 'folder_root': str(retry_dir),
                                         'status': 'complete', 'moved': [entry]}])
        posix = Mock(wraps=os, name='posix_module')
        posix.name = 'posix'
        with patch.object(recovery, 'os', posix):
            with patch.object(Path, 'unlink', side_effect=PermissionError('source is not writable')):
                self.assertFalse(recovery.restore_run(retry_runs, apply=True)['ok'])
            self.assertTrue(orig.samefile(moved))
            self.assertTrue(recovery.restore_run(retry_runs)['ok'])
            self.assertTrue(recovery.restore_run(retry_runs, apply=True)['ok'])
        self.assertEqual(orig.read_text(encoding='utf-8'), 'Keep this')
        self.assertFalse(moved.exists())


if __name__ == '__main__':
    unittest.main()
