"""Offline Python for a role's Lab: explicit data in, named artifacts out."""
import base64
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import stat
import subprocess
from tempfile import TemporaryFile
from threading import Event, Lock, Thread
import time
from types import SimpleNamespace
from uuid import uuid4

from veil.paths import atomic_write_bytes
from veil.windows.windows_process import hidden_subprocess_kwargs

IMAGE = 'python:3.12-slim'
MIB = 1024 * 1024
MAX_SCRIPT_BYTES = 2 * MIB
MAX_STAGED_BYTES = 20 * MIB
MAX_OUTPUT_BYTES = 20 * MIB
MAX_OUTPUT_FILE_BYTES = 5 * MIB
MAX_OUTPUT_FILES = 20
MAX_INPUT_FILES = 30
MAX_STDOUT_BYTES = 6144
# JSON allows six bytes per escaped output character and Base64 rounds each file up.
MAX_WIRE = 4 * ((MAX_OUTPUT_BYTES + 2) // 3 + MAX_OUTPUT_FILES) + 6 * MAX_STDOUT_BYTES + 1024 * MAX_OUTPUT_FILES
MAX_TIMEOUT = 30

# Fixed guest bootstrap, not an interpolation of model-supplied code/arguments.
# No binds: the guest sees only bytes the host selected and its bounded tmpfs.
GUEST = r"""
import base64, json, stat, subprocess, sys
from pathlib import Path
from threading import Thread

stream = sys.stdin.buffer
request = json.loads(stream.readline())
work = Path('/tmp/lab')
work.mkdir()
for name, size in request.pop('files'):
    staged = work / name
    staged.parent.mkdir(parents=True, exist_ok=True)
    with staged.open('xb') as target:
        while size:
            chunk = stream.read(min(size, 64 * 1024))
            if not chunk:
                raise ValueError('Incomplete staged file')
            target.write(chunk)
            size -= len(chunk)
child = subprocess.Popen([sys.executable, '-E', '-s', '-B', request['script'], *request['args']],
                         cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT)
captured = bytearray()
def drain():
    with child.stdout:
        while chunk := child.stdout.read(64 * 1024):
            captured.extend(chunk[:max(0, request['max_stdout'] - len(captured))])
logs = Thread(target=drain, daemon=True)
logs.start()
try:
    code = child.wait(timeout=request['timeout'])
except subprocess.TimeoutExpired:
    child.kill()
    child.wait()
    code = None
logs.join(0.5)
text = captured.decode('utf-8', 'replace')
outputs, remaining = {}, request['max_output']
if code == 0:
    for name in request['outputs']:
        artifact = work / name
        try:
            info = artifact.lstat()
            allowed = min(remaining, request['max_output_file'])
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > allowed:
                continue
            with artifact.open('rb') as f:
                data = f.read(allowed + 1)
            if len(data) <= allowed:
                outputs[name] = base64.b64encode(data).decode('ascii')
                remaining -= len(data)
        except OSError:
            continue
json.dump({'code': code, 'text': text, 'outputs': outputs}, sys.stdout, ensure_ascii=False)
"""

TOOL = SimpleNamespace(name='run_lab_python', description=(
    'Run an existing Python script in your own Lab, offline. First write the script with write_file. '
    'Only explicitly listed Lab inputs are copied, with their Lab-relative paths. The temporary working directory represents the Lab root, with '
    'standard Python libraries and no host or network access. Name any new output files to save next to the '
    'script; existing files are never replaced. Return bounded stdout and saved paths.'),
    inputSchema={'type': 'object', 'properties': {
        'path': {'type': 'string', 'description': 'Lab-relative .py path (an optional Lab folder prefix is accepted).'},
        'inputs': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': MAX_INPUT_FILES,
                   'description': 'Optional Lab-relative files to copy; an optional Lab folder prefix is accepted.'},
        'project_files': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': MAX_INPUT_FILES,
                          'description': 'Legacy spelling of inputs; use only one of these fields.'},
        'outputs': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': MAX_OUTPUT_FILES,
                    'description': 'Optional flat output filenames to save beside the script.'},
        'args': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 12},
        'timeout': {'type': 'integer', 'minimum': 1, 'maximum': MAX_TIMEOUT},
    }, 'required': ['path'], 'additionalProperties': False})


def _names(value, *, count):
    if (not isinstance(value, list) or len(value) > count or
            any(not isinstance(s, str) or not s or len(s) > 240 or '\0' in s for s in value)):
        raise ValueError('Expected a bounded list of names or arguments.')
    return value


class LabPython:
    """One bounded local container at a time, without a host execution permission."""
    def __init__(self, workspace, lab, resolve, workspace_lock):
        self.workspace, self.lab = workspace, lab
        self.resolve, self.workspace_lock = resolve, workspace_lock
        self.docker = shutil.which('docker')
        self.lock = Lock()
        self.probe_at = float('-inf')
        self.engine = None

    @staticmethod
    def _process_options():
        # Docker context/environment may name a remote daemon; only the fixed local sockets below are allowed.
        env = {k: v for k, v in os.environ.items()
               if k.upper() not in {'DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_TLS',
                                    'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'}}
        return {**hidden_subprocess_kwargs(), 'env': env}

    def ready(self):
        stamp = time.monotonic()
        if self.docker and stamp - self.probe_at > 15:
            self.probe_at = stamp
            self.engine = None
            endpoints = ('npipe:////./pipe/dockerDesktopLinuxEngine', 'npipe:////./pipe/docker_engine'
                         ) if os.name == 'nt' else ('unix:///var/run/docker.sock',)
            for endpoint in endpoints:
                try:
                    check = subprocess.run([self.docker, '--host', endpoint, 'image', 'inspect',
                                            '--format', '{{.Os}}', IMAGE],
                                           capture_output=True, timeout=2, **self._process_options())
                except (OSError, subprocess.TimeoutExpired):
                    continue
                if check.returncode == 0 and check.stdout.strip() == b'linux':
                    self.engine = endpoint
                    break
        return self.engine is not None

    def _lab_path(self, value):
        windows = PureWindowsPath(value)
        if windows.drive or windows.root or not windows.parts or Path(value).is_absolute():
            raise ValueError('Only relative Lab files can be used.')
        if windows.parts[0].casefold() != self.lab.name.casefold():
            value = self.lab.name + '/' + value
        path = self.resolve(value)
        if not path.is_relative_to(self.lab) or path == self.lab:
            raise ValueError('Only relative Lab files can be used.')
        return path

    def _read(self, path, remaining):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > remaining:
            raise ValueError('Input must be an ordinary, unlinked Lab file within the size limit.')
        with path.open('rb') as reader:
            opened = stat_identity(reader)
            if opened != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns):
                raise ValueError('Input changed while it was being opened.')
            data = reader.read(remaining + 1)
            if len(data) > remaining or stat_identity(reader) != opened:
                raise ValueError('Input changed while it was being read.')
        return data

    def _prepare(self, arguments):
        if (not isinstance(arguments, dict)
                or set(arguments) - {'path', 'inputs', 'project_files', 'outputs', 'args', 'timeout'}
                or {'inputs', 'project_files'} <= arguments.keys()):
            raise ValueError('Expected path and optional inputs, outputs, args and timeout.')
        path = arguments.get('path')
        if not isinstance(path, str) or not path.lower().endswith('.py'):
            raise ValueError('Choose an existing .py script under the Lab folder.')
        script = self._lab_path(path)
        timeout = arguments.get('timeout', 15)
        if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT:
            raise ValueError(f'timeout must be 1–{MAX_TIMEOUT} seconds.')
        files, remaining = {}, MAX_STAGED_BYTES
        listed = arguments.get('inputs', arguments.get('project_files', []))
        for src in [script, *(self._lab_path(item) for item in _names(listed, count=MAX_INPUT_FILES))]:
            relative = src.relative_to(self.lab).as_posix()
            if any(relative.casefold() == name.casefold() for name in files):
                raise ValueError('Staged files must have different names.')
            data = self._read(src, min(remaining, MAX_SCRIPT_BYTES) if src == script else remaining)
            files[relative] = data
            remaining -= len(data)
        outputs = {}
        for name in _names(arguments.get('outputs', []), count=MAX_OUTPUT_FILES):
            if PureWindowsPath(name).name != name or ':' in name:
                raise ValueError('Output names cannot contain a directory.')
            relative = (script.parent.relative_to(self.workspace) / name).as_posix()
            target = self._lab_path(relative)
            if (target.exists() or any(name.casefold() == used.casefold() for used in (*files, *outputs))):
                raise ValueError('Each output must be a new filename next to the script.')
            outputs[name] = relative
        request = {'script': script.relative_to(self.lab).as_posix(), 'files': [(name, len(data)) for name, data in files.items()],
                   'outputs': list(outputs), 'args': _names(arguments.get('args', []), count=12),
                   'timeout': timeout, 'max_output': MAX_OUTPUT_BYTES,
                   'max_output_file': MAX_OUTPUT_FILE_BYTES, 'max_stdout': MAX_STDOUT_BYTES}
        return request, files, outputs

    def _run(self, request, files, stopped):
        name = 'veil-lab-' + uuid4().hex
        docker = [self.docker, '--host', self.engine]
        cmd = [*docker, 'run', '--rm', '-i', '--name', name, '--pull=never',
               '--network=none', '--cap-drop=ALL', '--security-opt=no-new-privileges',
               '--read-only', '--user=65534:65534', '--cpus=1.0', '--memory=256m',
               '--memory-swap=256m', '--pids-limit=64', '--ipc=none', '--log-driver=none',
               '--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=50m,uid=65534,gid=65534,mode=700']
        for proxy in ('HTTP_PROXY', 'HTTPS_PROXY', 'FTP_PROXY', 'ALL_PROXY', 'NO_PROXY'):
            cmd.extend(['-e', proxy + '=', '-e', proxy.lower() + '='])
        cmd.extend([IMAGE, 'python', '-I', '-B', '-c', GUEST])
        with TemporaryFile() as payload:
            payload.write((json.dumps(request, ensure_ascii=False) + '\n').encode('utf-8'))
            payload.writelines(files.values())
            files.clear()
            payload.seek(0)
            if stopped():
                return None, '已停止'
            process = subprocess.Popen(cmd, stdin=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       **self._process_options())
            received, overflow = [], Event()
            def collect():
                with process.stdout:
                    data = process.stdout.read(MAX_WIRE + 1)
                    if len(data) > MAX_WIRE:
                        overflow.set()
                    else:
                        received.append(data)
            reader = Thread(target=collect, daemon=True, name='veil-lab-result')
            reader.start()
            deadline = time.monotonic() + request['timeout'] + 8
            state = '出错'
            try:
                while process.poll() is None:
                    if stopped():
                        state = '已停止'
                        return None, state
                    if time.monotonic() > deadline:
                        state = '超时'
                        return None, state
                    if overflow.is_set():
                        return None, state
                    time.sleep(0.05)
                reader.join(2)
                if process.returncode == 0 and received and not stopped():
                    return json.loads(received[0]), '成功'
                return None, '已停止' if stopped() else state
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=3)
                if not received or process.returncode != 0:
                    try:
                        subprocess.run([*docker, 'rm', '-f', name], stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, timeout=3, **self._process_options())
                    except (OSError, subprocess.TimeoutExpired):
                        pass

    def invoke(self, arguments, *, should_stop=None):
        tool = TOOL.name
        stopped = should_stop or (lambda: False)
        if not self.lock.acquire(blocking=False):
            return 'A Lab run is in progress; nothing was queued.', '被拒绝', tool
        try:
            if stopped() or not self.ready():
                return 'Lab was stopped or the local offline Python image is not ready.', '被拒绝', tool
            with self.workspace_lock:
                try:
                    request, files, outputs = self._prepare(arguments)
                except (OSError, ValueError):
                    return 'Choose a local Lab .py, small explicit inputs and unused output filenames.', '被拒绝', tool
            outcome, state = self._run(request, files, stopped)
            if not isinstance(outcome, dict):
                return 'Lab did not finish; no workspace output was saved.', state, tool
            code = outcome.get('code')
            text = str(outcome.get('text', ''))[:MAX_STDOUT_BYTES]
            if code is None or code != 0:
                return 'Lab did not finish successfully; no output was saved.\n' + text, '超时' if code is None else '出错', tool
            saved, remaining = [], MAX_OUTPUT_BYTES
            artifacts = outcome.get('outputs')
            if not isinstance(artifacts, dict):
                return 'Lab returned no usable artifacts.', '出错', tool
            with self.workspace_lock:
                for name, relative in outputs.items():
                    if stopped():
                        break
                    try:
                        data = base64.b64decode(artifacts[name], validate=True)
                        if len(data) > min(remaining, MAX_OUTPUT_FILE_BYTES):
                            continue
                        atomic_write_bytes(self._lab_path(relative), data, mode=None, sync_parent=False, replace=False)
                    except (KeyError, OSError, ValueError):
                        continue
                    remaining -= len(data)
                    saved.append(relative)
            report = text + ('\nSaved: ' + ', '.join(saved) if saved else '\nNo workspace files saved.')
            missing = [relative for relative in outputs.values() if relative not in saved]
            if missing:
                return report + '\nNot saved: ' + ', '.join(missing), '部分完成' if saved else '出错', tool
            return report, '成功', tool
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return 'Local Python Lab could not complete; verify any named output before retrying.', '出错', tool
        finally:
            self.lock.release()


def stat_identity(reader):
    info = os.fstat(reader.fileno())
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
