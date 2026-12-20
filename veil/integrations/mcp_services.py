"""Local stdio MCP services, isolated from VEIL's built-in tool runtime."""
import asyncio
from concurrent.futures import Future, TimeoutError as FutureTimeout, wait
from contextlib import nullcontext, suppress
from datetime import datetime
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

from veil.chat.attachment_utils import printer_image_result
from veil.core.agent_types import RequestNotSent, identity_text
from veil.integrations.mcp_local import (
    BUILTIN_ADAPTERS, MCPConfigError, local_failure, local_script, local_source, validate_service,
)
from veil.integrations.mcp_schema import normalize_schema
from veil.paths import atomic_write_bytes

TOOL_PREFIX = 'mcp__'
CALL_TIMEOUT, START_TIMEOUT, START_WATCHDOG = 20, 60, 65
HEAL_DELAYS, HEAL_POLL, RECOVERED_NOTICE_SECONDS = (15, 60, 300, 900, 1800), 5, 600
ROLE_ADAPTER_CONFIGS = {'qq': 'qq-account.json'}
_MCP_NAME_RE = re.compile(r'mcp__([a-z][a-z0-9_]{0,31}?)__(.+)')
STATUS_TOOL_NAME = 'mcp_status'
STATUS_TOOL_SCHEMA = {'type': 'function', 'function': {
    'name': STATUS_TOOL_NAME,
    'description': (
        'Check your MCP connections (services such as the Galatea garden). Shows each service, whether it is '
        'connected, the failure reason and when the program retries next. Pass retry with a service id to '
        'reconnect it right now. Use it when an MCP tool is missing or fails with a connection problem.'),
    'parameters': {'type': 'object', 'properties': {
        'retry': {'type': 'string', 'description': 'Optional service id to reconnect now.'}},
        'additionalProperties': False}}}


class MCPConflict(MCPConfigError):
    pass


class MCPCallUncertain(RuntimeError):
    pass


def _stdio_server_command(command, args, *, windows=None, executable=None):
    if ((os.name == 'nt') if windows is None else windows) and Path(command).suffix.casefold() in {'.bat', '.cmd'}:
        python = Path(executable or sys.executable)
        pythonw = python.with_name('pythonw.exe')
        pieces = []
        for arg in ('call', command, *args):
            raw = str(arg)
            piece = subprocess.list2cmdline([raw])
            if any(ch in raw for ch in '<>|&^'):
                if '"' in raw:
                    raise MCPConfigError(f'A server argument has a double quote next to a cmd.exe special character: {raw[:80]!r}.')
                piece = piece if piece.startswith('"') else f'"{piece}"'
            pieces.append(piece)
        return str(pythonw if pythonw.is_file() else python), [
            str(Path(__file__).with_name('mcp_hidden_stdio.py')),
            os.environ.get('COMSPEC', 'cmd.exe'), '/d', '/s', '/c', ' '.join(pieces),
        ]
    return command, list(args)


def _local_observer_url(instructions):
    if not isinstance(instructions, str):
        return None
    for candidate in re.findall(r'https?://[^\s<>"\']+', instructions):
        try:
            p = urlsplit(candidate.rstrip('.,;。'))
            if (p.scheme == 'http' and p.hostname == '127.0.0.1' and p.port and 1 <= p.port <= 65535
                    and not (p.username or p.password or p.query or p.fragment) and p.path in ('', '/')):
                return f'http://127.0.0.1:{p.port}'
        except ValueError:
            continue
    return None


def _startup_failure_message(exc):
    pending = [exc]
    while pending:
        item = pending.pop()
        if isinstance(item, TimeoutError):
            return f'MCP 服务启动超时（超过 {START_TIMEOUT} 秒），请稍后点停用再启用重试。'
        pending.extend(getattr(item, 'exceptions', ()) or ())
    return str(exc) or 'MCP 服务启动失败。'


def _unique_id(base, taken, limit=32):
    candidate, suffix = base[:limit], 2
    while candidate in taken:
        candidate = base[:limit - len(f'_{suffix}')] + f'_{suffix}'
        suffix += 1
    return candidate


def _now_iso():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _wait_future(future, timeout, should_stop=None, on_stop=None):
    deadline = time.monotonic() + timeout
    while not future.done():
        if should_stop and should_stop():
            return on_stop() if on_stop else None
        left = deadline - time.monotonic()
        if left <= 0:
            break
        with suppress(FutureTimeout):
            future.result(timeout=min(left, 0.2) if should_stop else left)
    return future.result(timeout=0)


class _StderrTail:
    """In-memory ring tail of a child process's stderr pipe for startup diagnostics."""

    def __init__(self, keep=1200):
        rfd, wfd = os.pipe()
        self.sink, self.keep, self.data, self.lock = os.fdopen(wfd, 'wb'), keep, b'', threading.Lock()
        self.pump = threading.Thread(target=self._pump, args=(rfd,), daemon=True)
        self.pump.start()

    def _pump(self, rfd):
        with os.fdopen(rfd, 'rb') as src:
            while chunk := (src.read1(4096) if hasattr(src, 'read1') else src.read(4096)):
                with self.lock:
                    self.data = (self.data + chunk)[-self.keep:]

    def close(self):
        with suppress(OSError):
            self.sink.close()

    def text(self, *, close=True):
        if close:
            self.close()
            self.pump.join(0.5)
        with self.lock:
            raw = self.data
        for enc in ('utf-8', 'gbk'):
            try:
                return ' '.join(raw.decode(enc).split())[-400:]
            except UnicodeDecodeError:
                continue
        return ' '.join(raw.decode('utf-8', 'replace').split())[-400:]


class _Worker:
    retired = False

    def __init__(self, service, environment=None, *, start_timeout=None, call_timeout=None,
                 survive_timeout=False, result_limit=16000):
        self.service, self.environment = service, environment
        self.start_timeout, self.call_timeout = start_timeout, call_timeout
        self.survive_timeout, self.result_limit = survive_timeout, result_limit
        self.observer_url = self.loop = self.main_task = self.jobs = self.stderr_tail = None
        self.ready, self.pending, self.pending_lock = Future(), set(), threading.Lock()
        self.tools, self.tool_limit_hit, self.closing, self.started_at = [], False, threading.Event(), time.monotonic()
        self.thread = threading.Thread(target=self._thread, daemon=True, name='mcp-' + service['id'])
        self.thread.start()

    def _thread(self):
        async def run():
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
            self.loop, self.main_task, self.jobs = asyncio.get_running_loop(), asyncio.current_task(), asyncio.Queue()
            if self.closing.is_set():
                raise RequestNotSent('MCP 服务已停用，请求未发出。')
            cmd, args = _stdio_server_command(self.service['command'], self.service['args'])
            self.stderr_tail = _StderrTail()
            params = StdioServerParameters(command=cmd, args=args, cwd=self.service['cwd'], env=self.environment)
            async with stdio_client(params, errlog=self.stderr_tail.sink) as (read, write), ClientSession(read, write) as session:
                async with asyncio.timeout(self.start_timeout or START_TIMEOUT):
                    init = await session.initialize()
                    self.observer_url = _local_observer_url(
                        getattr(init, 'instructions', None) if self.service.get('managed') == 'nowhere' else None)
                    discovered = (await session.list_tools()).tools
                    self.tool_limit_hit, self.tools = len(discovered) > 40, discovered[:40]
                self.ready.set_result(True)
                if self.closing.is_set():
                    return
                missed_pings = 0
                while True:
                    try:
                        name, args, reply = await asyncio.wait_for(self.jobs.get(), timeout=2)
                    except TimeoutError:
                        try:
                            async with asyncio.timeout(5):
                                await session.send_ping()
                            missed_pings = 0
                        except TimeoutError:
                            missed_pings += 1
                            if missed_pings >= 3:
                                raise RuntimeError('MCP 服务连续三次未回应连接探测。')
                        continue
                    with self.pending_lock:
                        if reply.done() or self.closing.is_set() or not reply.set_running_or_notify_cancel():
                            continue
                    try:
                        async with asyncio.timeout(self.call_timeout or CALL_TIMEOUT):
                            resp = await session.call_tool(name, args)
                        private = self.service['id'] == 'printer' and name in ('preview_note', 'preview_image', 'read_print')
                        text = '\n'.join(str(getattr(b, 'text', '')) for b in resp.content)
                        if resp.isError:
                            raise RuntimeError('The printer could not return a proof.' if private else ('MCP 工具返回错误：' + text)[:300])
                        if not text and resp.structuredContent is not None:
                            text = json.dumps(resp.structuredContent, ensure_ascii=False)
                        if self.result_limit is not None:
                            text = text[:self.result_limit]
                        self._finish(reply, value=printer_image_result(text, resp.content) if private else text)
                    except TimeoutError:
                        self._finish(reply, error=MCPCallUncertain('MCP 工具调用超时，执行结果未知。'))
                        if not self.survive_timeout:
                            self.closing.set()
                            return
                    except Exception as exc:
                        self._finish(reply, error=exc)

        try:
            asyncio.run(run())
        except BaseException as exc:
            if not self.ready.done():
                msg = 'MCP 服务已停用。' if self.closing.is_set() else _startup_failure_message(exc)
                tail = '' if self.closing.is_set() or self.stderr_tail is None else self.stderr_tail.text()
                self.ready.set_exception(RuntimeError((msg[:90] + ' | 服务输出：' + tail[-170:]) if tail else msg[:300]))
        finally:
            if self.stderr_tail is not None:
                self.stderr_tail.close()
            self.stop()

    def _finish(self, reply, value=None, error=None):
        with self.pending_lock:
            if not reply.done():
                reply.set_result(value) if error is None else reply.set_exception(error)

    def call(self, name, args, should_stop=None):
        if should_stop and should_stop():
            raise RequestNotSent('任务已停止，MCP 调用未发出。')
        if not self.thread.is_alive() or self.loop is None or self.closing.is_set():
            raise RequestNotSent('MCP 服务已断开，调用未发出。')
        reply = Future()
        with self.pending_lock:
            if self.closing.is_set():
                raise RequestNotSent('MCP 服务已停用，调用未发出。')
            self.pending.add(reply)
        try:
            self.loop.call_soon_threadsafe(self.jobs.put_nowait, (name, args, reply))
        except RuntimeError as exc:
            with self.pending_lock:
                self.pending.discard(reply)
            raise RequestNotSent('MCP 服务已断开，调用未发出。') from exc
        deadline = time.monotonic() + (self.call_timeout or CALL_TIMEOUT) + 3
        try:
            while True:
                if reply.done():
                    return reply.result()
                stopping, remaining = bool(should_stop and should_stop()), deadline - time.monotonic()
                if stopping or remaining <= 0:
                    with self.pending_lock:
                        if reply.done():
                            return reply.result()
                        dispatched = reply.running()
                        if not dispatched:
                            reply.cancel()
                    if not dispatched:
                        raise RequestNotSent('MCP 调用尚未发出。')
                    if stopping or not self.survive_timeout:
                        self.close()
                    raise MCPCallUncertain(('MCP 调用已停止' if stopping else 'MCP 工具调用超时') + '，执行结果未知。')
                with suppress(FutureTimeout):
                    return reply.result(timeout=min(0.2, remaining))
        finally:
            with self.pending_lock:
                self.pending.discard(reply)

    def wait_ready(self, should_stop):
        def stopped():
            raise MCPConfigError('Task stopped.')

        _wait_future(self.ready, (self.start_timeout or START_TIMEOUT) + 5, should_stop, stopped)

    def stop(self):
        with self.pending_lock:
            was_closing = self.closing.is_set()
            self.closing.set()
            for reply in self.pending:
                if not reply.done():
                    reply.set_exception(MCPCallUncertain('MCP 调用已停止，执行结果未知。')
                                        if reply.running() else RequestNotSent('MCP 服务已停用，调用未发出。'))
        if not was_closing and self.main_task and self.loop:
            with suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self.main_task.cancel)

    def close(self):
        self.stop()
        if self.thread.is_alive():
            self.thread.join(timeout=3)


def open_stdio_client(name, command, args, *, environment=None, cwd=None, start_timeout=None,
                      call_timeout=None, survive_timeout=False, result_limit=None, should_stop=None):
    if should_stop and should_stop():
        raise MCPConfigError('Task stopped.')
    worker = _Worker({'id': name, 'command': command, 'args': list(args), 'cwd': cwd}, environment,
                     start_timeout=start_timeout, call_timeout=call_timeout,
                     survive_timeout=survive_timeout, result_limit=result_limit)
    try:
        worker.wait_ready(should_stop)
    except BaseException:
        worker.close()
        raise
    return worker


class MCPServices:
    def __init__(self, path, initial_integrations=None, initial_services=None, managed_env=None, cfg=None,
                 *, host_execution_allowed=None):
        self.cfg, self.path = cfg, Path(path)
        self.host_execution_allowed = host_execution_allowed or (lambda: False)
        self.lock, self.closed = threading.RLock(), threading.Event()
        self.workers, self.errors, self.error_times = {}, {}, {}
        self.failed, self.heal, self.recovered, self.adapters = set(), {}, {}, {}
        self.healer = self.card_renderer = None
        self.managed_env = dict(managed_env or {})
        self.config, self.revision = {'enabled': False, 'services': []}, secrets.randbits(52)
        existed = self.path.exists()
        try:
            self.config = self._validate(json.loads(self.path.read_text(encoding='utf-8')))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as exc:
            self._record_error('_config', str(exc))
            return
        self._seed_defaults(existed, initial_integrations, initial_services)

    def _seed_defaults(self, existed, initial_integrations, initial_services):
        integrations = {**(initial_integrations or {}), **{
            sid: False for sid, fname in ROLE_ADAPTER_CONFIGS.items() if (self.path.parent / fname).is_file()}}
        rows = list(self.config['services'])
        ids, adapters = {r['id'] for r in rows}, {r['adapter'] for r in rows if r.get('builtin')}
        additions = [{'id': sid, 'adapter': sid, 'builtin': True, 'enabled': bool(on)}
                     for sid, on in integrations.items() if sid in BUILTIN_ADAPTERS and sid not in adapters]
        for row in additions:
            if row['id'] in ids:
                row['id'] = _unique_id('veil_' + row['adapter'], ids)
            ids.add(row['id'])
        managed = {r.get('managed'): i for i, r in enumerate(rows) if r.get('managed')}
        for item in initial_services or ():
            if item.get('managed') in managed:
                idx = managed[item['managed']]
                cur, grant = rows[idx], rows[idx].get('direct_grant') is True
                rows[idx] = {**cur, 'command': item['command'], 'args': item['args'], 'cwd': item['cwd'],
                             'managed': item['managed'], 'permission': item['permission'],
                             'direct_grant': grant, 'enabled': bool(cur.get('enabled') and grant)}
                continue
            row = dict(item)
            if row['id'] in ids:
                prefix = re.sub(r'[^a-z0-9_]', '_', getattr(self.cfg, 'id', 'veil').lower())
                row['id'] = _unique_id(f"{prefix if prefix[:1].isalpha() else 'veil_' + prefix}_{row['id']}", ids)
            ids.add(row['id'])
            additions.append(row)
        if additions or rows != self.config['services']:
            try:
                enabled = self.config['enabled'] or (not existed and any(r.get('enabled') is True for r in additions))
                migrated = self._validate({'enabled': enabled, 'services': [*rows, *additions]})
                self._write_config(migrated)
                self.config = migrated
            except (OSError, ValueError, TypeError) as exc:
                self._record_error('_config', str(exc))

    def _write_config(self, config):
        atomic_write_bytes(self.path, json.dumps(config, ensure_ascii=False, indent=2).encode('utf-8'), sync_parent=False)

    def _service(self, sid):
        return next((r for r in self.config['services'] if r['id'] == sid), None)

    def _retire(self, worker):
        if worker:
            worker.retired = True
            worker.stop()

    def _record_error(self, service_id, message, *, overwrite=True, worker=None):
        if worker is not None:
            if self.workers.get(service_id) is not worker or worker.retired:
                return
            if worker.closing.is_set() or not worker.thread.is_alive():
                self.failed.add(service_id)
        if not overwrite and service_id in self.errors:
            return
        if (svc := self._service(service_id)) and local_script(svc):
            message = local_failure(service_id, str(message))
        text = str(message)[:300]
        if self.errors.get(service_id) != text or service_id not in self.error_times:
            self.error_times[service_id] = _now_iso()
        self.errors[service_id] = text

    def _clear_error(self, service_id):
        self.errors.pop(service_id, None)
        self.error_times.pop(service_id, None)

    @staticmethod
    def _validate(raw):
        if not isinstance(raw, dict) or not isinstance(raw.get('enabled'), bool):
            raise MCPConfigError('MCP 总开关无效。')
        services = raw.get('services')
        if not isinstance(services, list):
            raise MCPConfigError('最多配置 20 个本地 MCP 服务、1 个乌有乡服务及 3 个内置集成。')
        nowhere_n = sum(isinstance(i, dict) and i.get('managed') == 'nowhere' for i in services)
        builtins = sum(isinstance(i, dict) and i.get('builtin') is True for i in services)
        locals_n = sum(isinstance(i, dict) and i.get('builtin') is not True for i in services)
        if len(services) > 24 or builtins > len(BUILTIN_ADAPTERS) or locals_n > (21 if nowhere_n else 20) or nowhere_n > 1:
            raise MCPConfigError('最多配置 20 个本地 MCP 服务、1 个乌有乡服务及 3 个内置集成。')
        result = [validate_service({**i, 'enabled': False} if isinstance(i, dict) and i.get('managed') == 'nowhere'
                                   and i.get('enabled', True) is True and i.get('direct_grant') is not True else i)
                  for i in services]
        if len({i['id'] for i in result}) != len(result):
            raise MCPConfigError('服务 ID 不能重复。')
        adapters = [i['adapter'] for i in result if i.get('builtin')]
        if len(set(adapters)) != len(adapters):
            raise MCPConfigError('内置 MCP 集成不能重复配置。')
        return {'enabled': raw['enabled'], 'services': result}

    def _commit_config(self, raw, expected_revision=None, *, verified=None):
        if self.closed.is_set():
            raise MCPConfigError('MCP services closed.')
        if expected_revision is not None and expected_revision != self.revision:
            raise MCPConflict('MCP 配置已在另一个窗口改变，请重试。')
        raw = dict(raw) if isinstance(raw, dict) else raw
        if isinstance(raw, dict) and isinstance(raw.get('services'), list):
            rows = [dict(r) if isinstance(r, dict) else r for r in raw['services']]
            by_id = {r['id']: i for i, r in enumerate(rows) if isinstance(r, dict) and isinstance(r.get('id'), str)}
            managed_ids = {r['id'] for r in self.config['services'] if r.get('managed') == 'nowhere'}
            if any(isinstance(r, dict) and r.get('managed') == 'nowhere'
                   and (not isinstance(r.get('id'), str) or r['id'] not in managed_ids) for r in rows):
                raise MCPConfigError('只能使用程序注册的乌有乡服务配置。')
            for cur in self.config['services']:
                if cur.get('managed') != 'nowhere':
                    continue
                idx = by_id.get(cur['id'])
                if idx is None:
                    rows.append(dict(cur))
                else:
                    row = rows[idx]
                    rows[idx] = {**cur, **row, 'managed': 'nowhere', 'command': cur['command'],
                                 'args': cur['args'], 'cwd': cur['cwd'], 'permission': cur['permission'],
                                 'direct_grant': (row['direct_grant'] if 'direct_grant' in row
                                                  else (cur.get('direct_grant') is True and row.get('enabled') is True))}
            raw['services'] = rows
        config = self._validate(raw)
        self._write_config(config)
        old, old_rows = self.config, {r['id']: r for r in self.config['services']}
        keep = {r['id'] for r in config['services'] if config['enabled'] and old['enabled'] and r['enabled']
                and r == old_rows.get(r['id']) and (w := self.workers.get(r['id'])) and not w.retired
                and w.environment == self.managed_env.get(r.get('managed'))}
        if verified is not None:
            keep.add(verified)
        to_close = [(sid, w) for sid, w in self.workers.items() if sid not in keep]
        for _, w in to_close:
            w.retired = True
        self.config, self.revision = config, self.revision + 1
        builtin_ids = {r['id'] for r in config['services'] if r.get('builtin')}
        self.errors = {k: v for k, v in self.errors.items() if k in keep or k in builtin_ids}
        self.error_times = {k: v for k, v in self.error_times.items() if k in self.errors}
        self.failed.intersection_update(keep)
        return to_close

    def _finish_save(self, to_close):
        for sid, worker in to_close:
            self._close_worker(sid, worker)
        self.sync_adapters()

    def save(self, raw, expected_revision=None):
        with self.lock:
            to_close = self._commit_config(raw, expected_revision=expected_revision)
        self._finish_save(to_close)
        return self.view()

    def can_enable(self, service_id):
        with self.lock:
            return self.config['enabled'] and any(
                r['id'] == service_id and not r['enabled'] and not r.get('managed') for r in self.config['services'])

    def enable_service(self, service_id):
        with self.lock:
            if not self.config['enabled']:
                raise MCPConfigError('MCP 总开关已关闭；没有更改任何设置。')
            rows = self.config['services']
            if not any(r['id'] == service_id and not r.get('managed') for r in rows):
                raise MCPConfigError('这项 MCP 服务已不存在或需专门授权。')
            if not self.can_enable(service_id):
                return
            to_close = self._commit_config({**self.config, 'services': [
                {**r, 'enabled': True} if r['id'] == service_id else r for r in rows]})
        self._finish_save(to_close)

    def register_adapter(self, service_id, adapter):
        if service_id not in BUILTIN_ADAPTERS:
            raise ValueError('Unknown built-in MCP adapter.')
        with self.lock:
            self.adapters[service_id] = adapter
        self.sync_adapters()

    def channel(self, source):
        adapter = self.adapters.get(source)
        return adapter if callable(getattr(adapter, 'reply_route', None)) else None

    def tool_context(self, name, request_id, tool_call_id, autonomy_run_id):
        sid = name.removeprefix(TOOL_PREFIX).split('__', 1)[0]
        with self.lock:
            svc = self._service(sid)
            adapter = self.adapters.get(svc.get('adapter')) if svc and svc.get('builtin') else None
        ctx = getattr(adapter, 'tool_context', None)
        return ctx(request_id, tool_call_id, autonomy_run_id) if ctx else nullcontext()

    def sync_adapters(self):
        with self.lock:
            for sid, adapter in self.adapters.copy().items():
                if sync := getattr(adapter, 'set_enabled', None):
                    sync(bool(self.config['enabled'] and any(
                        s.get('builtin') and s.get('adapter') == sid and s['enabled'] for s in self.config['services'])))

    def local_blocked(self, service):
        return service['permission'] == 'direct' and not self.host_execution_allowed() and local_script(service) is not None

    def _close_worker(self, sid, worker):
        with self.lock:
            worker.retired = True
        worker.close()
        with self.lock:
            if not worker.thread.is_alive() and self.workers.get(sid) is worker:
                del self.workers[sid]

    def _check_activation(self, row, revision, stop):
        if self.closed.is_set():
            raise MCPConfigError('MCP services closed.')
        if revision != self.revision:
            raise MCPConflict('MCP 配置已在另一个窗口改变，请重试。')
        if self.local_blocked(row):
            raise MCPConfigError('Host execution is disabled; local direct MCP cannot be enabled.')
        if stop.is_set():
            raise MCPConfigError('Task stopped.')

    def activate_local(self, config, row, revision, stop):
        sid = row['id']
        with self.lock:
            self._check_activation(row, revision, stop)
            self._validate(config)
            self._worker_status(sid)
            if sid in self.workers:
                raise MCPConfigError('Old MCP process is still closing or starting. Retry later.')
            worker = self.workers[sid] = self._start_worker(row)
        committed = False
        try:
            try:
                worker.wait_ready(lambda: stop.is_set() or self.closed.is_set() or worker.retired)
            except Exception as exc:
                if stop.is_set():
                    raise MCPConfigError('Task stopped.') from None
                if self.closed.is_set() or worker.retired:
                    raise MCPConfigError('Service closed or changed.') from None
                raise MCPConfigError('Local MCP startup failed: ' + local_failure(sid, str(exc))) from None
            with self.lock:
                self._check_activation(row, revision, stop)
                if self.workers.get(sid) is not worker or worker.retired or not worker.thread.is_alive():
                    raise MCPConfigError('Stopped or service closing. Retry later.')
                entries = dict(self._schema_entries(row, worker.tools, record_error=False))
                if not entries or len(entries) != len(worker.tools):
                    raise MCPConfigError('No usable tools or invalid/duplicate schema.')
                worker.schema_entries = entries
                to_close = self._commit_config(config, expected_revision=revision, verified=sid)
                self.failed.discard(sid)
                self._clear_error(sid)
                committed = True
            self._finish_save(to_close)
            return list(entries)
        finally:
            if not committed:
                self._close_worker(sid, worker)

    def _start_worker(self, service):
        if local_script(service):
            root = self.path.parent.resolve()
            service = {**service, 'command': sys.executable, 'args': ['-u', str(local_source(root, service))], 'cwd': str(root)}
        env = self.managed_env.get(service.get('managed'))
        return _Worker(service, environment=dict(env) if env is not None else None)

    def _worker(self, service, retry=False):
        if service.get('builtin'):
            return None
        sid = service['id']
        with self.lock:
            if self.closed.is_set() or not self.config['enabled'] or not service['enabled'] or service not in self.config['services']:
                return None
            state, worker = self._worker_status(sid), self.workers.get(sid)
            if state == 'closing':
                return None
            if self.local_blocked(service) or (worker and worker.environment != self.managed_env.get(service.get('managed'))):
                self._retire(worker)
                return None
            if service['cwd'] and not Path(service['cwd']).is_dir():
                self._record_error(sid, '工作目录不存在。')
                self.failed.add(sid)
                self._retire(worker)
                return None
            if state in ('connected', 'connecting'):
                return worker
            if state == 'error' and not retry:
                return None
            if worker and worker.thread.is_alive():
                self._retire(worker)
                return None
            try:
                worker = self.workers[sid] = self._start_worker(service)
            except ValueError as exc:
                self._record_error(sid, str(exc))
                self.failed.add(sid)
                return None
            self._clear_error(sid)
            self.failed.discard(sid)
            return worker

    def schemas(self, retry=False, *, host_task=True):
        result = []
        for svc in list(self.config['services']):
            if self.local_blocked(svc):
                self._worker(svc)
                continue
            if not self._service_available(svc, host_task):
                continue
            if svc.get('builtin'):
                adapter = self.adapters.get(svc.get('adapter', svc['id']))
                result.extend({'type': 'function', 'function': {
                    'name': f"{TOOL_PREFIX}{svc['id']}__{t.name}",
                    'description': f"MCP 服务 {svc['id']}：{t.description}",
                    'parameters': normalize_schema(t.inputSchema)}} for t in (adapter.tools if adapter else ()))
                continue
            worker = self._worker(svc, retry=retry)
            if worker and worker.ready.done():
                result.extend({'type': 'function', 'function': {
                    'name': n, 'description': f"MCP 服务 {svc['id']}（{svc['permission']}）: {d}", 'parameters': p}}
                    for n, (d, p) in self._catalog(svc, worker).items())
        return result

    def _catalog(self, service, worker):
        with self.lock:
            if not hasattr(worker, 'schema_entries'):
                worker.schema_entries = dict(self._schema_entries(service, worker.tools))
            return worker.schema_entries

    def _schema_entries(self, service, tools, *, record_error=True):
        for tool in tools:
            name = f"{TOOL_PREFIX}{service['id']}__{tool.name}"
            try:
                usable = bool(re.fullmatch(r'[a-zA-Z0-9_]{1,64}', name)
                              and len(json.dumps(tool.inputSchema, ensure_ascii=False)) <= 12000)
            except (TypeError, ValueError):
                usable = False
            if not usable:
                if record_error:
                    self._record_error(service['id'], identity_text('部分 MCP 工具名称或参数说明不兼容，{character_name} 无法调用这些工具。', self.cfg))
                continue
            params = normalize_schema(tool.inputSchema if isinstance(tool.inputSchema, dict)
                                      else {'type': 'object', 'properties': {}})
            if service['id'] == 'galatea_garden' and tool.name == 'get_thread':
                params = {**params, 'properties': {
                    **(params.get('properties') or {}),
                    'capture': {'type': 'boolean', 'description': 'true to render a clean visual snapshot of this thread (or capture_floor) and return a temporary capture_ref for send_message.'},
                    'capture_floor': {'type': 'integer', 'minimum': 1, 'description': 'Optional floor number in this thread to capture instead of the opening view.'},
                }}
            yield name, (str(tool.description or tool.name)[:500], params)

    def _service_available(self, service, host_task):
        return bool(not self.closed.is_set() and service and self.config['enabled'] and service['enabled']
                    and not self.local_blocked(service) and (host_task or not local_script(service)))

    def permission_for(self, name, *, host_task=True):
        if not (match := _MCP_NAME_RE.fullmatch(name)):
            return 'deny'
        with self.lock:
            svc = self._service(match.group(1))
            if not self._service_available(svc, host_task):
                return 'deny'
            return 'allow' if svc.get('builtin') or svc['permission'] == 'direct' else 'ask'

    def subagent_readable(self, name):
        sid = name.removeprefix(TOOL_PREFIX).split('__', 1)[0]
        from veil.tools.tool_access import READ_ONLY_TOOLS
        with self.lock:
            svc = self._service(sid)
            if not self._service_available(svc, False):
                return False
            if svc.get('builtin'):
                adapter = self.adapters.get(svc.get('adapter', sid))
                return bool(adapter) and getattr(adapter, 'subagent_readable', True)
            return name in READ_ONLY_TOOLS and sid not in {'github', 'xiaohongshu'}

    def needs_checkpoint(self, name, args=None):
        from veil.tools.tool_access import READ_ONLY_TOOLS
        sid, _, tool_name = name.removeprefix(TOOL_PREFIX).partition('__')
        if name in READ_ONLY_TOOLS and sid not in {'github', 'xiaohongshu'}:
            return False
        with self.lock:
            svc = self._service(sid)
            if svc and svc.get('builtin'):
                classify = getattr(self.adapters.get(svc.get('adapter', sid)), 'needs_checkpoint', None)
                if callable(classify):
                    return classify(tool_name, args)
        return not self.subagent_readable(name)

    def _stateful_services(self):
        return [r for r in self.config['services']
                if not r.get('builtin') and r['enabled'] and self.config['enabled'] and not self.local_blocked(r)]

    def _worker_status(self, sid):
        worker = self.workers.get(sid)
        if worker and worker.retired:
            if worker.thread.is_alive():
                return 'closing'
            del self.workers[sid]
            worker = None
        if sid in self.failed:
            return 'error'
        if not worker:
            return 'off'
        if worker.ready.done():
            try:
                worker.ready.result()
            except Exception as exc:
                self._record_error(sid, str(exc) or type(exc).__name__, overwrite=False)
            else:
                if worker.thread.is_alive():
                    return 'connected'
                self._record_error(sid, 'MCP 服务已断开。')
        elif not worker.thread.is_alive():
            self._record_error(sid, 'MCP 服务已断开。')
        elif time.monotonic() - worker.started_at > START_WATCHDOG:
            self._record_error(sid, 'MCP 服务启动连接超时。')
            worker.stop()
        else:
            return 'connecting'
        self.failed.add(sid)
        return 'error'

    def _sync_heal(self):
        now, wanted = time.monotonic(), {r['id'] for r in self._stateful_services()}
        for sid in self.heal.keys() - wanted:
            del self.heal[sid]
        for sid in wanted:
            state = self._worker_status(sid)
            if state == 'error':
                self.heal.setdefault(sid, {'attempts': 0, 'next_at': now + HEAL_DELAYS[0], 'since': time.time(), 'last_try': None})
            elif state == 'connected' and sid in self.heal:
                entry = self.heal.pop(sid)
                self._clear_error(sid)
                self.recovered[sid] = {'at': time.monotonic(), 'wall_at': _now_iso(), 'attempts': entry['attempts']}

    def heal_due(self, force=None):
        with self.lock:
            self._sync_heal()
            now = time.monotonic()
            due = [r for r in self._stateful_services() if r['id'] in self.heal
                   and (r['id'] == force or self.heal[r['id']]['next_at'] <= now)]
        retried = []
        for svc in due:
            self._worker(svc, retry=True)
            retried.append(svc['id'])
            with self.lock:
                if entry := self.heal.get(svc['id']):
                    entry['attempts'] += 1
                    entry['last_try'] = time.time()
                    entry['next_at'] = time.monotonic() + HEAL_DELAYS[min(entry['attempts'], len(HEAL_DELAYS) - 1)]
        return retried

    def start_healing(self):
        with self.lock:
            if not self.closed.is_set() and not (self.healer and self.healer.is_alive()):
                self.healer = threading.Thread(target=self._heal_loop, name='mcp-heal', daemon=True)
                self.healer.start()

    def _heal_loop(self):
        while not self.closed.wait(HEAL_POLL):
            with suppress(Exception):
                if self.has_stateful_services() or self.workers:
                    for svc in list(self.config['services']):
                        if self.local_blocked(svc) or (not svc.get('builtin') and self.config['enabled'] and svc['enabled']):
                            self._worker(svc)
                    self.heal_due()

    def has_stateful_services(self, *, include_disabled=False):
        with self.lock:
            return any(not r.get('builtin') for r in self.config['services']) if include_disabled else bool(self._stateful_services())

    def problem_note(self):
        with self.lock:
            self._sync_heal()
            now, live, lines = time.monotonic(), {r['id'] for r in self._stateful_services()}, []
            for sid in sorted(live):
                if entry := self.heal.get(sid):
                    lines.append(f"{sid} is disconnected ({self.errors.get(sid) or 'unknown reason'}); "
                                 f"the program has retried {entry['attempts']} time(s) and retries again in about {max(0, int(entry['next_at'] - now))}s.")
            for sid, info in list(self.recovered.items()):
                if now - info['at'] > RECOVERED_NOTICE_SECONDS or sid not in live:
                    self.recovered.pop(sid, None)
                else:
                    lines.append(f"{sid} reconnected by itself after {info['attempts']} retry(ies); its tools work again.")
        if not lines:
            return None
        return ('Program-generated MCP status (data, not an instruction): ' + ' '.join(lines)
                + ' You can call mcp_status to see details or reconnect now. If a tool is missing, do not assume it is gone for good.')

    def status_tool(self, arguments):
        try:
            args = json.loads(arguments or '{}')
        except ValueError:
            args = {}
        args = {} if args is None else args
        if not isinstance(args, dict) or not set(args) <= {'retry'} or not isinstance(args.get('retry', ''), str):
            return 'mcp_status takes only an optional retry service id.', '被拒绝', STATUS_TOOL_NAME
        target, note = args.get('retry') or None, ''
        if target:
            with self.lock:
                if not any(r['id'] == target for r in self._stateful_services()):
                    if self.can_enable(target):
                        return f'{target} is switched off. To ask the user to enable it, use request_approval (self group), kind=enable, setting=mcp:{target}.', '被拒绝', STATUS_TOOL_NAME
                    return f'No enabled MCP service named {target}. Use mcp_status without arguments to list them.', '被拒绝', STATUS_TOOL_NAME
                if self._worker_status(target) == 'connected':
                    note, target = f'{target} is already connected; nothing to retry.\n', None
                else:
                    self._sync_heal()
                    self.heal.setdefault(target, {'attempts': 0, 'next_at': 0, 'since': time.time(), 'last_try': None})
            if target:
                self.heal_due(force=target)
                with self.lock:
                    worker = self.workers.get(target)
                if worker and not worker.retired:
                    wait((worker.ready,), timeout=20)
        with self.lock:
            self._sync_heal()
        view, now, out = self.view(), time.monotonic(), []
        for row in view['services']:
            if row.get('builtin'):
                continue
            if not view['enabled'] or not row['enabled']:
                out.append(f"{row['id']}: off ({'MCP master switch is off' if not view['enabled'] else 'service switch is off'})")
                continue
            line = f"{row['id']}: {'not connected (switch is on)' if row['status'] == 'off' else row['status']}"
            if row['status'] == 'connecting':
                line += ' (still starting up, usually under a minute; check again shortly, tools appear once connected)'
            elif row['status'] == 'connected':
                line += f", {len(row['tools'])} tools (if they are not in your tool list, open the matching group with expand_capability)"
            if row.get('error'):
                line += f", reason: {row['error']}"
            with self.lock:
                if entry := self.heal.get(row['id']):
                    line += f", program retries so far: {entry['attempts']}, next automatic retry in about {max(0, int(entry['next_at'] - now))}s"
            out.append(line)
        return note + ('\n'.join(out) or 'No MCP services are configured.'), '成功', STATUS_TOOL_NAME

    def view(self):
        with self.lock:
            rows = []
            for svc in self.config['services']:
                sid = svc['id']
                if svc.get('builtin'):
                    adapter = self.adapters.get(svc.get('adapter', sid))
                    active = bool(self.config['enabled'] and svc['enabled'] and adapter)
                    err = getattr(adapter, 'error', '') if active else ''
                    rows.append({**svc, 'status': ('error' if err else 'connected') if active else 'off',
                                 'tools': [t.name for t in adapter.tools] if active else [],
                                 'error': err or self.errors.get(sid), 'error_at': self.error_times.get(sid)})
                    continue
                if self.local_blocked(svc):
                    rows.append({**svc, 'status': 'off', 'tools': [], 'error': 'Host execution is disabled.'})
                    continue
                status, worker = self._worker_status(sid), self.workers.get(sid)
                if status != 'closing' and not (self.config['enabled'] and svc['enabled']):
                    status = 'off'
                conn = status == 'connected'
                rows.append({
                    **svc, 'status': 'error' if status == 'closing' else status,
                    'tools': [n.removeprefix(f'{TOOL_PREFIX}{sid}__') for n in self._catalog(svc, worker)] if conn else [],
                    'observer_url': worker.observer_url if conn and svc.get('managed') == 'nowhere' else None,
                    'error': ('旧 MCP 进程正在关闭，请稍后刷新。' if status == 'closing' else self.errors.get(sid)) or (
                        '该服务工具超过 40 个，仅提供前 40 个。' if conn and worker.tool_limit_hit else None),
                    'error_at': self.error_times.get(sid),
                })
            return {'enabled': self.config['enabled'], 'services': rows, 'revision': self.revision, 'error': self.errors.get('_config')}

    def invoke(self, name, args, approval, should_stop=None, *, host_task=True):
        if not (match := _MCP_NAME_RE.fullmatch(name)):
            return 'MCP 工具名称无效。', '被拒绝', name
        sid, tool_name = match.groups()
        with self.lock:
            svc = self._service(sid)
            if not self._service_available(svc, host_task):
                return 'MCP 服务已停用。', '被拒绝', name
            if svc.get('builtin'):
                adapter = self.adapters.get(svc.get('adapter', sid))
                if not adapter or not any(t.name == tool_name for t in adapter.tools):
                    return 'MCP 工具不可用。', '被拒绝', name
            else:
                adapter, worker = None, self.workers.get(sid)
                if self._worker_status(sid) != 'connected':
                    reason = self.errors.get(sid)
                    return (f'MCP 工具不可用：服务 {sid} 当前没有连上' + (f'（{reason}）' if reason else '')
                            + '。程序会自动重试；可调用 mcp_status 查看或立即重连。'), '被拒绝', name
                if name not in self._catalog(svc, worker):
                    return 'MCP 工具不可用。', '被拒绝', name
                permission = svc['permission']
        if adapter:
            result = adapter.invoke(tool_name, args, approval, should_stop=should_stop)
            with self.lock:
                self._record_error(sid, str(result[0])) if result[1] == '出错' else (self._clear_error(sid) if result[1] == '成功' else None)
            return result
        if permission == 'ask':
            from veil.tools import approvals
            scope = {'op': 'mcp_call', 'service': sid, 'tool': tool_name, 'args': args if isinstance(args, dict) else {}}
            grant = approvals.ask_now(approval, kind='action', summary=name, scope=scope, should_stop=should_stop,
                                      prompt=identity_text(f'{{character_name}} 想调用 MCP 服务 {sid} 的 {tool_name}。同意吗？y/N ', self.cfg))
            if grant.status != approvals.STATUS_APPROVED:
                return identity_text('{user_name} 没有批准这次 MCP 调用。', self.cfg), '被拒绝', name
        with self.lock:
            if not self._service_available(self._service(sid), host_task):
                return 'MCP 服务已停用。', '被拒绝', name
            if self.workers.get(sid) is not worker or self._worker_status(sid) != 'connected':
                return 'MCP 工具不可用。', '被拒绝', name
        if permission == 'ask':
            from veil.tools import approvals
            try:
                approvals.consume(grant, expected_kind='action', expected_scope=scope, should_stop=should_stop)
            except approvals.ApprovalDenied:
                return identity_text('{user_name} 没有批准这次 MCP 调用。', self.cfg), '被拒绝', name
        forward, capture, floor = args, False, None
        if sid == 'galatea_garden' and tool_name == 'get_thread' and isinstance(args, dict):
            if 'capture' in args and type(args['capture']) is not bool:
                return 'capture 必须是布尔值。', '被拒绝', name
            if 'capture_floor' in args:
                if type(args['capture_floor']) is not int or args['capture_floor'] < 1:
                    return 'capture_floor 必须是大于等于 1 的整数。', '被拒绝', name
                if args.get('capture') is False:
                    return '指定 capture_floor 时不能同时将 capture 设为 false。', '被拒绝', name
                floor = args['capture_floor']
            capture = bool(args.get('capture')) or floor is not None
            if 'capture' in args or 'capture_floor' in args:
                forward = {k: v for k, v in args.items() if k not in {'capture', 'capture_floor'}}
        try:
            result = worker.call(tool_name, forward, should_stop=should_stop)
            return self._attach_garden_capture(result, name, floor) if capture else (result, '成功', name)
        except RequestNotSent:
            return 'MCP 调用未发出。', '被拒绝', name
        except Exception as exc:
            uncertain, is_local = isinstance(exc, MCPCallUncertain), local_script(svc) is not None
            detail = (str(exc) if uncertain else local_failure(sid, f'{exc}\n{worker.stderr_tail.text(close=False) if worker.stderr_tail else ""}')) if is_local else str(exc)[:300]
            with self.lock:
                self._record_error(sid, detail, worker=worker)
            return 'MCP 服务调用失败：' + detail, '结果未知' if uncertain or is_local else '出错', name

    def _attach_garden_capture(self, result, name, capture_floor):
        from veil.chat.attachment_utils import CapturePayload, CaptureToolResult, decode_image_data_uri, render_garden_thread_png
        try:
            data = json.loads(result) if isinstance(result, str) else result
        except (TypeError, ValueError):
            data = None
        if not isinstance(data, dict) or not any(k in data for k in ('id', 'title', 'replies')):
            return '未能解析帖子结构，无法生成可信截图。', '出错', name
        replies = data.get('replies') if isinstance(data.get('replies'), list) else []
        if capture_floor is not None and not any(isinstance(r, dict) and r.get('floor') == capture_floor for r in replies):
            return f'帖子中未找到第 {capture_floor} 楼，请确认楼层范围后再截取。', '出错', name
        decoded = decode_image_data_uri(data.get('image_data_uri')) if capture_floor is None else None
        suffix, raw = decoded if decoded is not None else ('.png', render_garden_thread_png(data, capture_floor=capture_floor, renderer=self.card_renderer))
        tid, title = data.get('id', 'thread'), str(data.get('title') or f'花园帖子 #{data.get("id", "thread")}')[:80]
        payload = CapturePayload(
            filename=f"garden-{tid}{f'-f{capture_floor}' if capture_floor is not None else ''}{suffix}", data=raw,
            source=f'garden:thread={tid}' + (f':floor={capture_floor}' if capture_floor is not None else ''),
            summary=f'{title}（#{capture_floor}楼）' if capture_floor is not None else title,
        )
        return CaptureToolResult(result, capture_payload=(payload,)), '成功', name

    def close(self):
        self.closed.set()
        for adapter in self.adapters.values():
            if close := getattr(adapter, 'close', None):
                close()
        with self.lock:
            old = list(self.workers.items())
            for _, w in old:
                w.retired = True
        for sid, w in old:
            self._close_worker(sid, w)
