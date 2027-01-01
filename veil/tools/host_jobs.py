"""Role-local records and output for the existing host runner."""
import json
import logging
import os
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic
from uuid import uuid4

from veil.core.agent_types import UserError, now
from veil.paths import atomic_write_bytes
from veil.tools.host_execution import decode_host_output, run_host_command
from veil.tools.host_turn import (
    current_execution_task,
    current_host_work,
    current_subagent_id,
)
from veil.tools.job_control import HOST_OUTPUT_PAGE_BYTES

ACTIVE = ('running', 'stopping')
RESUME_STATES = ('done', 'failed', 'launch_failed', 'timed_out')
LOG_LIMIT = 8 * 1024 * 1024
LOG = logging.getLogger(__name__)


@dataclass
class ActiveJob:
    cancel: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    status: str = 'running'
    notify_only: bool = False


class JobRecords:
    """Shared reads and one-shot task claims. Launch and save failures differ by runner."""

    def _path(self, job_id):
        return self.root / (job_id + '.json')

    def __init__(self, notices, folder):
        self.notices = notices
        self.root = notices.path.with_name(folder)
        self.role = self.root.parent.name
        self.lock = threading.RLock()
        self.active, self.resumable, self.claimed_resumes, self.last_results = {}, {}, {}, {}
        self._tasks = {}
        if not self.root.is_dir():
            return
        with os.scandir(self.root) as entries:
            history = sorted((e.stat().st_mtime_ns, e.name[:-5]) for e in entries if e.name.endswith('.json'))
        for _, job in history:
            if (data := self._record(job)) is None:
                continue
            self._tasks[job] = data['execution_task_id']
            if data['status'] in ACTIVE:
                self._interrupt(data)
                self._save(data)
            if not data.get('notified'):
                self._notify(data)

    def _save(self, data):
        job = data[self.id_field]
        atomic_write_bytes(self._path(job), json.dumps(data, ensure_ascii=False).encode('utf-8'), sync_parent=False)
        self._tasks.pop(job, None)
        self._tasks[job] = data['execution_task_id']

    def record_ids(self, task_id=None):
        with self.lock:
            ids = dict.fromkeys((*self.active, *self.last_results, *reversed(self._tasks)))
            return [job for job in ids if task_id is None or self._tasks.get(job) == task_id]

    def record(self, job, task_id):
        row = self._record(job)
        if row and (task_id is None or row['execution_task_id'] == task_id):
            return row

    def snapshot(self, *, task_id=None):
        from itertools import islice
        rows = (self.record(job, task_id) for job in self.record_ids(task_id))
        return list(islice(filter(None, rows), max(24, len(self.active))))

    def _record(self, job):
        with self.lock:
            if job in self.last_results:
                return dict(self.last_results[job])
            try:
                row = json.loads(self._path(job).read_text(encoding='utf-8'))
                if not isinstance(row, dict) or row.get(self.id_field) != job or not {'status', 'execution_task_id'} <= row.keys():
                    raise ValueError('Invalid job record')
                return row
            except FileNotFoundError:
                return None
            except (OSError, ValueError):
                LOG.warning('Could not read persisted background job %s; not replayed', job, exc_info=True)
                return None

    def publish_result(self, data, text, kind):
        job = data[self.id_field]
        if data.get('notify_only'):
            self.notices.record_timeline(text, kind=kind, event_id=job)
        else:
            self.notices.add(text, kind=kind, execution_task_id=data['execution_task_id'], notice_id=job)

    def discard_resumes(self, task_id):
        with self.lock:
            self.resumable = {job: pair for job, pair in self.resumable.items() if pair[0] != task_id}

    def has_resume(self, job):
        with self.lock:
            pair = self.resumable.get(job)
            return bool(pair and pair[1].valid(self.role))

    @contextmanager
    def resume(self, job_ids, task_id):
        claim = object()
        with self.lock:
            pairs = [self.resumable.pop(job) for job in job_ids
                     if job in self.resumable and (row := self._record(job))
                     and row['execution_task_id'] == task_id and row['status'] in self.resume_states]
            work = next((work for bound, work in pairs
                         if bound == task_id and work.valid(self.role)), None)
            if work:
                self.claimed_resumes[claim] = work
        try:
            yield work
        finally:
            if work:
                with self.lock:
                    self.claimed_resumes.pop(claim)


class HostJobs(JobRecords):
    id_field = 'job_id'
    resume_states = RESUME_STATES

    def __init__(self, notices):
        self.child_jobs = {}
        super().__init__(notices, 'host-jobs')

    def _interrupt(self, data):
        if data.get('detach_state') == 'pending':
            data.update(status='unknown', ended_at=now(),
                        error='Interrupted during app handoff. Check the app before restarting it.')
        else:
            data.update(status='interrupted', ended_at=now())

    def _log(self, job_id, stream):
        return self.root / f'{job_id}.{stream}.log'

    def _record(self, job):
        with self.lock:
            data = super()._record(job)
            if data and (active := self.active.get(job)):
                if active.status == 'detached':
                    data['detach_state'] = 'released'
                elif active.cancel.is_set():
                    data['status'] = 'stopping'
            return data

    def _managed(self):
        return {key: job for key, job in self.active.items() if job.status != 'detached'}

    def active_count(self):
        with self.lock:
            return len(self._managed())

    def active_context(self):
        with self.lock:
            ids = ', '.join(self._managed())
        return f'Active host jobs: {ids}. Use quest_check; completion will arrive automatically.' if ids else ''

    def start(self, command, cwd, timeout, should_stop, *, detach=False, label=''):
        task = current_execution_task()
        if not task:
            raise ValueError('Background execution needs an active owner chat task.')
        if not cwd.is_dir():
            raise ValueError(f'Working directory is not a folder: {cwd}')
        job = 'host-' + uuid4().hex[:16]
        sub_id = current_subagent_id()
        data = dict(job_id=job, execution_task_id=task, cwd=str(cwd), started_at=now(),
                    status='running', exit_code=None)
        if label:
            data['label'] = label
        if sub_id:
            data['subagent_id'] = sub_id
        active = ActiveJob()
        with self.lock:
            if should_stop and should_stop():
                raise ValueError('Stopped before starting the background job.')
            self.root.mkdir(parents=True, exist_ok=True)
            self._save(data)
            self.active[job] = active
            if sub_id:
                self.child_jobs.setdefault(sub_id, []).append(active)
            self.resumable = {key: pair for key, pair in self.resumable.items() if pair[1].valid(self.root.parent.name)}
            work = current_host_work()
            if not sub_id and work and work.valid(self.role):
                self.resumable[job] = (task, work)
            if not sub_id:
                should_stop = work.cancelled.is_set if work else None
            thread = threading.Thread(target=self._run,
                                      args=(dict(data), command, cwd, timeout, active, should_stop, detach),
                                      daemon=True, name=job)
            try:
                thread.start()
            except RuntimeError as exc:
                self.active.pop(job)
                if sub_id:
                    self.child_jobs[sub_id].remove(active)
                self.resumable.pop(job, None)
                self._save(dict(data, status='launch_failed', ended_at=now(), notified=True))
                raise ValueError('The background worker did not start.') from exc
        return json.dumps(dict(job_id=job, status='submitted', cwd=str(cwd), label=label), ensure_ascii=False)

    def _detach_handoff(self, data, active, release):
        with self.lock:
            if active.cancel.is_set():
                return 'stopped'
            # After a crash this marker must not be mistaken for a confirmed stop or launch.
            self._save(dict(data, detach_state='pending'))
            if not release():
                return 'failed'
            data['detach_state'] = 'released'
            active.status = 'detached'
            return 'released'

    def _run(self, data, command, cwd, timeout, active, should_stop, detach=False):
        job = data['job_id']
        try:
            with self._log(job, 'stdout').open('xb') as out, self._log(job, 'stderr').open('xb') as err:
                log_errors = set()

                def capture(stream, chunk):
                    if stream in log_errors:
                        return
                    handle = out if stream == 'stdout' else err
                    try:
                        remaining = LOG_LIMIT - handle.tell()
                        if remaining > 0:
                            handle.write(chunk[:remaining])
                            handle.flush()
                    except OSError:
                        log_errors.add(stream)
                result = run_host_command(
                    command, cwd=cwd, timeout=timeout,
                    should_stop=lambda: active.cancel.is_set() or bool(should_stop and should_stop()),
                    output_chunk=capture, detach=detach, tail_only=True, max_capture_bytes=1024,
                    detach_handoff=(lambda release: self._detach_handoff(data, active, release)) if detach else None,
                )
            log_errors.update(result.output_errors)
            data.update(status=result.status, exit_code=result.exit_code, error=result.error,
                        stdout_bytes=result.stdout_bytes, stderr_bytes=result.stderr_bytes,
                        stdout_encoding=result.stdout_encoding, stderr_encoding=result.stderr_encoding,
                        log_errors=sorted(log_errors), stdout_tail=result.stdout[-400:], stderr_tail=result.stderr[-400:])
        except Exception:
            LOG.exception('Could not report host job %s', job)
            data.update(status='unknown')
        with self.lock:
            active.status = data['status']
            self.active.pop(job)
            if active.notify_only or (should_stop and should_stop()):
                data['notify_only'] = True
            if data['status'] not in RESUME_STATES or data.get('notify_only'):
                self.resumable.pop(job, None)
            data['ended_at'] = now()
            try:
                self._save(data)
            except OSError:
                data['record_error'] = True
                self.last_results[job] = dict(data)
                LOG.exception('Could not save host job %s; keeping result in memory', job)
            try:
                self._notify(data)
            finally:
                active.done.set()

    def _notify(self, data):
        job = data['job_id']
        try:
            if not data.get('subagent_id'):
                note = ' Output incomplete.' if data.get('log_errors') else ''
                self.publish_result(data, f"Host job {job} {data['status']}.{note} Use quest_check with job_id for results.", 'host_job')
            self._save(dict(data, notified=True))
            self.last_results.pop(job, None)
        except (OSError, UserError):
            LOG.exception('Could not publish host job receipt: %s', job)

    def stop_for_subagent(self, sub_id, *, wait=False):
        with self.lock:
            jobs = (self.child_jobs.pop(sub_id, []) if wait else list(self.child_jobs.get(sub_id, ())))
            running = [job for job in jobs if not job.done.is_set()]
            for job in running:
                job.cancel.set()
        if not wait:
            return bool(running)
        deadline = monotonic() + 5
        finished = [job.done.wait(max(0, deadline - monotonic())) for job in jobs]
        return all(finished) and all(job.status != 'unknown' for job in jobs)

    def stop_all(self):
        with self.lock:
            for _, work in self.resumable.values():
                work.cancelled.set()
            for work in self.claimed_resumes.values():
                work.cancelled.set()
            managed = self._managed().values()
            stopped = bool(managed or self.resumable or self.claimed_resumes)
            self.resumable.clear()
            for job in managed:
                job.notify_only = True
                job.cancel.set()
            return stopped

    def _output_page(self, data, stream, offset, size_limit, fits):
        job, status = data['job_id'], data['status']
        encoding = data.get(f'{stream}_encoding')
        try:
            with self._log(job, stream).open('rb') as handle:
                size = os.fstat(handle.fileno()).st_size
                handle.seek(offset)
                raw = handle.read(min(size_limit, max(0, size - offset)))
                if encoding not in ('utf-8', 'gbk', 'cp1252'):
                    handle.seek(0)
                    prefix = handle.read(HOST_OUTPUT_PAGE_BYTES)
                    encoding = decode_host_output(raw if prefix.isascii() else prefix, final=False)[2]
        except FileNotFoundError:
            raw, size, retained = b'', offset, False
        else:
            retained = True
        capped = size >= LOG_LIMIT

        def render(chunk):
            end = offset + len(chunk)
            text, pending, _ = decode_host_output(chunk, encoding=encoding,
                                                  final=end >= size and status not in ACTIVE and not capped)
            # Next page starts before a split character. A capped log cannot supply trailing bytes.
            next_offset = end if capped and end >= size else end - pending
            return json.dumps(dict(job_id=job, status=status, stream=stream, offset=offset,
                                   next_offset=next_offset, output=text, retained=retained, capped=capped,
                                   log_error=stream in data.get('log_errors', ())), ensure_ascii=False)

        page = render(raw)
        if fits and raw and not fits(page):
            lo, hi = 0, len(raw)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if fits(render(raw[:mid])):
                    lo = mid
                else:
                    hi = mid - 1
            page = render(raw[:lo])
        return page

    def control(self, args, *, owner, subagent_id='', output_fits=None):
        action, job = args.get('action', 'status'), args.get('job_id')
        if (not isinstance(job, str) or not re.fullmatch(r'host-[0-9a-f]{16}', job)
                or action not in ('status', 'stop', 'output')
                or set(args) - ({'action', 'job_id', 'stream', 'offset', 'max_bytes'} if action == 'output' else {'action', 'job_id'})):
            return 'Use a host job ID with status, output, or stop.', '被拒绝', 'host jobs'
        with self.lock:
            data = self._record(job)
            same_task = bool(not subagent_id and current_execution_task() and data and
                             data['execution_task_id'] == current_execution_task())
            same_sub = bool(subagent_id and data and data.get('subagent_id') == subagent_id)
            if not data or not (owner or same_sub or (same_task and action != 'stop')):
                return 'Unknown or unavailable job.', '被拒绝', job
            active = self.active.get(job)
            if action == 'stop':
                self.resumable.pop(job, None)
                if data.get('detach_state') == 'released':
                    data['stop_outcome'] = 'app_already_detached'
                elif active:
                    active.cancel.set()
                    data.update(status='stopping')
                    self._save(data)
        if action == 'output':
            stream, offset = args.get('stream', 'stdout'), args.get('offset', 0)
            if stream not in ('stdout', 'stderr') or type(offset) is not int or not 0 <= offset <= LOG_LIMIT:
                return 'Use stdout or stderr and a valid byte offset.', '被拒绝', job
            size_limit = args.get('max_bytes', HOST_OUTPUT_PAGE_BYTES)
            if type(size_limit) is not int or not 4 <= size_limit <= HOST_OUTPUT_PAGE_BYTES:
                return f'max_bytes must be between 4 and {HOST_OUTPUT_PAGE_BYTES}.', '被拒绝', job
            return self._output_page(data, stream, offset, size_limit, output_fits), '成功', job
        return json.dumps(data, ensure_ascii=False), '成功', job
