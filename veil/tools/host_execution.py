"""Direct host command execution, process-tree cleanup, and bounded output capture."""

from __future__ import annotations

import base64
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

from veil.tools.host_files import DEFAULT_MAX_RESULT_BYTES, HOST_FILE_TOOLS, resolve_host_path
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


class _WinJobObject:
    """Windows Job Object backed by pywin32; keeps children managed until explicitly released."""

    def __init__(self, handle):
        self.handle = handle
        self.assigned = False

    @classmethod
    def create(cls):
        if os.name != 'nt':
            return None
        import pywintypes
        import win32job
        try:
            job = cls(win32job.CreateJobObject(None, ''))
            if not job._kill_on_close(True):
                job.close()
                return None
            return job
        except pywintypes.error:
            return None

    def _kill_on_close(self, enabled):
        import pywintypes
        import win32job
        try:
            info = win32job.QueryInformationJobObject(self.handle, win32job.JobObjectExtendedLimitInformation)
            flags = info['BasicLimitInformation']['LimitFlags']
            if enabled:
                flags |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            else:
                flags &= ~win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            info['BasicLimitInformation']['LimitFlags'] = flags
            win32job.SetInformationJobObject(self.handle, win32job.JobObjectExtendedLimitInformation, info)
            return True
        except pywintypes.error:
            return False

    def release_children(self):
        if not self._kill_on_close(False):
            return False
        self.close()
        return True

    def assign(self, proc):
        if not self.handle or os.name != 'nt':
            return False
        proc_handle = getattr(proc, '_handle', None)
        if not proc_handle:
            return False
        import pywintypes
        import win32job
        try:
            win32job.AssignProcessToJobObject(self.handle, int(proc_handle))
            self.assigned = True
            return True
        except pywintypes.error:
            return False

    def active_processes(self):
        if not self.handle or os.name != 'nt':
            return 0
        import pywintypes
        import win32job
        try:
            info = win32job.QueryInformationJobObject(self.handle, win32job.JobObjectBasicAccountingInformation)
            return int(info['ActiveProcesses'])
        except pywintypes.error:
            return None

    def terminate(self, wait_seconds=2.0):
        if not self.handle or os.name != 'nt':
            return False
        import pywintypes
        import win32job
        try:
            win32job.TerminateJobObject(self.handle, 1)
        except pywintypes.error:
            pass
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
        import pywintypes
        try:
            handle.Close()
        except pywintypes.error:
            pass


def pipe_reader_until(stream, closing):
    """Read available bytes only; detached apps may retain their write handles."""
    fd = stream.fileno()
    if os.name == 'nt':
        import msvcrt
        import pywintypes
        import win32pipe
        handle = msvcrt.get_osfhandle(fd)

        def available():
            try:
                return win32pipe.PeekNamedPipe(handle, 0)[1]
            except pywintypes.error as exc:
                if exc.winerror == 109:  # ERROR_BROKEN_PIPE: writer closed the pipe.
                    raise EOFError from exc
                raise OSError(exc.winerror, exc.strerror) from exc
    else:
        from select import POLLIN, poll
        readable = poll()
        readable.register(fd, POLLIN)
        available = lambda: 65536 if readable.poll(0) else 0

    final_read = False

    def read():
        nonlocal final_read
        while not final_read:
            final_read = closing.is_set()
            try:
                size = available()
            except EOFError:
                return b''
            if size:
                return os.read(fd, min(size, 65536))
            if not final_read:
                closing.wait(0.02)
        return b''

    return read


def _drain_stream(stream, cap_bytes, on_chunk=None, *, read_chunk=None, tail_only=False):
    """Read stream to EOF keeping head+tail (or tail-only for disk-logged jobs); return (kept, total)."""
    head_limit = max(1024, cap_bytes // 2)
    tail_limit = cap_bytes if tail_only else max(1024, cap_bytes - head_limit)
    head = bytearray()
    tail = bytearray()
    total = 0
    truncated = False
    try:
        while True:
            chunk = read_chunk() if read_chunk else (stream.read1(8192) if on_chunk else stream.read(8192))
            if not chunk:
                break
            if on_chunk:
                on_chunk(chunk)
            total += len(chunk)
            if tail_only:
                tail.extend(chunk)
                if len(tail) > tail_limit:
                    del tail[:len(tail) - tail_limit]
            elif not truncated:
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
    if tail_only:
        kept = bytes(tail)
        if total > len(kept):
            idx = 0
            while idx < len(kept) and 0x80 <= kept[idx] < 0xC0:
                idx += 1
            kept = kept[idx:]
        return kept, total
    if not truncated:
        return bytes(head), total
    marker = f'\n...[output truncated in capture, total {total} bytes]...\n'.encode('utf-8')
    return bytes(head) + marker + bytes(tail), total


def _decode_host_bytes(raw, *, utf8_only=False):
    if not raw:
        return ''
    if utf8_only:
        return raw.decode('utf-8', errors='replace')
    for encoding in ('utf-8', 'gbk', 'cp1252'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', errors='replace')


def truncate_utf8_middle(text, max_bytes, total_bytes=None):
    """Trim UTF-8 text to fit `max_bytes` while preserving both start and end."""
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
    return (raw[:head_bytes].decode('utf-8', errors='ignore')
            + marker
            + (raw[-(budget - head_bytes):].decode('utf-8', errors='ignore') if budget > head_bytes else ''))


def format_command_result(result, *, max_result_bytes=DEFAULT_MAX_RESULT_BYTES):
    """Render HostCommandResult into `(text, state)` within the tool result byte budget."""
    if result.error:
        return f'cwd: {result.cwd}\nerror: {result.error}', '出错'
    if result.stopped and not result.started:
        return f'cwd: {result.cwd}\nstatus: stopped before launch (command not started)', '被拒绝'
    header_lines = [f'cwd: {result.cwd}']
    status = result.status
    state = '失败' if status == 'unknown' else '成功' if status == 'done' else '出错'
    if status == 'unknown':
        trigger = 'timed_out' if result.timed_out else 'stop requested' if result.stopped else 'shell exited'
        header_lines.append(f'status: unknown ({trigger}; process tree exit not verified)')
    elif status in ('stopped', 'timed_out'):
        header_lines.append(f'status: {status} after {result.duration_seconds:.2f}s (process tree terminated)')
    else:
        header_lines.append(f'exit_code: {result.exit_code}')

    header = '\n'.join(header_lines)
    remaining = max(256, max_result_bytes - len(header.encode('utf-8')) - 48)
    stdout = result.stdout.rstrip('\r\n')
    stderr = result.stderr.rstrip('\r\n')
    sections = [header]
    if stdout and stderr:
        err_budget = min(len(stderr.encode('utf-8')), max(remaining // 2, 256))
        sections.append('stdout:\n' + truncate_utf8_middle(stdout, max(128, remaining - err_budget), result.stdout_bytes))
        sections.append('stderr:\n' + truncate_utf8_middle(stderr, err_budget, result.stderr_bytes))
    elif stdout:
        sections.append('stdout:\n' + truncate_utf8_middle(stdout, remaining, result.stdout_bytes))
    elif stderr:
        sections.append('stderr:\n' + truncate_utf8_middle(stderr, remaining, result.stderr_bytes))
    else:
        sections.append('(no output)')
    return '\n'.join(sections), state


def _validate_timeout(timeout, *, allow_none=False):
    if timeout is None:
        return allow_none
    return type(timeout) is int and 1 <= timeout <= sys.float_info.max


def resolve_host_shell(*, platform=None):
    windows = (os.name == 'nt') if platform is None else (platform == 'nt')
    candidates = ('pwsh', 'powershell') if windows else ('bash', 'sh', 'pwsh')
    for candidate in candidates:
        if found := shutil.which(candidate):
            return ('powershell' if candidate in ('pwsh', 'powershell') else 'posix'), found
    raise FileNotFoundError('PowerShell executable (pwsh or powershell) was not found in PATH.'
                            if windows else 'No supported shell executable was found in PATH.')


def build_shell_command(command, *, platform=None, wait_for_job=False):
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
    env = os.environ.copy()
    for key, value in (('PYTHONIOENCODING', 'utf-8'), ('PYTHONUTF8', '1'),
                       ('PYTHONDONTWRITEBYTECODE', '1'), ('GIT_PAGER', 'cat'), ('PAGER', 'cat')):
        env.setdefault(key, value)
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    return env


def host_process_kwargs(*, cwd, env=None, platform=None):
    windows = (os.name == 'nt') if platform is None else (platform == 'nt')
    kwargs = hidden_subprocess_kwargs(windows=windows)
    if windows:
        kwargs['creationflags'] = kwargs.get('creationflags', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x200)
    else:
        kwargs['start_new_session'] = True
    kwargs.update(cwd=str(cwd), env=host_process_env(env),
                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return kwargs


class _LaunchUncertain(OSError):
    pass


def start_host_process(command, *, cwd, env=None, platform=None):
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
                    subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                                   **hidden_subprocess_kwargs(windows=True))
                except (OSError, subprocess.SubprocessError):
                    pass
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
        else:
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
    if os.name == 'nt':
        return confirmed and proc.poll() is not None
    try:
        os.killpg(proc.pid, 0)
        return False
    except ProcessLookupError:
        return True


def run_host_command(command, *, cwd, timeout=DEFAULT_COMMAND_TIMEOUT, should_stop=None, env=None,
                     max_capture_bytes=MAX_CAPTURE_BYTES, platform=None, output_chunk=None, detach=False,
                     detach_handoff=None, tail_only=False):
    started = time.monotonic()
    if not _validate_timeout(timeout, allow_none=True):
        return HostCommandResult(command=command, cwd=str(cwd), exit_code=None,
                                 error='Timeout must be a positive integer within the clock range.')
    deadline = started + timeout if timeout is not None else float('inf')
    resolved_cwd = Path(os.path.abspath(str(cwd)))
    if not resolved_cwd.exists():
        return HostCommandResult(command=command, cwd=str(resolved_cwd), exit_code=None,
                                 error=f'Working directory does not exist: {resolved_cwd}')
    if not resolved_cwd.is_dir():
        return HostCommandResult(command=command, cwd=str(resolved_cwd), exit_code=None,
                                 error=f'Working directory is not a folder: {resolved_cwd}')
    if should_stop and should_stop():
        return HostCommandResult(command=command, cwd=str(resolved_cwd), exit_code=None, stopped=True)
    try:
        proc, job = start_host_process(command, cwd=resolved_cwd, env=env, platform=platform)
    except (OSError, ValueError) as exc:
        return HostCommandResult(command=command, cwd=str(resolved_cwd), exit_code=None,
                                 error=f'Failed to start host command: {exc}',
                                 started=isinstance(exc, _LaunchUncertain))

    out_box, err_box = [b'', 0], [b'', 0]
    closing = threading.Event() if detach else None

    def pump(stream, box, name):
        hook = (lambda chunk: output_chunk(name, chunk)) if output_chunk is not None else None
        read_chunk = pipe_reader_until(stream, closing) if closing is not None else None
        box[0], box[1] = _drain_stream(stream, max_capture_bytes, hook,
                                       read_chunk=read_chunk, tail_only=tail_only)

    streams = ((proc.stdout, out_box, 'stdout'), (proc.stderr, err_box, 'stderr'))
    readers = []
    read_error = None
    timed_out = stopped = finished_loop = False
    cleanup_confirmed = True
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
        command=command, cwd=str(resolved_cwd), started=True,
        cleanup_confirmed=cleanup_confirmed and not any(reader.is_alive() for reader in readers),
        exit_code=None if (timed_out or stopped or read_error) else proc.returncode,
        error=read_error,
        stdout=_decode_host_bytes(out_box[0], utf8_only=tail_only),
        stderr=_decode_host_bytes(err_box[0], utf8_only=tail_only),
        stdout_bytes=out_box[1], stderr_bytes=err_box[1],
        timed_out=timed_out, stopped=stopped,
        duration_seconds=round(time.monotonic() - started, 3),
    )


def _rejected_by_powershell_parser(command, result):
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
        if probe[0] != argv[0]:
            return False
        probe_result = subprocess.run(probe, input=argv[-1].encode('ascii'), capture_output=True,
                                      timeout=3, **hidden_subprocess_kwargs(windows=True))
        return probe_result.returncode == 42
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def invoke_run_command(workspace, args, *, max_result_bytes=DEFAULT_MAX_RESULT_BYTES, should_stop=None,
                       jobs=None):
    if not isinstance(args, dict):
        return 'run_command expects an object with a command string.', '被拒绝', HOST_COMMAND_TOOL_NAME
    if unknown := set(args) - {'command', 'cwd', 'timeout', 'background', 'detach'}:
        return f'Unknown run_command argument(s): {", ".join(sorted(unknown))}.', '被拒绝', HOST_COMMAND_TOOL_NAME
    command = args.get('command')
    if not isinstance(command, str) or not command.strip() or '\x00' in command:
        return 'run_command requires a non-empty command string.', '被拒绝', HOST_COMMAND_TOOL_NAME
    background = args.get('background', False)
    if type(background) is not bool or (background and jobs is None):
        return 'Background execution is unavailable or background is not boolean.', '被拒绝', HOST_COMMAND_TOOL_NAME
    timeout = args.get('timeout', None if background else DEFAULT_COMMAND_TIMEOUT)
    if 'timeout' in args and not _validate_timeout(timeout, allow_none=False):
        return 'Use positive integer seconds for timeout, within the clock range.', '被拒绝', HOST_COMMAND_TOOL_NAME
    if not background and timeout > MAX_COMMAND_TIMEOUT:
        return 'Use at most 600 seconds for a foreground timeout.', '被拒绝', HOST_COMMAND_TOOL_NAME
    raw_cwd = args.get('cwd')
    try:
        cwd = Path(os.path.abspath(str(workspace))) if raw_cwd in (None, '') else resolve_host_path(workspace, raw_cwd)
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
    if state != '成功' and _rejected_by_powershell_parser(command, result):
        return text, '被拒绝', summary
    return text, state if result.started else '被拒绝', summary
