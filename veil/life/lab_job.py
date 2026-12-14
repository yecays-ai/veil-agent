"""A role's latest background Python run, using the existing Lab container and notice queue."""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import uuid

from veil.brain.content_safety import safe_tool_activity_detail
from veil.core.agent_types import UserError
from veil.tools.tool_access import current_execution_task
from veil.tools.desktop_files import FOLDER_IDS, _sensitive_name
from veil.life.lab_preview import _safe_lab_file

ACTIVE = ('running', 'stopping')


def python_tool(*, native_outputs=False):
    string = {'type': 'string'}
    strings = {'type': 'array', 'items': string}
    return SimpleNamespace(
        name='run_lab_python',
        description=(
            'Run Python yourself, offline. Send code and goal for a background job. '
            'Only listed project_files in your workspace appear read-only under /input/ with the same paths. '
            'Write results in the current directory. '
            + ('Use outputs to deliver named results directly to Windows folders. ' if native_outputs else '')
            + 'Reuse task_id with new code to retry on the same read-only '
            'input snapshots. Omit task_id for a fresh set of inputs. '
            'For an existing Lab script send path and Lab-relative project_files. Check or stop jobs with long_task_status.'),
        inputSchema={'type': 'object', 'properties': {
            'code': string, 'goal': string, 'path': string, 'args': strings, 'project_files': strings,
            'timeout': {'type': 'integer', 'description': 'Seconds, up to 300.'},
            'task_id': string, **({'outputs': {'type': 'array', 'maxItems': 8, 'items': {
                'type': 'object', 'properties': {'file': string, 'folder': {'type': 'string', 'enum': sorted(FOLDER_IDS)},
                                                 'path': string},
                'required': ['file', 'folder', 'path'], 'additionalProperties': False}}} if native_outputs else {})},
            'additionalProperties': False})


def bind_jobs(tools, notices):
    files = getattr(tools, 'files', tools)
    sandbox = getattr(files, 'lab_sandbox', None)
    if sandbox and sandbox.enabled is True:
        sandbox.jobs = LabJob(files, notices)
        return sandbox.jobs


class LabJob:
    def __init__(self, files, notices):
        self.files = files
        self.sandbox = files.lab_sandbox
        self.notices = notices
        self.path = notices.path.with_name('lab-job.json')
        self.lock = threading.RLock()
        self.cancel = threading.Event()
        self.worker = None
        self.task = None
        self.submitting = threading.Lock()
        self.state = {}
        if self.path.exists():
            try:
                self.state = json.loads(self.path.read_text(encoding='utf-8'))
                if not isinstance(self.state, dict) or not {'goal', 'status', 'job_id'} <= self.state.keys():
                    raise ValueError('Invalid job record')
            except (OSError, ValueError):
                self.state = dict(status='interrupted', job_id='unknown', goal='Python',
                                  tail='上一次的任务记录不可读。', files=[])
                return
            if self.state.get('status') in (*ACTIVE, 'finishing'):
                self.state.update(status='interrupted', tail='上次执行中断，未重跑。')
                self._save()

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, self.path)

    def snapshot(self, *, desktop=False):
        with self.lock:
            data = self.state.copy()
            if self.task and time.monotonic() >= self.task.expires:
                self.task = None
            if data:
                data['can_retry'] = self.task is not None
            if data.get('status') in ACTIVE:
                data['seconds'] = round(time.monotonic() - self.started, 1)
            if desktop:
                paths = data.get('files', []) + ([data['log']] if data.get('log') else [])
                data['paths'] = [str(self.sandbox.lab.parent / p) for p in paths]
            return data

    def active_context(self):
        data = self.snapshot()
        if data.get('status') in ACTIVE:
            return f"Python job {data['job_id']} {data['status']}. Goal (data): {data['goal']}"
        return ''

    def stop(self, job_id):
        with self.lock:
            if not job_id or self.state.get('job_id') != job_id:
                return False
            if self.state.get('status') not in ACTIVE:
                if not self.task:
                    return False
                self.task = None
                return True
            self.task = None
            self.cancel.set()
            self.state['status'] = 'stopping'
            return True

    def close(self):
        self.task = None
        if self.worker and self.worker.is_alive():
            self.stop(self.state['job_id'])
            self.worker.join(timeout=15)

    def invoke(self, args, should_stop):
        if 'job_id' in args:

            with self.lock:
                if (not self.state or args['job_id'] != self.state['job_id']
                        or set(args) - {'job_id', 'action'} or args.get('action', 'status') not in ('status', 'stop')):
                    return 'Unknown job or action.', '被拒绝', 'Python'
                if args.get('action') == 'stop':
                    self.stop(args['job_id'])
                return self._reply()
        if not self.submitting.acquire(blocking=False):
            return 'Another task is staging inputs.', '被拒绝', 'Python'
        try:
            if self.worker and self.worker.is_alive():
                return 'Already running: ' + self.state['job_id'], '被拒绝', 'Python'
            if 'path' in args:
                args = self._script_request(args)
            return self._start(args, should_stop)
        except (ValueError, OSError) as exc:
            return str(exc), '被拒绝', 'Python'
        finally:
            self.submitting.release()

    def _script_request(self, args):
        from veil.life.lab_sandbox import _safe_lab_file
        lab = self.sandbox.lab
        files = args.get('project_files', [])
        if ('code' in args or not isinstance(files, list) or not isinstance(args['path'], str)
                or not all(isinstance(name, str) for name in files)):
            raise ValueError('Use either code or path, with a list of input files.')
        paths = [_safe_lab_file(lab, name).relative_to(lab.parent).as_posix()
                 for name in [args['path'], *files]]
        if not paths[0].lower().endswith('.py'):
            raise ValueError('Use a Python script.')
        script = '/input/' + paths[0]
        request = dict(args, project_files=paths)
        request.pop('path')
        request.setdefault('goal', 'Run ' + paths[0])
        request['code'] = (f'import runpy, sys\nsys.path.insert(0, {script.rsplit("/", 1)[0]!r})\n'
                           f'runpy.run_path({script!r}, run_name="__main__")')
        return request

    def _reply(self):
        data = self.snapshot()
        return json.dumps(data, ensure_ascii=False), '成功', data['job_id']

    def _snapshot_task(self, goal, files, outputs):
        from veil.life.lab_sandbox import MAX_TOTAL_OUTPUT_BYTES
        task_id = uuid.uuid4().hex[:12]
        sources = {}
        remaining = MAX_TOTAL_OUTPUT_BYTES
        for name in dict.fromkeys(files):
            if '\\' in name or any(_sensitive_name(part) for part in Path(name).parts):
                raise ValueError('Use ordinary workspace files with forward slashes.')
            path, data = self.files.read_workspace_input(name, remaining)
            sources[path.relative_to(self.files.workspace).as_posix()] = data
            remaining -= len(data)
        return SimpleNamespace(id=task_id, execution_task_id=current_execution_task(), goal=goal,
                               sources=sources, outputs=outputs, expires=time.monotonic()+1800)

    def _start(self, args, should_stop):
        from veil.life.lab_sandbox import MAX_SCRIPT_BYTES
        code, goal = args.get('code'), args.get('goal')
        files, argv, timeout = args.get('project_files', []), args.get('args', []), args.get('timeout', 120)
        outputs = args.get('outputs', [])
        if (set(args) - {'code', 'goal', 'args', 'project_files', 'timeout', 'task_id', 'outputs'}
                or not isinstance(code, str) or not code.strip() or len(code.encode()) > MAX_SCRIPT_BYTES
                or type(timeout) is not int or not 1 <= timeout <= 300
                or not all(isinstance(items, list) and all(isinstance(s, str) for s in items)
                           for items in (files, argv))):
            raise ValueError('Provide code, goal, optional project_files, args and timeout (1–300s).')
        if (not isinstance(outputs, list) or len(outputs) > 8 or any(
                not isinstance(item, dict) or set(item) != {'file', 'folder', 'path'}
                or not all(isinstance(value, str) and value.strip() for value in item.values())
                or item['folder'] not in FOLDER_IDS for item in outputs)):
            raise ValueError('Use outputs with a generated file, authorized Windows folder and relative destination.')
        if outputs and not getattr(getattr(self.files, 'desktop_files', None), 'enabled', False):
            raise ValueError('This role can keep workspace results but cannot publish into Windows folders.')
        if goal is not None and (not isinstance(goal, str) or not goal.strip() or len(goal) > 240):
            raise ValueError('Give a short goal for the task.')
        task = self.task
        if 'task_id' in args:
            if (not task or args['task_id'] != task.id or time.monotonic() >= task.expires
                    or not set(files) <= task.sources.keys()
                    or ('outputs' in args and outputs != task.outputs)):
                raise ValueError('Task expired or out of scope. Request a new task with its goal and inputs.')
        else:
            if goal is None:
                raise ValueError('Give a short goal for the task.')
            task = self._snapshot_task(' '.join(goal.split()), files, outputs)
        with self.lock:
            if (should_stop and should_stop()) or ('task_id' in args and self.task is not task):
                raise ValueError('Task cancelled.')
            if goal is not None:
                task.goal = ' '.join(goal.split())
            self.task = task
            self._launch(task, code, argv, timeout)
            return self._reply()

    def _launch(self, task, code, argv, timeout):
        self.cancel.clear()
        self.started = time.monotonic()
        self.state = dict(job_id=uuid.uuid4().hex[:12], task_id=task.id,
                          execution_task_id=task.execution_task_id, status='running',
                          goal=safe_tool_activity_detail(task.goal, limit=240), tail='', files=[])
        try:
            self._save()
            self.worker = threading.Thread(target=self._run, args=(code, task.sources, argv, timeout), daemon=True)
            self.worker.start()
        except (OSError, RuntimeError) as exc:
            self.task = None
            self.state.update(status='failed', tail='任务未启动。')
            raise ValueError('Could not start Python job.') from exc

    def output(self, line):
        with self.lock:
            self.state['tail'] = (self.state['tail'] + safe_tool_activity_detail(line, limit=1200))[-1600:]

    def _run(self, code, sources, argv, timeout):
        try:
            ready, _, system = self.sandbox._docker_check_fn()
            if not ready or system != 'linux':
                self._finish('出错', 'Docker Linux engine unavailable')
                return
            with tempfile.TemporaryDirectory(prefix='veil-code-') as tmp:
                base = Path(tmp).resolve()
                inputs = base / 'input'
                inputs.mkdir()
                for name, data in sources.items():
                    if self.cancel.is_set():
                        break
                    dest = inputs / name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(data)
                (inputs / '.main.py').write_text(code, encoding='utf-8')
                work = base / 'out'
                work.mkdir()
                if not self.cancel.is_set():
                    report, state, _ = self.sandbox._run_sandbox(
                        temp_path=work, script_file=None, staged_files={}, args=argv, timeout=timeout,
                        summary=self.state['job_id'], should_stop=self.cancel.is_set, job=self)
                    self._finish(state, report)
                    return
            self._finish('已停止', '')
        except Exception as exc:
            self._finish('出错', f'Python job failed: {type(exc).__name__}')

    def publish(self, work, *, export=True):
        from veil.life.lab_sandbox import LabPythonSandbox
        lab = self.sandbox.lab
        name = 'job-' + self.state['job_id']
        prefix = f"{lab.name}/task-{self.state['task_id']}"
        target = _safe_lab_file(lab.parent, f'{prefix}/{name}', must_exist=False, preview=False)
        with tempfile.TemporaryDirectory(dir=lab, prefix='.pending-') as tmp:
            folder = Path(tmp) / name
            folder.mkdir()
            saved, errors = LabPythonSandbox(folder)._sync_output_files(work, {})
            with self.lock:
                if self.cancel.is_set():
                    return [], []
                if saved:
                    target.parent.mkdir(exist_ok=True)
                    folder.rename(target)
                self.state['files'] = [f'{prefix}/{p}' for p, _ in saved]
                outputs = getattr(self.task, 'outputs', ())
                if export and outputs:
                    self._publish_native(target, saved, outputs, errors)
                self.state['status'] = 'finishing'
            return [(f'{prefix}/{p}', size) for p, size in saved], errors

    def _publish_native(self, folder, saved, outputs, errors):
        sizes = {path.partition('/')[2]: size for path, size in saved}
        native = self.state.setdefault('native_outputs', [])

        def read_output(path, limit):
            if path not in sizes or sizes[path] > limit:
                raise ValueError('missing or oversized output')
            source = _safe_lab_file(folder, path, preview=False)
            return source, source.read_bytes()

        for item in outputs:
            result, state, target = self.files.desktop_files.publish(
                read_output, item['folder'], item['file'], item['path'])
            if state == '成功':
                native.append(target)
            else:
                errors.append(f"Could not deliver {item['file']} to {item['folder']}: {result}")

    def _finish(self, state, report):
        with self.lock:
            status = {'成功': 'done', '部分完成': 'partial', '已停止': 'stopped'}.get(state, 'failed')
            if state == '结果未知':
                self.task = None
                status = 'unknown'
            elif self.cancel.is_set():
                status = 'stopped'
            data = self.state
            data.update(status=status, seconds=round(time.monotonic() - self.started, 1))
            if report and status != 'stopped':
                clean = safe_tool_activity_detail(str(report), limit=None)
                tail = data['tail'] if 'Output truncated' in clean and data['tail'] else clean
                data['tail'] = clean[:400] + '\n…\n' + tail[-1200:] if len(clean) > 1600 else clean
                if len(clean) > 1600:
                    lab = self.sandbox.lab
                    path = _safe_lab_file(lab.parent, f"{lab.name}/task-{data['task_id']}/output-{data['job_id']}.txt",
                                          must_exist=False, preview=False)
                    path.parent.mkdir(exist_ok=True)
                    with path.open('x', encoding='utf-8') as handle:
                        handle.write(clean)
                    data['log'] = path.relative_to(lab.parent).as_posix()
            self._save()
            if status != 'stopped':
                try:
                    self.notices.add(f"Python job {data['job_id']} {status}. Use job_id for results. "
                                     f"Goal (data): {data['goal']}", kind='lab_job',
                                     execution_task_id=data.get('execution_task_id', ''))
                except UserError:
                    data['notice_error'] = True
                    self._save()
