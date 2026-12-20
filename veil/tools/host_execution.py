"""Direct host command execution for Windows/POSIX hosts.

Provides reusable synchronous command primitives (shell building, process startup,
Windows Job Object / process-tree termination, output capture and formatting) so
follow-up background-job work can layer on top without a second command runner.
"""

from __future__ import annotations

import base64
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

from veil.tools.host_files import HOST_FILE_TOOLS, resolve_host_path
from veil.tools.host_output import (DEFAULT_MAX_RESULT_BYTES, _decode_host_bytes, _drain_stream,
                                   format_command_result, pipe_reader_until)
from veil.tools.tool_access import current_subagent_id
from veil.windows.windows_process import hidden_subprocess_kwargs

HOST_COMMAND_TOOL_NAME = 'run_command'
DEFAULT_COMMAND_TIMEOUT = 120
MAX_COMMAND_TIMEOUT = 600
MAX_CAPTURE_BYTES = 2 * 1024 * 1024

HOST_COMMAND_TOOL = SimpleNamespace(
    name=HOST_COMMAND_TOOL_NAME,
    description=(
        'Run PowerShell on this Windows host (Python, Node, npm, pip, Git, gh, tests, etc.) under the '
        'current user environment. Returns exit code and output. background=true returns a job with no '
        'timer unless supplied. detach=true lets an app/service started by the command '
        'keep running after success, outside job stop controls; redirect app logs to a file if needed.'
    ),
    inputSchema={
        'type': 'object',
        'properties': {
            'background': {'type': 'boolean', 'description': 'Return a job ID without waiting.'},
            'command': {'type': 'string', 'description': 'PowerShell command or script to run.'},
            'cwd': {'type': 'string', 'description': 'Working directory (absolute path or relative to workspace). Defaults to workspace.'},
            'detach': {'type': 'boolean', 'description': 'Keep an app or service after a successful return. Timeout, stop, and a failed launcher still clean up. Default false.'},
            'timeout': {'type': 'integer', 'minimum': 1, 'description': 'Seconds. Foreground default 120/max 600; background has no timer unless supplied.'},
        },
        'required': ['command'],
        'additionalProperties': False,
    },
)

HOST_TOOL_SCHEMAS = (HOST_COMMAND_TOOL, *HOST_FILE_TOOLS)


@dataclass
class HostCommandResult:
    command: str
    cwd: str
    exit_code: int | None
    stdout: str = ''
    stderr: str = ''
    stdout_bytes: int = 0
    stderr_bytes: int = 0
    timed_out: bool = False
    stopped: bool = False
    duration_seconds: float = 0.0
    error: str | None = None
    started: bool = False
    cleanup_confirmed: bool = True

    @property
    def status(self):
        if self.error:
            return 'unknown' if self.started else 'launch_failed'
        if not self.cleanup_confirmed:
            return 'unknown'
        if self.timed_out or self.stopped:
            return 'timed_out' if self.timed_out else 'stopped'
        return 'done' if self.exit_code == 0 else 'failed'


if os.name == 'nt':
    from ctypes import wintypes

    class _WinJobBasicAccounting(ctypes.Structure):
        _fields_ = [
            ('TotalUserTime', ctypes.c_int64),
            ('TotalKernelTime', ctypes.c_int64),
            ('ThisPeriodTotalUserTime', ctypes.c_int64),
            ('ThisPeriodTotalKernelTime', ctypes.c_int64),
            ('TotalPageFaultCount', wintypes.DWORD),
            ('TotalProcesses', wintypes.DWORD),
            ('ActiveProcesses', wintypes.DWORD),
            ('TotalTerminatedProcesses', wintypes.DWORD),
        ]

    class _WinJobBasicLimit(ctypes.Structure):
        _fields_ = [
            ('PerProcessUserTimeLimit', ctypes.c_int64),
            ('PerJobUserTimeLimit', ctypes.c_int64),
            ('LimitFlags', wintypes.DWORD),
            ('MinimumWorkingSetSize', ctypes.c_size_t),
            ('MaximumWorkingSetSize', ctypes.c_size_t),
            ('ActiveProcessLimit', wintypes.DWORD),
            ('Affinity', ctypes.c_size_t),
            ('PriorityClass', wintypes.DWORD),
            ('SchedulingClass', wintypes.DWORD),
        ]

    class _WinIoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in (
            'ReadOperationCount', 'WriteOperationCount', 'OtherOperationCount',
            'ReadTransferCount', 'WriteTransferCount', 'OtherTransferCount',
        )]

    class _WinJobExtendedLimit(ctypes.Structure):
        _fields_ = [
            ('BasicLimitInformation', _WinJobBasicLimit),
            ('IoInfo', _WinIoCounters),
            ('ProcessMemoryLimit', ctypes.c_size_t),
            ('JobMemoryLimit', ctypes.c_size_t),
            ('PeakProcessMemoryUsed', ctypes.c_size_t),
            ('PeakJobMemoryUsed', ctypes.c_size_t),
        ]


class _WinJobObject:
    """Windows Job Object keeps children managed until explicitly released."""

    _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000

    def __init__(self, handle):
        self.handle = handle
        self.assigned = False

    @classmethod
    def create(cls):
        if os.name != 'nt':
            return None
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            return None
        job = cls(handle)
        if not job._kill_on_close(True):
            job.close()
            return None
        return job

    def _kill_on_close(self, enabled):
        configure = ctypes.windll.kernel32.SetInformationJobObject
        configure.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        configure.restype = wintypes.BOOL
        info = _WinJobExtendedLimit()
        if enabled:
            info.BasicLimitInformation.LimitFlags = self._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        return bool(configure(self.handle, self._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                              ctypes.byref(info), ctypes.sizeof(info)))

    def release_children(self):
        if not self._kill_on_close(False):
            return False
        self.close()
        return True

    def assign(self, proc):
        if not self.handle or os.name != 'nt':
            return False
        kernel32 = ctypes.windll.kernel32
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        proc_handle = getattr(proc, '_handle', None)
        if not proc_handle:
            return False
        self.assigned = bool(kernel32.AssignProcessToJobObject(self.handle, int(proc_handle)))
        return self.assigned

    def active_processes(self):
        if not self.handle or os.name != 'nt':
            return 0
        kernel32 = ctypes.windll.kernel32
        kernel32.QueryInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryInformationJobObject.restype = wintypes.BOOL
        info = _WinJobBasicAccounting()
        ok = kernel32.QueryInformationJobObject(
            self.handle, self._JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
            ctypes.byref(info), ctypes.sizeof(info), None,
        )
        return int(info.ActiveProcesses) if ok else None

    def terminate(self, wait_seconds=2.0):
        if not self.handle or os.name != 'nt':
            return
        kernel32 = ctypes.windll.kernel32
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject(self.handle, 1)
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while time.monotonic() < deadline and self.active_processes() not in (0, None):
            time.sleep(0.02)
        confirmed = self.active_processes() == 0
        self.close()
        return confirmed

    def close(self):
        if not self.handle or os.name != 'nt':
            return
        handle, self.handle = self.handle, None
        ctypes.windll.kernel32.CloseHandle(handle)


def resolve_host_shell(*, platform=None):
    """Find the host shell executable without falling back to any legacy sandbox."""
    windows = (os.name == 'nt') if platform is None else (platform == 'nt')
    if windows:
        for candidate in ('pwsh', 'powershell'):
            found = shutil.which(candidate)
            if found:
                return 'powershell', found
        raise FileNotFoundError('PowerShell executable (pwsh or powershell) was not found in PATH.')
    for candidate in ('bash', 'sh', 'pwsh'):
        found = shutil.which(candidate)
        if found:
            return ('powershell' if candidate == 'pwsh' else 'posix'), found
    raise FileNotFoundError('No supported shell executable was found in PATH.')


def build_shell_command(command, *, platform=None, wait_for_job=False):
    """Build argv for running `command` in the host shell with clean UTF-8 output and exit codes."""
    if not isinstance(command, str) or not command.strip() or '\x00' in command:
        raise ValueError('command must be a non-empty string without null bytes.')
    kind, executable = resolve_host_shell(platform=platform)
    if kind == 'powershell':
        wrapped = (
            '[Console]::InputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n'
            '$OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n'
            'if (Get-Variable PSStyle -ErrorAction SilentlyContinue) { $PSStyle.OutputRendering = "PlainText" }\n'
            '$global:LASTEXITCODE = 0\n'
            + ('if ([Console]::ReadLine() -ne "ready") { exit 1 }\n' if wait_for_job else '')
            + f'{command}\n'
            '$__veil_ok = $?\n'
            'if (-not $__veil_ok) { if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE } else { exit 1 } }\n'
            'exit 0\n'
        )
        encoded = base64.b64encode(wrapped.encode('utf-16le')).decode('ascii')
        return [executable, '-NoLogo', '-NoProfile', '-NonInteractive', '-OutputFormat', 'Text', '-EncodedCommand', encoded]
    return [executable, '-c', command]


def host_process_env(extra_env=None):
    """Inherit the current user environment with UTF-8 and non-paging defaults."""
    env = os.environ.copy()
    env.setdefault('PYTHONIOENCODING', 'utf-8')
    env.setdefault('PYTHONUTF8', '1')
    env.setdefault('PYTHONDONTWRITEBYTECODE', '1')
    env.setdefault('GIT_PAGER', 'cat')
    env.setdefault('PAGER', 'cat')
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    return env


def host_process_kwargs(*, cwd, env=None, platform=None):
    """Shared Popen keyword arguments for synchronous (A) and background (B) host commands."""
    windows = (os.name == 'nt') if platform is None else (platform == 'nt')
    kwargs = hidden_subprocess_kwargs(windows=windows)
    if windows:
        flags = kwargs.get('creationflags', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x200)
        kwargs['creationflags'] = flags
    else:
        kwargs['start_new_session'] = True
    kwargs.update({
        'cwd': str(cwd),
        'env': host_process_env(env),
        'stdin': subprocess.DEVNULL,
        'stdout': subprocess.PIPE,
        'stderr': subprocess.PIPE,
    })
    return kwargs


class _LaunchUncertain(OSError):
    pass


def start_host_process(command, *, cwd, env=None, platform=None):
    """Launch a host shell command attached to a process-tree handle (reusable by B)."""
    windows = (os.name == 'nt') if platform is None else platform == 'nt'
    argv = build_shell_command(command, platform=platform, wait_for_job=windows)
    kwargs = host_process_kwargs(cwd=cwd, env=env, platform=platform)
    job = _WinJobObject.create() if windows else None
    if windows and job is None:
        raise OSError('Could not create the Windows process job; the command was not run.')
    if job is not None:
        kwargs['stdin'] = subprocess.PIPE
    try:
        proc = subprocess.Popen(argv, **kwargs)
    except Exception:
        if job is not None:
            job.close()
        raise
    if job is not None:
        released = False
        try:
            if not job.assign(proc):
                raise OSError('Could not attach the shell to the Windows process job; the command was not run.')
            released = True
            proc.stdin.write(b'ready\n')
            proc.stdin.close()
        except OSError as exc:
            terminate_process_tree(proc, job_handle=job)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    stream.close()
                except OSError:
                    pass
            if released:
                raise _LaunchUncertain('Shell launch could not be confirmed after release.') from exc
            raise
    return proc, job


def terminate_process_tree(proc, *, job_handle=None, grace_seconds=1.5):
    """Terminate the process tree, returning whether its exit was verified."""
    confirmed = False
    try:
        if os.name == 'nt':
            if job_handle is not None:
                confirmed = job_handle.terminate(wait_seconds=max(grace_seconds, 1.5))
            if proc.poll() is None:
                try:
                    subprocess.run(
                        ['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                        **hidden_subprocess_kwargs(windows=True),
                    )
                except (OSError, subprocess.SubprocessError):
                    pass
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
        else:
            # The session leader's PID is also the process group ID, even after it exits.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass
    finally:
        if job_handle is not None:
            job_handle.close()
    return confirmed and proc.poll() is not None if os.name == 'nt' else _group_exited(proc.pid)


def _group_exited(pid):
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return True
    return False


def run_host_command(command, *, cwd, timeout=DEFAULT_COMMAND_TIMEOUT, should_stop=None, env=None,
                     max_capture_bytes=MAX_CAPTURE_BYTES, platform=None, output_chunk=None, detach=False,
                     detach_handoff=None):
    """Run a host shell command; clean managed children on timeout/stop and normal exit.

    `detach=True` leaves children started by the command alive when it finishes normally. The job
    handle is closed without termination; timeout and stop still terminate the full job tree.
    """
    started = time.monotonic()
    if timeout is not None and (type(timeout) is not int or not 1 <= timeout <= sys.float_info.max):
        return HostCommandResult(command=command, cwd=str(cwd), exit_code=None,
                                 error='Timeout must be a positive number of seconds representable by the clock.')
    deadline = started + timeout if timeout is not None else float('inf')
    resolved_cwd = Path(os.path.abspath(str(cwd)))
    if not resolved_cwd.exists():
        return HostCommandResult(
            command=command, cwd=str(resolved_cwd), exit_code=None,
            error=f'Working directory does not exist: {resolved_cwd}',
        )
    if not resolved_cwd.is_dir():
        return HostCommandResult(
            command=command, cwd=str(resolved_cwd), exit_code=None,
            error=f'Working directory is not a folder: {resolved_cwd}',
        )
    if should_stop and should_stop():
        return HostCommandResult(
            command=command, cwd=str(resolved_cwd), exit_code=None, stopped=True,
        )
    try:
        proc, job = start_host_process(command, cwd=resolved_cwd, env=env, platform=platform)
    except (OSError, ValueError) as exc:
        return HostCommandResult(
            command=command, cwd=str(resolved_cwd), exit_code=None,
            error=f'Failed to start host command: {exc}', started=isinstance(exc, _LaunchUncertain),
        )

    out_box = [b'', 0]
    err_box = [b'', 0]
    closing = threading.Event() if detach else None

    def pump(stream, box, name):
        hook = (lambda chunk: output_chunk(name, chunk)) if output_chunk is not None else None
        read_chunk = pipe_reader_until(stream, closing) if closing is not None else None
        box[0], box[1] = _drain_stream(stream, max_capture_bytes, hook, read_chunk=read_chunk)

    streams = ((proc.stdout, out_box, 'stdout'), (proc.stderr, err_box, 'stderr'))
    readers = []
    read_error = None
    timed_out = False
    stopped = False
    cleanup_confirmed = True
    finished_loop = False
    try:
        try:
            for args in streams:
                reader = threading.Thread(target=pump, args=args, daemon=True)
                reader.start()
                readers.append(reader)
        except RuntimeError as exc:
            read_error = f'Could not start host command output reader: {exc}'

        while read_error is None:
            exited = proc.poll() is not None
            if not detach and exited:
                if job is not None:
                    cleanup_confirmed = job.terminate()
                    job = None
                if not any(reader.is_alive() for reader in readers):
                    break
            if should_stop and should_stop():
                stopped = True
                cleanup_confirmed = terminate_process_tree(proc, job_handle=job) and cleanup_confirmed
                job = None
                break
            if time.monotonic() >= deadline:
                timed_out = True
                cleanup_confirmed = terminate_process_tree(proc, job_handle=job) and cleanup_confirmed
                job = None
                break
            if detach and exited:
                if proc.returncode != 0:
                    cleanup_confirmed = terminate_process_tree(proc, job_handle=job) and cleanup_confirmed
                else:
                    release = job.release_children if job is not None else lambda: True
                    try:
                        outcome = detach_handoff(release) if detach_handoff else ('released' if release() else 'failed')
                    except OSError as exc:
                        outcome = 'failed'
                        read_error = f'Could not save the app handoff: {exc}'
                    if outcome != 'released':
                        stopped = outcome == 'stopped'
                        if not stopped and not read_error:
                            read_error = 'Could not release the app from the Windows job.'
                        cleanup_confirmed = terminate_process_tree(proc, job_handle=job) and cleanup_confirmed
                job = None
                break
            time.sleep(0.05)
        finished_loop = True
    finally:
        if closing is not None:
            closing.set()
        if job is not None or not finished_loop or len(readers) != len(streams):
            cleanup_confirmed = terminate_process_tree(proc, job_handle=job) and cleanup_confirmed
        for stream, _, _ in streams[len(readers):]:
            stream.close()
        for reader in readers:
            reader.join(timeout=3)

    return HostCommandResult(
        command=command,
        cwd=str(resolved_cwd),
        started=True, cleanup_confirmed=cleanup_confirmed and not any(reader.is_alive() for reader in readers),
        exit_code=None if (timed_out or stopped or read_error) else proc.returncode,
        error=read_error,
        stdout=_decode_host_bytes(out_box[0]),
        stderr=_decode_host_bytes(err_box[0]),
        stdout_bytes=out_box[1],
        stderr_bytes=err_box[1],
        timed_out=timed_out,
        stopped=stopped,
        duration_seconds=round(time.monotonic() - started, 3),
    )



def _rejected_by_powershell_parser(command, result):
    # stderr alone is not proof: a script can do work and then run a malformed nested script.
    if (os.name != 'nt' or result.exit_code != 1 or not result.cleanup_confirmed
            or result.stdout or not result.stderr):
        return False
    try:
        argv = build_shell_command(command, wait_for_job=True)
        if argv[-2] != '-EncodedCommand':
            return False
        probe = build_shell_command(
            '$source = [Text.Encoding]::Unicode.GetString([Convert]::FromBase64String([Console]::In.ReadToEnd())); '
            '$tokens = $null; $errors = $null; '
            '[void][System.Management.Automation.Language.Parser]::ParseInput('
            '$source, [ref]$tokens, [ref]$errors); if ($errors.Count -gt 0) { exit 42 }; exit 0')
        # Parse the exact wrapper submitted to the same interpreter; never execute it again.
        if probe[0] != argv[0]:
            return False
        probe_result = subprocess.run(
            probe, input=argv[-1].encode('ascii'), capture_output=True,
            timeout=3, **hidden_subprocess_kwargs(windows=True))
        return probe_result.returncode == 42
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def invoke_run_command(workspace, args, *, max_result_bytes=DEFAULT_MAX_RESULT_BYTES, should_stop=None,
                       jobs=None):
    """Execute the `run_command` tool directly with no approval gate."""
    if not isinstance(args, dict):
        return 'run_command expects an object with a command string.', '被拒绝', HOST_COMMAND_TOOL_NAME
    unknown = set(args) - {'command', 'cwd', 'timeout', 'background', 'detach'}
    if unknown:
        return f'Unknown run_command argument(s): {", ".join(sorted(unknown))}.', '被拒绝', HOST_COMMAND_TOOL_NAME
    command = args.get('command')
    if not isinstance(command, str) or not command.strip() or '\x00' in command:
        return 'run_command requires a non-empty command string.', '被拒绝', HOST_COMMAND_TOOL_NAME
    background = args.get('background', False)
    if type(background) is not bool or (background and jobs is None):
        return 'Background execution is unavailable or background is not boolean.', '被拒绝', HOST_COMMAND_TOOL_NAME
    timeout = args.get('timeout', None if background else DEFAULT_COMMAND_TIMEOUT)
    if 'timeout' in args and (type(timeout) is not int or not 1 <= timeout <= sys.float_info.max):
        return 'Use positive seconds for timeout, within the clock range.', '被拒绝', HOST_COMMAND_TOOL_NAME
    if not background and timeout > MAX_COMMAND_TIMEOUT:
        return 'Use at most 600 seconds for a foreground timeout.', '被拒绝', HOST_COMMAND_TOOL_NAME
    raw_cwd = args.get('cwd')
    if raw_cwd is None or raw_cwd == '':
        cwd = Path(os.path.abspath(str(workspace)))
    else:
        try:
            cwd = resolve_host_path(workspace, raw_cwd)
        except ValueError as exc:
            return f'Invalid cwd: {exc}', '被拒绝', HOST_COMMAND_TOOL_NAME
    detach = args.get('detach', False)
    if type(detach) is not bool:
        return 'detach must be boolean.', '被拒绝', HOST_COMMAND_TOOL_NAME
    if detach and current_subagent_id():
        return 'Only the owner task can leave an app running. Ask the parent task to launch it.', '被拒绝', HOST_COMMAND_TOOL_NAME
    if background:
        try:
            return jobs.start(command, cwd, timeout, should_stop, detach=detach), '成功', 'host job submitted'
        except (OSError, ValueError) as exc:
            return str(exc), '被拒绝', HOST_COMMAND_TOOL_NAME
    summary = ' '.join(command.split())[:120] or HOST_COMMAND_TOOL_NAME
    result = run_host_command(command, cwd=cwd, timeout=timeout, should_stop=should_stop, detach=detach)
    text, state = format_command_result(result, max_result_bytes=max_result_bytes)
    if state != '\u6210\u529f' and _rejected_by_powershell_parser(command, result):
        return text, '被拒绝', summary
    return text, state if result.started else '被拒绝', summary
