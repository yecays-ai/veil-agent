"""Direct host command execution and real-path file tools for Windows/POSIX hosts.

Provides reusable synchronous command primitives (shell building, process startup,
Windows Job Object / process-tree termination, output capture and formatting) so
follow-up background-job work can layer on top without a second command runner.
"""

from __future__ import annotations

import base64
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import threading
import time
from types import SimpleNamespace
import uuid

from veil.windows.windows_process import hidden_subprocess_kwargs

HOST_COMMAND_TOOL_NAME = 'run_command'
DEFAULT_COMMAND_TIMEOUT = 120
MAX_COMMAND_TIMEOUT = 600
MAX_CAPTURE_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_RESULT_BYTES = 8192
MAX_TREE_ENTRIES = 1000
MAX_SEARCH_RESULTS = 500

HOST_FILE_TOOL_NAMES = frozenset({
    'list_directory',
    'list_directory_with_sizes',
    'directory_tree',
    'search_files',
    'get_file_info',
    'read_text_file',
    'read_multiple_files',
    'write_file',
    'append_file',
    'edit_file',
    'delete_file',
    'create_directory',
})

HOST_COMMAND_TOOL = SimpleNamespace(
    name=HOST_COMMAND_TOOL_NAME,
    description=(
        'Run a PowerShell command directly on this Windows host (Python, Node, npm, pip, '
        'Git, gh, tests, etc.) under the current user environment. Supports working directory '
        'and timeout; returns cwd, exit code, stdout and stderr.'
    ),
    inputSchema={
        'type': 'object',
        'properties': {
            'command': {'type': 'string', 'description': 'PowerShell command or script to run.'},
            'cwd': {'type': 'string', 'description': 'Working directory (absolute path or relative to workspace). Defaults to workspace.'},
            'timeout': {'type': 'integer', 'minimum': 1, 'maximum': MAX_COMMAND_TIMEOUT, 'description': 'Timeout in seconds (default 120, max 600).'},
        },
        'required': ['command'],
        'additionalProperties': False,
    },
)

HOST_FILE_TOOLS = (
    SimpleNamespace(
        name='list_directory',
        description='List a folder at any host path (absolute path or relative to workspace); entries show [DIR] or [FILE].',
        inputSchema={
            'type': 'object',
            'properties': {'path': {'type': 'string', 'description': 'Folder path (defaults to workspace).'}},
            'additionalProperties': False,
        },
    ),
    SimpleNamespace(
        name='list_directory_with_sizes',
        description='List a folder at any host path with byte sizes; sort by name or size.',
        inputSchema={
            'type': 'object',
            'properties': {
                'path': {'type': 'string'},
                'sortBy': {'type': 'string', 'enum': ['name', 'size']},
            },
            'additionalProperties': False,
        },
    ),
    SimpleNamespace(
        name='directory_tree',
        description='Show a folder and its contents as a tree at any host path.',
        inputSchema={
            'type': 'object',
            'properties': {
                'path': {'type': 'string'},
                'excludePatterns': {'type': 'array', 'items': {'type': 'string'}},
            },
            'additionalProperties': False,
        },
    ),
    SimpleNamespace(
        name='search_files',
        description='Find files and folders under any host folder by glob pattern, e.g. "*.py" or "**/*.md".',
        inputSchema={
            'type': 'object',
            'properties': {
                'path': {'type': 'string', 'description': 'Root folder to search (defaults to workspace).'},
                'pattern': {'type': 'string', 'description': 'Glob pattern to match file names or relative paths.'},
                'excludePatterns': {'type': 'array', 'items': {'type': 'string'}},
            },
            'required': ['pattern'],
            'additionalProperties': False,
        },
    ),
    SimpleNamespace(
        name='get_file_info',
        description="Show a file or folder's size, timestamps and type at any host path without reading it.",
        inputSchema={
            'type': 'object',
            'properties': {'path': {'type': 'string'}},
            'required': ['path'],
            'additionalProperties': False,
        },
    ),
    SimpleNamespace(
        name='read_text_file',
        description='Read a UTF-8 text file at any host path (absolute or relative to workspace); head/tail return first/last N lines.',
        inputSchema={
            'type': 'object',
            'properties': {
                'path': {'type': 'string'},
                'head': {'type': 'integer', 'minimum': 1},
                'tail': {'type': 'integer', 'minimum': 1},
            },
            'additionalProperties': False,
        },
    ),
    SimpleNamespace(
        name='read_multiple_files',
        description='Read several UTF-8 text files at once from any host path; one failure does not stop the rest.',
        inputSchema={
            'type': 'object',
            'properties': {'paths': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1}},
            'required': ['paths'],
            'additionalProperties': False,
        },
    ),
    SimpleNamespace(
        name='write_file',
        description='Create or overwrite a UTF-8 text file at any host path (absolute or relative to workspace). Missing parent folders are created automatically. Runs directly.',
        inputSchema={
            'type': 'object',
            'properties': {
                'path': {'type': 'string'},
                'content': {'type': 'string'},
            },
            'required': ['path', 'content'],
            'additionalProperties': False,
        },
    ),
    SimpleNamespace(
        name='append_file',
        description='Append UTF-8 text to an existing file at any host path without altering existing bytes. Runs directly.',
        inputSchema={
            'type': 'object',
            'properties': {
                'path': {'type': 'string'},
                'content': {'type': 'string'},
            },
            'required': ['path', 'content'],
            'additionalProperties': False,
        },
    ),
    SimpleNamespace(
        name='edit_file',
        description='Edit a UTF-8 text file in place at any host path: edits is [{oldText, newText}]. Runs directly; dryRun: true previews changes.',
        inputSchema={
            'type': 'object',
            'properties': {
                'path': {'type': 'string'},
                'edits': {
                    'type': 'array',
                    'items': {
                        'type': 'object',
                        'properties': {
                            'oldText': {'type': 'string', 'description': 'Exact text to find; must appear once.'},
                            'newText': {'type': 'string'},
                        },
                        'required': ['oldText', 'newText'],
                        'additionalProperties': False,
                    },
                    'minItems': 1,
                },
                'dryRun': {'type': 'boolean'},
            },
            'required': ['path', 'edits'],
            'additionalProperties': False,
        },
    ),
    SimpleNamespace(
        name='delete_file',
        description='Delete a file at any host path (absolute or relative to workspace). Runs directly.',
        inputSchema={
            'type': 'object',
            'properties': {'path': {'type': 'string'}},
            'required': ['path'],
            'additionalProperties': False,
        },
    ),
    SimpleNamespace(
        name='create_directory',
        description='Create a folder (and missing parent folders) at any host path. Runs directly.',
        inputSchema={
            'type': 'object',
            'properties': {'path': {'type': 'string'}},
            'required': ['path'],
            'additionalProperties': False,
        },
    ),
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
    """Windows Job Object that guarantees killing the entire child process tree."""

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
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            return None
        info = _WinJobExtendedLimit()
        info.BasicLimitInformation.LimitFlags = cls._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            handle, cls._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info), ctypes.sizeof(info),
        )
        if not ok:
            kernel32.CloseHandle(handle)
            return None
        return cls(handle)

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
        return int(info.ActiveProcesses) if ok else 0

    def terminate(self, wait_seconds=2.0):
        if not self.handle or os.name != 'nt':
            return
        kernel32 = ctypes.windll.kernel32
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject(self.handle, 1)
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while time.monotonic() < deadline and self.active_processes() > 0:
            time.sleep(0.02)
        self.close()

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
    """Kill the process and all descendant processes before returning."""
    try:
        if os.name == 'nt':
            if job_handle is not None:
                job_handle.terminate(wait_seconds=max(grace_seconds, 1.5))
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


def _drain_stream(stream, cap_bytes):
    """Read stream to EOF keeping head+tail within cap_bytes; return (bytes_kept, total_bytes)."""
    head_limit = max(1024, cap_bytes // 2)
    tail_limit = max(1024, cap_bytes - head_limit)
    head = bytearray()
    tail = bytearray()
    total = 0
    truncated = False
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            total += len(chunk)
            if not truncated:
                if len(head) + len(chunk) <= cap_bytes:
                    head.extend(chunk)
                else:
                    combined = bytes(head) + chunk
                    head = bytearray(combined[:head_limit])
                    tail = bytearray(combined[-tail_limit:])
                    truncated = True
            else:
                tail.extend(chunk)
                if len(tail) > tail_limit:
                    del tail[:len(tail) - tail_limit]
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass
    if not truncated:
        return bytes(head), total
    marker = f'\n...[output truncated in capture, total {total} bytes]...\n'.encode('utf-8')
    return bytes(head) + marker + bytes(tail), total


def _decode_host_bytes(raw):
    if not raw:
        return ''
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        for encoding in ('gbk', 'cp1252'):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
        return raw.decode('utf-8', errors='replace')


def run_host_command(command, *, cwd, timeout=DEFAULT_COMMAND_TIMEOUT, should_stop=None, env=None,
                     max_capture_bytes=MAX_CAPTURE_BYTES, platform=None):
    """Run a host shell command synchronously and clean up its full process tree on timeout or stop."""
    started = time.monotonic()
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

    def pump(stream, box):
        box[0], box[1] = _drain_stream(stream, max_capture_bytes)

    t_out = threading.Thread(target=pump, args=(proc.stdout, out_box), daemon=True)
    t_err = threading.Thread(target=pump, args=(proc.stderr, err_box), daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    stopped = False
    deadline = started + max(0.1, float(timeout))
    try:
        while True:
            exited = proc.poll() is not None
            if exited and job is not None:
                job.close()
                job = None
            if exited and not (t_out.is_alive() or t_err.is_alive()):
                break
            if should_stop and should_stop():
                stopped = True
                terminate_process_tree(proc, job_handle=job)
                job = None
                break
            if time.monotonic() >= deadline:
                timed_out = True
                terminate_process_tree(proc, job_handle=job)
                job = None
                break
            time.sleep(0.05)
    finally:
        if job is not None:
            terminate_process_tree(proc, job_handle=job)
        t_out.join(timeout=3)
        t_err.join(timeout=3)

    return HostCommandResult(
        command=command,
        cwd=str(resolved_cwd),
        started=True,
        exit_code=None if (timed_out or stopped) else proc.returncode,
        stdout=_decode_host_bytes(out_box[0]),
        stderr=_decode_host_bytes(err_box[0]),
        stdout_bytes=out_box[1],
        stderr_bytes=err_box[1],
        timed_out=timed_out,
        stopped=stopped,
        duration_seconds=round(time.monotonic() - started, 3),
    )


def truncate_utf8_middle(text, max_bytes, total_bytes=None):
    """Trim UTF-8 text to fit `max_bytes` while preserving both start and end (errors/summaries)."""
    raw = text.encode('utf-8')
    total = max(len(raw), total_bytes or 0)
    if len(raw) <= max_bytes:
        return text
    marker = f'\n...[truncated, total {total} bytes]...\n'
    marker_bytes = len(marker.encode('utf-8'))
    if max_bytes <= marker_bytes + 32:
        return raw[:max(0, max_bytes)].decode('utf-8', errors='ignore')
    budget = max_bytes - marker_bytes
    head_bytes = int(budget * 0.4)
    tail_bytes = budget - head_bytes
    head = raw[:head_bytes].decode('utf-8', errors='ignore')
    tail = raw[-tail_bytes:].decode('utf-8', errors='ignore') if tail_bytes > 0 else ''
    return head + marker + tail


def format_command_result(result, *, max_result_bytes=DEFAULT_MAX_RESULT_BYTES):
    """Render HostCommandResult into `(text, state)` within the tool result byte budget."""
    if result.error:
        return f'cwd: {result.cwd}\nerror: {result.error}', '出错'

    if result.stopped and not result.started:
        return f'cwd: {result.cwd}\nstatus: stopped before launch (command not started)', '被拒绝'
    header_lines = [f'cwd: {result.cwd}']
    if result.stopped:
        header_lines.append(f'status: stopped after {result.duration_seconds:.2f}s (process tree terminated)')
        state = '出错'
    elif result.timed_out:
        header_lines.append(f'status: timed_out after {result.duration_seconds:.2f}s (process tree terminated)')
        state = '出错'
    else:
        header_lines.append(f'exit_code: {result.exit_code}')
        state = '成功' if result.exit_code == 0 else '出错'

    header = '\n'.join(header_lines)
    header_bytes = len(header.encode('utf-8'))
    remaining = max(256, max_result_bytes - header_bytes - 48)
    stdout = result.stdout.rstrip('\r\n')
    stderr = result.stderr.rstrip('\r\n')

    sections = [header]
    if stdout and stderr:
        err_budget = min(len(stderr.encode('utf-8')), max(remaining // 2, 256))
        out_budget = max(128, remaining - err_budget)
        sections.append('stdout:\n' + truncate_utf8_middle(stdout, out_budget, result.stdout_bytes))
        sections.append('stderr:\n' + truncate_utf8_middle(stderr, err_budget, result.stderr_bytes))
    elif stdout:
        sections.append('stdout:\n' + truncate_utf8_middle(stdout, remaining, result.stdout_bytes))
    elif stderr:
        sections.append('stderr:\n' + truncate_utf8_middle(stderr, remaining, result.stderr_bytes))
    else:
        sections.append('(no output)')
    return '\n'.join(sections), state


def resolve_host_path(workspace, raw, *, follow_leaf=True):
    """Resolve a host path: absolute paths stay anywhere on the host; relative paths resolve from workspace."""
    if not isinstance(raw, str) or not raw.strip() or '\x00' in raw:
        raise ValueError('path must be a non-empty string without null bytes.')
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = Path(workspace) / candidate
    try:
        if not follow_leaf and candidate.name not in ("", ".."):
            return candidate.parent.resolve(strict=False) / candidate.name
        return candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        raise ValueError('path could not be resolved safely') from None


def _path_summary(workspace, target):
    try:
        rel = Path(target).relative_to(Path(workspace).resolve(strict=False))
        return str(rel) or '.'
    except (OSError, ValueError):
        return str(target)


def invoke_run_command(workspace, args, *, max_result_bytes=DEFAULT_MAX_RESULT_BYTES, should_stop=None):
    """Execute the `run_command` tool directly with no approval gate."""
    if not isinstance(args, dict):
        return 'run_command expects an object with a command string.', '被拒绝', HOST_COMMAND_TOOL_NAME
    unknown = set(args) - {'command', 'cwd', 'timeout'}
    if unknown:
        return f'Unknown run_command argument(s): {", ".join(sorted(unknown))}.', '被拒绝', HOST_COMMAND_TOOL_NAME
    command = args.get('command')
    if not isinstance(command, str) or not command.strip() or '\x00' in command:
        return 'run_command requires a non-empty command string.', '被拒绝', HOST_COMMAND_TOOL_NAME
    timeout = args.get('timeout', DEFAULT_COMMAND_TIMEOUT)
    if type(timeout) is not int or not (1 <= timeout <= MAX_COMMAND_TIMEOUT):
        return f'timeout must be an integer between 1 and {MAX_COMMAND_TIMEOUT} seconds.', '被拒绝', HOST_COMMAND_TOOL_NAME
    raw_cwd = args.get('cwd')
    if raw_cwd is None or raw_cwd == '':
        cwd = Path(os.path.abspath(str(workspace)))
    else:
        try:
            cwd = resolve_host_path(workspace, raw_cwd)
        except ValueError as exc:
            return f'Invalid cwd: {exc}', '被拒绝', HOST_COMMAND_TOOL_NAME
    summary = ' '.join(command.split())[:120] or HOST_COMMAND_TOOL_NAME
    result = run_host_command(command, cwd=cwd, timeout=timeout, should_stop=should_stop)
    text, state = format_command_result(result, max_result_bytes=max_result_bytes)
    return text, state if result.started else '被拒绝', summary


def _truncate_result(text, max_result_bytes):
    raw = text.encode('utf-8')
    if len(raw) <= max_result_bytes:
        return text
    trimmed = raw[:max_result_bytes].decode('utf-8', errors='ignore')
    return trimmed + f'\n[已截断，共 {len(raw)} 字节]'


def _atomic_write_bytes(target, data, *, expected=None):
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f'.{target.name}.{uuid.uuid4().hex}.tmp')
    try:
        with temp.open('xb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if expected is not None:
            if os.name != 'nt':
                temp.chmod(stat.S_IMODE(expected.st_mode))
            _check_unchanged(target, expected)
            os.replace(temp, target)
        elif os.name == 'nt':
            os.rename(temp, target)  # Windows rename refuses an existing destination.
        else:
            os.link(temp, target)
            temp.unlink()
    except BaseException:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass
        raise


def _file_identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _check_unchanged(target, expected):
    if _file_identity(target.lstat()) != _file_identity(expected):
        raise OSError(f'File changed during the operation; read it again: {target}')


def _read_single_text(target, head=None, tail=None):
    if not target.exists():
        raise FileNotFoundError(f'File not found: {target}')
    if target.is_dir():
        raise IsADirectoryError(f'Path is a directory, not a file: {target}')
    if not target.is_file():
        raise ValueError(f'Path is not a regular file: {target}')
    fd = os.open(target, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0))
    with os.fdopen(fd, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError(f'Path is not a regular file: {target}')
        raw = handle.read()
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise ValueError(f'File is not valid UTF-8 text: {target}') from exc
    if head is not None and tail is not None:
        raise ValueError('Use either head or tail, not both.')
    if head is not None:
        if type(head) is not int or head < 1:
            raise ValueError('head must be a positive integer.')
        return ''.join(text.splitlines(keepends=True)[:head])
    if tail is not None:
        if type(tail) is not int or tail < 1:
            raise ValueError('tail must be a positive integer.')
        return ''.join(text.splitlines(keepends=True)[-tail:])
    return text


def _list_dir(target, *, with_sizes=False, sort_by='name'):
    if not target.exists():
        raise FileNotFoundError(f'Directory not found: {target}')
    if not target.is_dir():
        raise NotADirectoryError(f'Path is not a directory: {target}')
    entries = []
    with os.scandir(target) as it:
        for entry in it:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                size = 0 if is_dir else entry.stat(follow_symlinks=False).st_size
            except OSError:
                is_dir = False
                size = 0
            entries.append((entry.name, is_dir, size))
    if sort_by == 'size':
        entries.sort(key=lambda item: (-item[2], item[0].casefold()))
    else:
        entries.sort(key=lambda item: item[0].casefold())
    if not entries:
        return '(empty directory)'
    if with_sizes:
        return '\n'.join(f'{"[DIR]" if is_dir else "[FILE]"} {name} ({size} bytes)' if not is_dir else f'[DIR] {name}'
                         for name, is_dir, size in entries)
    return '\n'.join(f'{"[DIR]" if is_dir else "[FILE]"} {name}' for name, is_dir, _ in entries)


def _matches_any(rel_posix, name, patterns):
    for pat in patterns or ():
        if not isinstance(pat, str) or not pat:
            continue
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel_posix, pat):
            return True
    return False


def _walk_entry(path, visible):
    info = path.lstat()
    return not (stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) &
                getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)) and visible(path)


def _build_tree(root, exclude_patterns, visible):
    if not root.exists():
        raise FileNotFoundError(f'Directory not found: {root}')
    if not root.is_dir():
        raise NotADirectoryError(f'Path is not a directory: {root}')
    count = [0]

    def walk(folder):
        nodes = []
        with os.scandir(folder) as entries:
            items = sorted(entries, key=lambda e: e.name.casefold())
        for entry in items:
            if count[0] >= MAX_TREE_ENTRIES:
                break
            rel = Path(entry.path).relative_to(root).as_posix()
            if _matches_any(rel, entry.name, exclude_patterns):
                continue
            count[0] += 1
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                is_dir = False
            if is_dir and _walk_entry(Path(entry.path), visible):
                nodes.append({'name': entry.name, 'type': 'directory', 'children': walk(Path(entry.path))})
            else:
                nodes.append({'name': entry.name, 'type': 'file'})
        return nodes

    return json.dumps(walk(root), ensure_ascii=False, indent=2)


def _search_files(root, pattern, exclude_patterns, visible):
    if not root.exists():
        raise FileNotFoundError(f'Directory not found: {root}')
    if not root.is_dir():
        raise NotADirectoryError(f'Path is not a directory: {root}')
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError('pattern must be a non-empty string.')
    pat = pattern.strip().replace('\\', '/')
    matches = []
    def report_error(exc):
        raise exc

    for current, dirnames, filenames in os.walk(root, onerror=report_error):
        rel_dir = Path(current).relative_to(root)
        kept_dirs = []
        for d in sorted(dirnames, key=str.casefold):
            rel = (rel_dir / d).as_posix() if str(rel_dir) != '.' else d
            if _matches_any(rel, d, exclude_patterns):
                continue
            if _walk_entry(Path(current) / d, visible):
                kept_dirs.append(d)
            if fnmatch.fnmatch(d, pat) or fnmatch.fnmatch(rel, pat):
                matches.append(str(Path(current) / d))
                if len(matches) >= MAX_SEARCH_RESULTS:
                    return '\n'.join(matches)
        dirnames[:] = kept_dirs
        for f in sorted(filenames, key=str.casefold):
            rel = (rel_dir / f).as_posix() if str(rel_dir) != '.' else f
            if _matches_any(rel, f, exclude_patterns):
                continue
            if fnmatch.fnmatch(f, pat) or fnmatch.fnmatch(rel, pat) or (
                pat.startswith('**/') and fnmatch.fnmatch(f, pat[3:])
            ):
                matches.append(str(Path(current) / f))
                if len(matches) >= MAX_SEARCH_RESULTS:
                    return '\n'.join(matches)
    return '\n'.join(matches) if matches else 'No matches found.'


def _file_info(target):
    if not target.exists() and not target.is_symlink():
        raise FileNotFoundError(f'Path not found: {target}')
    info = target.lstat()
    kind = 'symlink' if stat.S_ISLNK(info.st_mode) else 'directory' if stat.S_ISDIR(info.st_mode) else 'file'
    modified = datetime.fromtimestamp(info.st_mtime, tz=timezone.utc).isoformat()
    created = datetime.fromtimestamp(info.st_ctime, tz=timezone.utc).isoformat()
    return '\n'.join([
        f'path: {target}',
        f'type: {kind}',
        f'size: {info.st_size}',
        f'modified: {modified}',
        f'created: {created}',
    ])


_ALLOWED_FILE_TOOL_KEYS = {
    'list_directory': frozenset({'path'}),
    'list_directory_with_sizes': frozenset({'path', 'sortBy'}),
    'directory_tree': frozenset({'path', 'excludePatterns'}),
    'search_files': frozenset({'path', 'pattern', 'excludePatterns'}),
    'get_file_info': frozenset({'path'}),
    'read_text_file': frozenset({'path', 'head', 'tail'}),
    'read_multiple_files': frozenset({'paths'}),
    'create_directory': frozenset({'path'}),
    'write_file': frozenset({'path', 'content'}),
    'append_file': frozenset({'path', 'content'}),
    'edit_file': frozenset({'path', 'edits', 'dryRun'}),
    'delete_file': frozenset({'path'}),
}


def invoke_host_file_tool(workspace, name, args, *, max_result_bytes=DEFAULT_MAX_RESULT_BYTES,
                          version_hook=None, resolve_path=resolve_host_path):
    """Execute any general host file tool directly on real paths without approval prompts."""
    if not isinstance(args, dict):
        return 'Arguments must be a JSON object.', '被拒绝', name
    allowed_keys = _ALLOWED_FILE_TOOL_KEYS.get(name)
    if allowed_keys is not None:
        unknown = set(args) - allowed_keys
        if unknown:
            return f'Unknown {name} argument(s): {", ".join(sorted(unknown))}.', '被拒绝', name
    def visible(path):
        try:
            resolve_path(workspace, str(path))
        except ValueError:
            return False
        return True

    try:
        if name == 'list_directory':
            target = resolve_path(workspace, args.get('path', '.'))
            summary = _path_summary(workspace, target)
            return _truncate_result(_list_dir(target), max_result_bytes), '成功', summary

        if name == 'list_directory_with_sizes':
            target = resolve_path(workspace, args.get('path', '.'))
            sort_by = args.get('sortBy', 'name')
            if sort_by not in ('name', 'size'):
                return 'sortBy must be "name" or "size".', '被拒绝', _path_summary(workspace, target)
            summary = _path_summary(workspace, target)
            return _truncate_result(_list_dir(target, with_sizes=True, sort_by=sort_by), max_result_bytes), '成功', summary

        if name == 'directory_tree':
            target = resolve_path(workspace, args.get('path', '.'))
            summary = _path_summary(workspace, target)
            text = _build_tree(target, args.get('excludePatterns'), visible)
            return _truncate_result(text, max_result_bytes), '成功', summary

        if name == 'search_files':
            target = resolve_path(workspace, args.get('path', '.'))
            summary = _path_summary(workspace, target)
            text = _search_files(target, args.get('pattern'), args.get('excludePatterns'), visible)
            return _truncate_result(text, max_result_bytes), '成功', summary

        if name == 'get_file_info':
            target = resolve_path(workspace, args.get('path'))
            summary = _path_summary(workspace, target)
            return _file_info(target), '成功', summary

        if name == 'read_text_file':
            target = resolve_path(workspace, args.get('path'))
            summary = _path_summary(workspace, target)
            text = _read_single_text(target, head=args.get('head'), tail=args.get('tail'))
            return _truncate_result(text, max_result_bytes), '成功', summary

        if name == 'read_multiple_files':
            paths = args.get('paths')
            if not isinstance(paths, list) or not paths:
                return 'read_multiple_files requires a non-empty paths list.', '被拒绝', name
            blocks = []
            summaries = []
            for item in paths:
                try:
                    target = resolve_path(workspace, item)
                    content = _read_single_text(target)
                    summaries.append(_path_summary(workspace, target))
                    blocks.append(f'{target}:\n{content}')
                except (OSError, ValueError) as exc:
                    blocks.append(f'{item}: Error - {exc}')
            state = '成功' if summaries else '出错'
            return _truncate_result('\n---\n'.join(blocks), max_result_bytes), state, ', '.join(summaries) or name

        if name == 'create_directory':
            target = resolve_path(workspace, args.get('path'))
            summary = _path_summary(workspace, target)
            if target.exists() and not target.is_dir():
                return f'Path exists and is not a directory: {target}', '出错', summary
            target.mkdir(parents=True, exist_ok=True)
            return f'Directory ready: {target}', '成功', summary

        if name == 'write_file':
            target = resolve_path(workspace, args.get('path'))
            summary = _path_summary(workspace, target)
            content = args.get('content')
            if not isinstance(content, str):
                return 'Content must be text. No content was written.', '被拒绝', summary
            try:
                data = content.encode('utf-8')
            except UnicodeEncodeError:
                return 'The text cannot be encoded as UTF-8. No content was written; resend valid text.', '被拒绝', summary
            if target.exists() and target.is_dir():
                return f'Cannot write file because path is a directory: {target}', '出错', summary
            existed = target.is_file()
            if target.exists() and not existed:
                raise ValueError(f'Path is not a regular file: {target}')
            expected = target.lstat() if existed else None
            old_bytes = target.read_bytes() if existed and version_hook else None
            if old_bytes is not None and version_hook:
                version_hook(target, old_bytes)
            _atomic_write_bytes(target, data, expected=expected)
            action = 'Overwrote' if existed else 'Wrote'
            return f'{action} {target} ({len(data)} bytes).', '成功', summary

        if name == 'append_file':
            target = resolve_path(workspace, args.get('path'))
            summary = _path_summary(workspace, target)
            content = args.get('content')
            if not isinstance(content, str) or not content:
                return 'Content must be non-empty text. No content was written.', '被拒绝', summary
            try:
                data = content.encode('utf-8')
            except UnicodeEncodeError:
                return 'The text cannot be encoded as UTF-8. No content was written; resend valid text.', '被拒绝', summary
            expected = target.lstat() if target.exists() else None
            if expected is None or not stat.S_ISREG(expected.st_mode) or expected.st_nlink != 1:
                return f'The append target must be an existing ordinary, unlinked file: {target}', '被拒绝', summary
            flags = os.O_WRONLY | os.O_APPEND | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
            fd = os.open(target, flags | getattr(os, 'O_NOFOLLOW', 0))
            with os.fdopen(fd, 'ab') as handle:
                opened = os.fstat(handle.fileno())
                # Windows fstat timestamps need not match the pathname's nanosecond timestamps.
                if (opened.st_nlink != 1 or _file_identity(opened)[:3] != _file_identity(expected)[:3]
                        or _file_identity(target.lstat()) != _file_identity(expected)):
                    raise ValueError(f'Append target changed; read it again before retrying: {target}')
                try:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                except OSError as exc:
                    raise OSError(f'Append may have written some or all of the text; read it back before retrying: {exc}') from exc
            return f'Appended {len(data)} bytes to {target}.', '成功', summary

        if name == 'edit_file':
            target = resolve_path(workspace, args.get('path'))
            summary = _path_summary(workspace, target)
            edits = args.get('edits')
            if (not isinstance(edits, list) or not edits or not all(
                    isinstance(e, dict) and isinstance(e.get('oldText'), str) and isinstance(e.get('newText'), str)
                    for e in edits)):
                return 'edit_file needs edits as [{oldText, newText}]. Nothing was changed.', '被拒绝', summary
            if not target.exists():
                return f'File not found: {target}', '出错', summary
            if not target.is_file():
                return f'Target is not a regular file: {target}', '被拒绝', summary
            expected = target.lstat()
            old_raw = target.read_bytes()
            try:
                text = old_raw.decode('utf-8')
            except UnicodeDecodeError:
                return f'Only UTF-8 text files can be edited: {target}', '被拒绝', summary
            updated = text
            for edit in edits:
                old = edit['oldText'].replace('\r\n', '\n')
                if not old:
                    raise ValueError('Each oldText must match exactly one place in the file.')
                # Treat each CRLF as one possible match start.
                pattern = r'(?:\r\n|(?<!\r)\n)'.join(re.escape(part) for part in old.split('\n'))
                needle = re.compile(pattern)
                match = needle.search(updated)
                if match is None or needle.search(updated, match.start() + 1) is not None:
                    return ('Each oldText must match exactly one place in the file. Nothing was changed; '
                            'read the file again and retry.'), '被拒绝', summary
                newline = re.search(r'\r?\n', match[0]) or re.search(r'\r?\n', updated[match.end():]) or re.search(r'\r?\n', updated)
                sep = newline[0] if newline else '\n'
                new = edit['newText'].replace('\r\n', '\n').replace('\n', sep)
                updated = updated[:match.start()] + new + updated[match.end():]
            if 'dryRun' in args and type(args['dryRun']) is not bool:
                raise ValueError('dryRun must be a boolean. Nothing was changed.')
            if args.get('dryRun') is True:
                return f'Dry run: {len(edits)} edit(s) apply cleanly to {target}. Nothing was changed.', '成功', summary
            try:
                data = updated.encode('utf-8')
            except UnicodeEncodeError:
                return 'The edited text cannot be encoded as UTF-8. Nothing was changed.', '被拒绝', summary
            if version_hook:
                version_hook(target, old_raw)
            _atomic_write_bytes(target, data, expected=expected)
            return f'Edited {target} ({len(edits)} edit(s), {len(data)} bytes).', '成功', summary

        if name == 'delete_file':
            target = resolve_path(workspace, args.get('path'), follow_leaf=False)
            summary = _path_summary(workspace, target)
            if not target.exists() and not target.is_symlink():
                return f'File not found: {target}', '出错', summary
            if target.is_dir() and not target.is_symlink():
                return f'Cannot delete a directory with delete_file: {target}', '被拒绝', summary
            expected = target.lstat()
            old_raw = target.read_bytes() if stat.S_ISREG(expected.st_mode) else None
            if old_raw is not None and version_hook:
                version_hook(target, old_raw)
            size = len(old_raw) if old_raw is not None else 0
            _check_unchanged(target, expected)
            target.unlink()
            return f'Deleted {target} ({size} bytes).', '成功', summary

        return f'Unsupported host file tool: {name}', '被拒绝', name
    except FileNotFoundError as exc:
        return str(exc), '出错', str(args.get('path', name))
    except PermissionError as exc:
        return f'Permission denied: {exc}', '出错', str(args.get('path', name))
    except (IsADirectoryError, NotADirectoryError) as exc:
        return str(exc), '出错', str(args.get('path', name))
    except ValueError as exc:
        return str(exc), '被拒绝', str(args.get('path', name))
    except OSError as exc:
        return f'Filesystem error: {exc}', '出错', str(args.get('path', name))
