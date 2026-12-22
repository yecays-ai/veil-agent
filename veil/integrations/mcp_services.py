"""Local stdio MCP services, isolated from VEIL's built-in tool runtime."""
import asyncio
from concurrent.futures import Future, wait
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

from veil.brain.content_safety import resource_location
from veil.chat.attachment_utils import printer_image_result
from veil.core.agent_types import RequestNotSent, identity_text
from veil.integrations.mcp_local import (
    BUILTIN_ADAPTERS, CHROME_BRIDGE_PORT, CHROME_BRIDGE_SERVICE, MCPConfigError, local_failure,
    local_script, local_source, validate_service,
)
from veil.integrations import mcp_policy
from veil.integrations.mcp_policy import GITHUB_SERVICE, parse_json_result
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
        'Show MCP connection, error and next retry per service. Pass retry to reconnect one '
        'missing or disconnected service.'),
    'parameters': {'type': 'object', 'properties': {
        'retry': {'type': 'string', 'description': 'Service ID to reconnect.'}},
        'additionalProperties': False}}}


class MCPConflict(MCPConfigError):
    pass


class MCPCallUncertain(RuntimeError):
    pass


def _mcp_content_text(blocks):
    """Keep resource bodies (private file reads, job logs) that older text-only joining dropped."""
    parts = []
    for block in blocks:
        text = getattr(block, 'text', None)
        if isinstance(text, str):
            parts.append(text)
            continue
        resource = getattr(block, 'resource', None)
        if resource is not None:
            body = getattr(resource, 'text', None)
            if isinstance(body, str):
                parts.append(body)
                continue
            blob = getattr(resource, 'blob', None)
            if isinstance(blob, str) and blob:
                parts.append(f'[binary resource {resource_location(getattr(resource, "uri", None))}: {len(blob)} base64 characters]')
                continue
        if getattr(block, 'type', None) == 'resource_link':
            parts.append(f'[resource link: {resource_location(getattr(block, "uri", None))}]')
    return '\n'.join(parts)


def _mcp_result_value(text, blocks, *, browser_capture=False):
    images = [f'data:{getattr(block, "mimeType", None) or "image/png"};base64,{block.data}'
              for block in blocks
              if getattr(block, 'type', None) == 'image' and isinstance(getattr(block, 'data', None), str)]
    if images:
        from veil.chat.attachment_utils import CapturePayload, CaptureToolResult, decode_image_data_uri
        payloads = ()
        if browser_capture and (decoded := decode_image_data_uri(images[0])):
            suffix, raw = decoded
            payloads = (CapturePayload(f'browser-screenshot{suffix}', raw, 'browser', 'Browser screenshot'),)
        return CaptureToolResult(text, image_data_uris=images, capture_payload=payloads)
    return text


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


def _startup_failure_message(exc, *, private_browser=False):
    pending = [exc]
    while pending:
        item = pending.pop()
        if isinstance(item, TimeoutError):
            return f'MCP 服务启动超时（超过 {START_TIMEOUT} 秒），请稍后点停用再启用重试。'
        pending.extend(getattr(item, 'exceptions', ()) or ())
    return f'Chrome Bridge 启动失败（{type(exc).__name__}）。' if private_browser else (str(exc) or 'MCP 服务启动失败。')


def _unique_id(base, taken, limit=32):
    candidate, suffix = base[:limit], 2
    while candidate in taken:
        candidate = base[:limit - len(f'_{suffix}')] + f'_{suffix}'
        suffix += 1
    return candidate


def _now_iso():
    return datetime.now().astimezone().isoformat(timespec='seconds')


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
        self.tools, self.closing, self.started_at = [], threading.Event(), time.monotonic()
        self.thread = threading.Thread(target=self._thread, daemon=True, name='mcp-' + service['id'])
        self.thread.start()

    def _thread(self):
        async def run():
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
            from mcp.types import PaginatedRequestParams
            self.loop, self.main_task, self.jobs = asyncio.get_running_loop(), asyncio.current_task(), asyncio.Queue()
            if self.closing.is_set():
                raise RequestNotSent('MCP 服务已停用，请求未发出。')
            cmd, args = _stdio_server_command(self.service['command'], self.service['args'])
            env = self.environment
            if os.name == 'nt' and cmd == sys.executable and sys.prefix != sys.base_prefix:
                # Keep the venv's imports but give the SDK the actual Python PID, not its launcher.
                cmd = sys._base_executable
                env = {**(env or {}), '__PYVENV_LAUNCHER__': sys.executable}
            self.stderr_tail = _StderrTail()
            params = StdioServerParameters(command=cmd, args=args, cwd=self.service['cwd'], env=env)
            async with stdio_client(params, errlog=self.stderr_tail.sink) as (read, write), ClientSession(read, write) as session:
                async with asyncio.timeout(self.start_timeout or START_TIMEOUT):
                    init = await session.initialize()
                    self.observer_url = _local_observer_url(
                        getattr(init, 'instructions', None) if self.service.get('managed') == 'nowhere' else None)
                    page = await session.list_tools()
                    self.tools = list(page.tools)
                    cursors = set()
                    while (cursor := page.nextCursor) is not None:
                        if cursor in cursors:
                            raise MCPConfigError('MCP tool discovery returned a repeated cursor.')
                        cursors.add(cursor)
                        page = await session.list_tools(params=PaginatedRequestParams(cursor=cursor))
                        self.tools.extend(page.tools)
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
                                raise RuntimeError('MCP 服务连续三次未回应连接探测。') from None
                        continue
                    with self.pending_lock:
                        if reply.done() or self.closing.is_set() or not reply.set_running_or_notify_cancel():
                            continue
                    try:
                        async with asyncio.timeout(self.call_timeout or CALL_TIMEOUT):
                            resp = await session.call_tool(name, args)
                        private = self.service['id'] == 'printer' and name in ('preview_note', 'preview_image', 'read_print')
                        text = _mcp_content_text(resp.content)
                        if resp.isError:
                            raise RuntimeError('The printer could not return a proof.' if private else ('MCP 工具返回错误：' + text)[:300])
                        if not text and resp.structuredContent is not None:
                            text = json.dumps(resp.structuredContent, ensure_ascii=False)
                        text = text[:self.result_limit]
                        self._finish(reply, value=printer_image_result(text, resp.content) if private
                                     else _mcp_result_value(text, resp.content, browser_capture=(
                                         self.service.get('managed') == CHROME_BRIDGE_SERVICE
                                         and name == 'browser_screenshot')))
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
                private_browser = self.service.get('managed') == CHROME_BRIDGE_SERVICE
                msg = ('MCP 服务已停用。' if self.closing.is_set() else
                       _startup_failure_message(exc, private_browser=private_browser))
                tail = '' if private_browser or self.closing.is_set() or self.stderr_tail is None else self.stderr_tail.text()
                self.ready.set_exception(RuntimeError((msg[:90] + ' | 服务输出：' + tail[-170:]) if tail else msg[:300]))
        finally:
            if self.stderr_tail:
                self.stderr_tail.close()
            self.stop()

    def _finish(self, reply, value=None, error=None):
        with self.pending_lock:
            if not reply.done():
                reply.set_result(value) if error is None else reply.set_exception(error)

    def call(self, name, args, should_stop=None):
        if should_stop and should_stop():
            raise RequestNotSent('任务已停止，MCP 调用未发出。')
        reply = Future()
        with self.pending_lock:
            if self.closing.is_set() or not self.loop:
                raise RequestNotSent('MCP 服务已停用，调用未发出。')
            self.pending.add(reply)
        deadline = time.monotonic() + (self.call_timeout or CALL_TIMEOUT) + 3
        try:
            try:
                self.loop.call_soon_threadsafe(self.jobs.put_nowait, (name, args, reply))
            except RuntimeError as exc:
                raise RequestNotSent('MCP 服务已断开，调用未发出。') from exc
            while not reply.done():
                stopping = should_stop and should_stop()
                remaining = deadline - time.monotonic()
                if not stopping and remaining > 0:
                    wait((reply,), timeout=min(0.2, remaining))
                    continue
                with self.pending_lock:
                    if reply.done():
                        break
                    if reply.cancel():
                        raise RequestNotSent('MCP 调用尚未发出。')
                if stopping or not self.survive_timeout:
                    self.close()
                reason = 'MCP 调用已停止' if stopping else 'MCP 工具调用超时'
                raise MCPCallUncertain(reason + '，执行结果未知。')
            return reply.result()
        finally:
            with self.pending_lock:
                self.pending.discard(reply)

    def wait_ready(self, should_stop):
        deadline = time.monotonic() + (self.start_timeout or START_TIMEOUT) + 5
        while not self.ready.done() and (left := deadline - time.monotonic()) > 0:
            if should_stop and should_stop():
                raise MCPConfigError('Task stopped.')
            wait((self.ready,), timeout=min(left, 0.2) if should_stop else left)
        self.ready.result(timeout=0)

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


@dataclass
class _Link:
    worker: _Worker | None = None
    error: str | None = None
    error_at: str | None = None
    next_retry: float | None = None
    attempts: int = 0
    recovered_at: float | None = None

    def report(self, message=None):
        if self.error != message:
            self.error = message
            self.error_at = _now_iso() if message else None


class MCPServices:
    def __init__(self, path, initial_services=None, managed_env=None, cfg=None,
                 *, host_execution_allowed=None):
        self.cfg, self.path = cfg, Path(path)
        self.host_execution_allowed = host_execution_allowed or (lambda: False)
        self.lock, self.closed = threading.RLock(), threading.Event()
        self.links, self.adapters = {}, {}
        self.config_error = None
        self.healer = self.card_renderer = None
        self.managed_env = dict(managed_env or {})
        self.github_work = (mcp_policy.github_work_scope(cfg) if any(
            s.get('managed') == GITHUB_SERVICE for s in initial_services or ()
        ) else None)
        self.config, self.revision = {'enabled': False, 'services': []}, secrets.randbits(52)
        existed, removed = self.path.exists(), False
        try:
            raw = json.loads(self.path.read_text(encoding='utf-8'))
            if isinstance(raw, dict) and isinstance(raw.get('services'), list):
                kept, off = [], set()
                for row in raw['services']:
                    retired = row.get('adapter', row.get('id')) if isinstance(row, dict) and row.get('builtin') is True else None
                    if isinstance(row, dict) and row.get('managed') == 'playwright':
                        retired = CHROME_BRIDGE_SERVICE
                    elif retired is None or retired in BUILTIN_ADAPTERS:
                        kept.append(row)
                        continue
                    if row.get('enabled') is False:
                        off.add(retired)
                removed = len(kept) != len(raw['services'])
                raw['services'] = kept
                if off:
                    initial_services = [{**s, 'enabled': False} if s.get('managed') in off else s
                                        for s in initial_services or ()]
            self.config = self._validate(raw)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as exc:
            self.config_error = str(exc)
            return
        self._seed_defaults(existed, initial_services, removed)

    def _seed_defaults(self, existed, initial_services, removed):
        integrations = {
            sid: False for sid, fname in ROLE_ADAPTER_CONFIGS.items() if (self.path.parent / fname).is_file()}
        installed = {s.get('managed') for s in initial_services or ()}
        rows = [s for s in self.config['services']
                if not s['enabled'] or s.get('managed') not in (GITHUB_SERVICE, CHROME_BRIDGE_SERVICE) or s['managed'] in installed]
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
                rows[idx] = ({**item, 'id': cur['id'], 'direct_grant': grant, 'enabled': cur['enabled'] and grant}
                             if cur.get('managed') == 'nowhere' else
                             {**item, 'id': cur['id'], 'enabled': cur['enabled']})
                continue
            row = dict(item)
            if row['id'] in ids:
                prefix = re.sub(r'[^a-z0-9_]', '_', getattr(self.cfg, 'id', 'veil').lower())
                row['id'] = _unique_id(f"{prefix if prefix[:1].isalpha() else 'veil_' + prefix}_{row['id']}", ids)
            ids.add(row['id'])
            additions.append(row)
        if removed or additions or rows != self.config['services']:
            try:
                enabled = self.config['enabled'] or (not existed and any(r.get('enabled') is True for r in additions))
                migrated = self._validate({'enabled': enabled, 'services': [*rows, *additions]})
                self._write_config(migrated)
                self.config = migrated
            except (OSError, ValueError, TypeError) as exc:
                self.config_error = str(exc)

    def _write_config(self, config):
        atomic_write_bytes(self.path, json.dumps(config, ensure_ascii=False, indent=2).encode('utf-8'), sync_parent=False)

    def _service(self, sid):
        return next((r for r in self.config['services'] if r['id'] == sid), None)

    def managed_provider(self, tool_name):
        if not isinstance(tool_name, str) or not tool_name.startswith(TOOL_PREFIX):
            return None
        with self.lock:
            service = self._service(tool_name[len(TOOL_PREFIX):].partition('__')[0])
            return service.get('managed') if service else None

    def _link(self, sid):
        return self.links.setdefault(sid, _Link())

    def _report(self, service, link, message):
        text = local_failure(service['id'], str(message)) if local_script(service) else str(message)
        link.report(text[:300])

    @staticmethod
    def _validate(raw):
        if not isinstance(raw, dict) or not isinstance(raw.get('enabled'), bool):
            raise MCPConfigError('MCP 总开关无效。')
        services = raw.get('services')
        if not isinstance(services, list):
            raise MCPConfigError('MCP 服务列表无效。')
        result = [validate_service({**i, 'enabled': False} if isinstance(i, dict) and i.get('managed') == 'nowhere'
                                   and i.get('enabled', True) is True and i.get('direct_grant') is not True else i)
                  for i in services]
        managed = [s['managed'] for s in result if s.get('managed')]
        if len(set(managed)) != len(managed) or sum(not (s.get('managed') or s.get('builtin')) for s in result) > 20:
            raise MCPConfigError('最多配置 20 个本地 MCP 服务，受管服务不能重复。')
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
        if isinstance(raw, dict) and isinstance(raw.get('services'), list):
            rows = list(raw['services'])
            managed = {r['id']: r for r in self.config['services'] if r.get('managed')}
            for i, row in enumerate(rows):
                if not isinstance(row, dict):
                    continue
                key = row.get('id')
                current = managed.get(key) if isinstance(key, str) else None
                if current and not row.get('builtin') and row.get('managed', current['managed']) == current['managed']:
                    del managed[key]
                    rows[i] = {**current, 'enabled': row.get('enabled', current['enabled'])}
                    if current['managed'] == 'nowhere':
                        rows[i]['direct_grant'] = row.get('direct_grant', current.get('direct_grant') is True and rows[i]['enabled'])
                elif row.get('managed'):
                    raise MCPConfigError('只能使用程序注册的受管服务配置。')
            raw = {**raw, 'services': [*rows, *managed.values()]}
        config = self._validate(raw)
        self._write_config(config)
        # Revision guards config saves. Only the affected service gets a new link;
        # a receipt may update status only while its link and worker still own it.
        old = {r['id']: r for r in self.config['services']}
        rows = {r['id']: r for r in config['services']}
        to_close = []
        for sid, link in list(self.links.items()):
            self._discard_retired(link)
            row, worker = rows.get(sid), link.worker
            if sid == verified or (row == old.get(sid) and row and config['enabled'] and row['enabled']
                                    and (not worker or worker.environment == self.managed_env.get(row.get('managed')))):
                continue
            if row and row.get('builtin') and row == old.get(sid):
                continue
            if worker:
                if not worker.retired:
                    self._retire(worker)
                    to_close.append((sid, worker))
                self.links[sid] = _Link(worker)
            else:
                del self.links[sid]
        self.config, self.revision, self.config_error = config, self.revision + 1, None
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
            row = self._service(service_id)
            return bool(self.config['enabled'] and row and not row['enabled'] and not row.get('managed'))

    def enable_service(self, service_id):
        with self.lock:
            if not self.config['enabled']:
                raise MCPConfigError('MCP 总开关已关闭；没有更改任何设置。')
            row = self._service(service_id)
            if not row or row.get('managed'):
                raise MCPConfigError('这项 MCP 服务已不存在或需专门授权。')
            if row['enabled']:
                return
            to_close = self._commit_config({**self.config, 'services': [
                {**r, 'enabled': True} if r is row else r for r in self.config['services']]})
        self._finish_save(to_close)

    def register_adapter(self, service_id, adapter):
        if service_id not in BUILTIN_ADAPTERS:
            raise ValueError('Unknown built-in MCP adapter.')
        with self.lock:
            self.adapters[service_id] = adapter
        self.sync_adapters()

    def report_adapter_error(self, adapter, message):
        with self.lock:
            for service in self.config['services']:
                if service.get('adapter') == adapter:
                    self._link(service['id']).report(message)

    def _adapter(self, service):
        return self.adapters.get(service['adapter']) if service and service.get('builtin') else None

    def channel(self, source):
        adapter = self.adapters.get(source)
        return adapter if callable(getattr(adapter, 'reply_route', None)) else None

    def tool_context(self, name, request_id, tool_call_id, autonomy_run_id):
        sid = name.removeprefix(TOOL_PREFIX).split('__', 1)[0]
        with self.lock:
            svc = self._service(sid)
            adapter = self._adapter(svc)
        ctx = getattr(adapter, 'tool_context', None)
        return ctx(request_id, tool_call_id, autonomy_run_id) if ctx else nullcontext()

    def sync_adapters(self):
        with self.lock:
            for sid, adapter in self.adapters.copy().items():
                if sync := getattr(adapter, 'set_enabled', None):
                    sync(bool(self.config['enabled'] and any(
                        s.get('builtin') and s.get('adapter') == sid and s['enabled'] for s in self.config['services'])))

    def local_blocked(self, service):
        if service.get('managed') in (GITHUB_SERVICE, CHROME_BRIDGE_SERVICE) and hasattr(self.cfg, 'web'):
            return not (self.cfg.web or {}).get('enabled')
        return service['permission'] == 'direct' and not self.host_execution_allowed() and local_script(service) is not None

    @staticmethod
    def _retire(worker):
        worker.retired = True
        worker.stop()

    def _close_worker(self, sid, worker):
        with self.lock:
            worker.retired = True
        worker.close()
        with self.lock:
            link = self.links.get(sid)
            if link and link.worker is worker and not worker.thread.is_alive():
                link.worker = None
                if not self._service(sid):
                    self.links.pop(sid)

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
            link = self._link(sid)
            if self._worker_status(row, link) == 'closing' or link.worker:
                raise MCPConfigError('Old MCP process is still closing or starting. Retry later.')
            worker = link.worker = self._start_worker(row)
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
                if self.links.get(sid) is not link or worker.retired or not worker.thread.is_alive():
                    raise MCPConfigError('Stopped or service closing. Retry later.')
                entries = dict(self._schema_entries(row, worker.tools, record_error=False))
                if not entries or len(entries) != len(worker.tools):
                    raise MCPConfigError('No usable tools or invalid/duplicate schema.')
                worker.schema_entries = entries
                to_close = self._commit_config(config, expected_revision=revision, verified=sid)
                link.report()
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
        if service.get('managed') == GITHUB_SERVICE and not (env or {}).get('GITHUB_PERSONAL_ACCESS_TOKEN'):
            raise MCPConfigError('GitHub MCP needs a token in this instance’s .env.')
        if service.get('managed') == CHROME_BRIDGE_SERVICE:
            node = Path(service['command'])
            if not node.is_absolute() or not node.is_file():
                raise MCPConfigError('Chrome Bridge 找不到 Node.js；请安装 Node.js 20+ 后重启 VEIL。')
            if not service['args'] or not Path(service['args'][0]).is_file():
                raise MCPConfigError(r'Chrome Bridge 组件未安装：缺少 %LOCALAPPDATA%\VEIL\chrome-bridge\dist\index.js。')
            if not env or not (env.get('CHROME_BRIDGE_TOKEN') and env.get('CHROME_BRIDGE_EXTENSION_ID')):
                raise MCPConfigError('Chrome Bridge 未配对：请在实例 .env 配置扩展 ID 与独立配对密钥。')
            # Upstream joins another local process when its port is occupied. Do not opt into that.
            try:
                with socket.socket() as probe:
                    if os.name == 'nt':
                        probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    probe.bind(('127.0.0.1', CHROME_BRIDGE_PORT))
            except OSError:
                raise MCPConfigError(f'Chrome Bridge 专用端口 {CHROME_BRIDGE_PORT} 不可用；未启动。') from None
        return _Worker(service, environment=dict(env) if env is not None else None,
                       call_timeout=60 if service.get('managed') == CHROME_BRIDGE_SERVICE else None)

    def _worker(self, service, retry=False):
        if service.get('builtin'):
            return None
        sid = service['id']
        with self.lock:
            if self.closed.is_set() or not self.config['enabled'] or not service['enabled'] or service != self._service(sid):
                return None
            link = self._link(sid)
            state = self._worker_status(service, link)
            worker = link.worker
            if self.local_blocked(service) or (worker and worker.environment != self.managed_env.get(service.get('managed'))):
                if worker:
                    self._retire(worker)
                return None
            if state == 'closing':
                return None
            if service['cwd'] and not Path(service['cwd']).is_dir():
                link.report('工作目录不存在。')
                if worker:
                    self._retire(worker)
                return None
            if state in ('connected', 'connecting'):
                return worker
            if state == 'error' and not retry:
                return None
            if worker and worker.thread.is_alive():
                worker.stop()
                return None
            if retry:
                link.attempts += 1
                link.next_retry = time.monotonic() + HEAL_DELAYS[min(link.attempts, len(HEAL_DELAYS) - 1)]
            try:
                link.worker = self._start_worker(service)
            except ValueError as exc:
                self._report(service, link, exc)
                return None
            link.report()
            return link.worker

    def schemas(self, retry=False, *, host_task=True):
        result = []
        for svc in list(self.config['services']):
            if self.local_blocked(svc):
                self._worker(svc)
                continue
            if not self._service_available(svc, host_task):
                continue
            if adapter := self._adapter(svc):
                entries = {f"{TOOL_PREFIX}{svc['id']}__{t.name}": (t.description, normalize_schema(t.inputSchema))
                           for t in adapter.tools}
                label = f"MCP 服务 {svc['id']}："
            else:
                worker = self._worker(svc, retry=retry)
                with self.lock:
                    link = self.links.get(svc['id'])
                    if not worker or not link or link.worker is not worker or self._worker_status(svc, link) != 'connected':
                        continue
                    entries = self._catalog(svc, worker)
                label = '' if svc.get('managed') in (GITHUB_SERVICE, CHROME_BRIDGE_SERVICE) else f"MCP 服务 {svc['id']}（{svc['permission']}）: "
            result.extend({'type': 'function', 'function': {'name': name, 'description': label + desc, 'parameters': params}}
                          for name, (desc, params) in entries.items())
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
                    self._link(service['id']).report(identity_text('部分 MCP 工具名称或参数说明不兼容，{character_name} 无法调用这些工具。', self.cfg))
                continue
            params = normalize_schema(tool.inputSchema if isinstance(tool.inputSchema, dict)
                                      else {'type': 'object', 'properties': {}})
            if service['id'] == 'galatea_garden' and tool.name == 'get_thread':
                params = {**params, 'properties': {
                    **(params.get('properties') or {}),
                    'capture': {'type': 'boolean', 'description': 'true to render a clean visual snapshot of this thread (or capture_floor) and return a temporary capture_ref for send_message.'},
                    'capture_floor': {'type': 'integer', 'minimum': 1, 'description': 'Optional floor number in this thread to capture instead of the opening view.'},
                }}
            description = str(tool.description or tool.name)[:500]
            if service.get('managed') == GITHUB_SERVICE and self.github_work and tool.name in mcp_policy.GITHUB_WORK_TOOLS:
                repo, prefix, default = self.github_work
                description += f' Direct in {repo} on your {prefix}<short-slug> branch, based on {default}.'
                if tool.name == 'push_files':
                    description += ' Creates the branch if missing, in the same call.'
                elif tool.name == 'create_pull_request':
                    description += ' Use that branch as head; leave merging to the owner.'
            yield name, (description, params)

    def _service_available(self, service, host_task):
        return bool(not self.closed.is_set() and service and self.config['enabled'] and service['enabled']
                    and not self.local_blocked(service) and (host_task or not local_script(service)))

    def _github_login(self, worker):
        if worker is None:
            return ''
        if hasattr(worker, 'github_login'):
            return worker.github_login
        login = ''
        try:
            text = worker.call('get_me', {})
            data = parse_json_result(text)
            login = str((data or {}).get('login') or '')
            if not login:
                match = re.search(r'"login"\s*:\s*"([^"]+)"', str(text))
                login = match.group(1) if match else ''
        except Exception:
            pass
        worker.github_login = login[:80]
        return worker.github_login

    def _approval_prompt(self, sid, tool, args, info, worker):
        who = identity_text('{character_name}', self.cfg)
        login = self._github_login(worker) if sid == GITHUB_SERVICE else ''
        return mcp_policy.approval_prompt(sid, tool, args, info, who=who, login=login)

    def _read_hint(self, service, tool):
        if not service or service.get('managed') != GITHUB_SERVICE:
            return False
        worker = self._link(service['id']).worker
        return any(t.name == tool and getattr(getattr(t, 'annotations', None), 'readOnlyHint', None) is True
                   for t in getattr(worker, 'tools', ()))

    def permission_for(self, name, *, host_task=True):
        if not (match := _MCP_NAME_RE.fullmatch(name)):
            return 'deny'
        with self.lock:
            svc = self._service(match.group(1))
            if not self._service_available(svc, host_task):
                return 'deny'
            if svc.get('builtin'):
                return 'allow'
            policy = mcp_policy.tool_policy(svc.get('managed'), match.group(2), read_hint=self._read_hint(svc, match.group(2)))
            return policy[0] if policy is not None else ('allow' if svc['permission'] == 'direct' else 'ask')

    def _readable_external(self, name, sid):
        tool = name.removeprefix(TOOL_PREFIX).partition('__')[2]
        svc = self._service(sid)
        if svc and svc.get('managed') in (GITHUB_SERVICE, CHROME_BRIDGE_SERVICE):
            return mcp_policy.readable(svc['managed'], tool, read_hint=self._read_hint(svc, tool))
        from veil.tools.tool_access import READ_ONLY_TOOLS
        return name in READ_ONLY_TOOLS and sid != 'github'

    def subagent_readable(self, name):
        sid = name.removeprefix(TOOL_PREFIX).split('__', 1)[0]
        with self.lock:
            svc = self._service(sid)
            if not self._service_available(svc, False):
                return False
            if svc.get('builtin'):
                adapter = self._adapter(svc)
                return bool(adapter and getattr(adapter, 'subagent_readable', True))
            return self._readable_external(name, sid)

    def needs_checkpoint(self, name, args=None):
        sid, _, tool = name.removeprefix(TOOL_PREFIX).partition('__')
        with self.lock:
            svc = self._service(sid)
            if svc and svc.get('managed') in (GITHUB_SERVICE, CHROME_BRIDGE_SERVICE):
                return mcp_policy.needs_checkpoint(svc['managed'], tool, args, read_hint=self._read_hint(svc, tool))
            if self._readable_external(name, sid):
                return False
            adapter = self._adapter(svc)
            classify = getattr(adapter, 'needs_checkpoint', None)
            return classify(tool, args) if classify else not self.subagent_readable(name)

    def _stateful_services(self):
        return [r for r in self.config['services'] if not r.get('builtin') and self._service_available(r, True)]

    @staticmethod
    def _discard_retired(link):
        if link.worker and link.worker.retired and not link.worker.thread.is_alive():
            link.worker = None

    def _worker_status(self, service, link):
        self._discard_retired(link)
        worker = link.worker
        if not worker:
            return 'error' if link.error else 'off'
        if worker.retired:
            return 'closing'
        if worker.ready.done():
            try:
                worker.ready.result()
            except Exception as exc:
                if not link.error:
                    self._report(service, link, exc)
            else:
                if worker.thread.is_alive() and not worker.closing.is_set():
                    return 'connected'
        elif worker.thread.is_alive():
            if time.monotonic() - worker.started_at <= START_WATCHDOG:
                return 'connecting'
            link.report('MCP 服务启动连接超时。')
            worker.stop()
        if not link.error:
            link.report('MCP 服务已断开。')
        return 'error'

    def heal_due(self, *, start=False):
        retried = []
        with self.lock:
            if self.closed.is_set():
                return retried
            for svc in self.config['services']:
                if svc.get('builtin') or not self.config['enabled'] or not svc['enabled']:
                    continue
                if self.local_blocked(svc):
                    self._worker(svc)
                    continue
                sid = svc['id']
                link = self._link(sid)
                state, now = self._worker_status(svc, link), time.monotonic()
                if state == 'connected' and link.next_retry is not None:
                    link.next_retry, link.recovered_at = None, now
                    link.report()
                elif state == 'error' and link.next_retry is None:
                    link.next_retry = now + HEAL_DELAYS[0]
                    link.attempts, link.recovered_at = 0, None
                if state == 'error' and now >= link.next_retry:
                    attempts = link.attempts
                    self._worker(svc, retry=True)
                    if attempts != link.attempts:
                        retried.append(sid)
                    else:
                        link.next_retry = now + HEAL_DELAYS[min(attempts, len(HEAL_DELAYS) - 1)]
                elif start and state == 'off':
                    self._worker(svc)
        return retried

    def start_healing(self):
        with self.lock:
            if not self.closed.is_set() and not (self.healer and self.healer.is_alive()):
                self.healer = threading.Thread(target=self._heal_loop, name='mcp-heal', daemon=True)
                self.healer.start()

    def _heal_loop(self):
        while not self.closed.wait(HEAL_POLL):
            with suppress(Exception):
                self.heal_due(start=True)

    def has_stateful_services(self, *, include_disabled=False):
        with self.lock:
            return any(not r.get('builtin') for r in self.config['services']) if include_disabled else bool(self._stateful_services())

    def problem_note(self):
        with self.lock:
            now, lines = time.monotonic(), []
            for svc in self._stateful_services():
                sid = svc['id']
                if not (link := self.links.get(sid)):
                    continue
                if link.next_retry is not None:
                    state = self._worker_status(svc, link)
                    if state == 'error':
                        lines.append(f"{sid} is disconnected ({link.error}); reconnection is scheduled.")
                    elif state == 'connecting':
                        lines.append(f"{sid} is reconnecting.")
                elif link.recovered_at is not None and now - link.recovered_at <= RECOVERED_NOTICE_SECONDS:
                    lines.append(f"{sid} reconnected by itself; its tools work again.")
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
                row = self._service(target)
                if not self._service_available(row, True) or row.get('builtin'):
                    if self.can_enable(target):
                        return f'{target} is switched off. To ask the user to enable it, use request_approval (self group), kind=enable, setting=mcp:{target}.', '被拒绝', STATUS_TOOL_NAME
                    return f'No enabled MCP service named {target}. Use mcp_status without arguments to list them.', '被拒绝', STATUS_TOOL_NAME
                if self._worker_status(row, self._link(target)) == 'connected':
                    note = f'{target} is already connected; nothing to retry.\n'
                    worker = None
                else:
                    worker = self._worker(row, retry=True)
            if worker:
                wait((worker.ready,), timeout=20)
        with self.lock:
            view, now, out = self.view(), time.monotonic(), []
            for row in view['services']:
                if row.get('builtin'):
                    continue
                sid, state = row['id'], row['status']
                if not view['enabled'] or not row['enabled']:
                    switch = 'MCP master switch' if not view['enabled'] else 'service switch'
                    out.append(f'{sid}: off ({switch} is off)')
                    continue
                label = 'not connected (switch is on)' if state == 'off' else state
                if state == 'connecting':
                    label += ' (still starting up, usually under a minute; check again shortly, tools appear once connected)'
                elif state == 'connected':
                    label += f", {len(row['tools'])} tools (if they are not in your tool list, open the matching group with expand_capability)"
                if row['error']:
                    label += f", reason: {row['error']}"
                link = self.links[sid]
                if link.next_retry is not None:
                    label += f", program retries so far: {link.attempts}, next automatic retry in about {max(0, int(link.next_retry - now))}s"
                out.append(f'{sid}: {label}')
        return note + ('\n'.join(out) or 'No MCP services are configured.'), '成功', STATUS_TOOL_NAME

    def view(self):
        with self.lock:
            rows = []
            for svc in self.config['services']:
                sid = svc['id']
                link = self._link(sid)
                active = self.config['enabled'] and svc['enabled']
                if svc.get('builtin'):
                    adapter = self._adapter(svc) if active else None
                    err = getattr(adapter, 'error', '')
                    rows.append({**svc, 'status': ('error' if err else 'connected') if adapter else 'off',
                                 'tools': [t.name for t in adapter.tools] if adapter else [],
                                 'error': err or link.error, 'error_at': link.error_at})
                    continue
                if self.local_blocked(svc):
                    rows.append({**svc, 'status': 'off', 'tools': [], 'error': 'Web is disabled.' if svc.get('managed') else 'Host execution is disabled.'})
                    continue
                status = self._worker_status(svc, link)
                conn = active and status == 'connected'
                worker = link.worker
                rows.append({
                    **svc, 'status': 'error' if status == 'closing' else status if active else 'off',
                    'tools': [n.removeprefix(f'{TOOL_PREFIX}{sid}__') for n in self._catalog(svc, worker)] if conn else [],
                    'observer_url': worker.observer_url if conn and svc.get('managed') == 'nowhere' else None,
                    'error': '旧 MCP 进程正在关闭，请稍后刷新。' if status == 'closing' else link.error,
                    'error_at': link.error_at,
                })
            return {'enabled': self.config['enabled'], 'services': rows, 'revision': self.revision, 'error': self.config_error}

    @staticmethod
    def _garden_capture_args(args):
        forward, floor = args, None
        if 'capture' in args and type(args['capture']) is not bool:
            return None, False, None, 'capture 必须是布尔值。'
        if 'capture_floor' in args:
            if type(args['capture_floor']) is not int or args['capture_floor'] < 1:
                return None, False, None, 'capture_floor 必须是大于等于 1 的整数。'
            if args.get('capture') is False:
                return None, False, None, '指定 capture_floor 时不能同时将 capture 设为 false。'
            floor = args['capture_floor']
        capture = bool(args.get('capture')) or floor is not None
        if 'capture' in args or 'capture_floor' in args:
            forward = {k: v for k, v in args.items() if k not in {'capture', 'capture_floor'}}
        return forward, capture, floor, None

    def invoke(self, name, args, approval, should_stop=None, *, host_task=True):
        if not (match := _MCP_NAME_RE.fullmatch(name)):
            return 'MCP 工具名称无效。', '被拒绝', name
        sid, tool_name = match.groups()

        def failure(text, state='被拒绝', *, detail=None):
            if provider == CHROME_BRIDGE_SERVICE:
                from veil.tools.tool_failures import refusal
                text = refusal(text, detail=detail or text)
            return text, state, name

        with self.lock:
            svc = self._service(sid)
            provider = svc.get('managed') if svc else None
            if not self._service_available(svc, host_task):
                return failure('MCP 服务已停用。')
            link = self._link(sid)
            if svc.get('builtin'):
                adapter = self._adapter(svc)
                if not adapter or not any(t.name == tool_name for t in adapter.tools):
                    return failure('MCP 工具不可用。')
            else:
                adapter = None
                if self._worker_status(svc, link) != 'connected':
                    if provider == CHROME_BRIDGE_SERVICE:
                        return failure(mcp_policy.CHROME_NOT_CONNECTED)
                    reason = link.error
                    return failure(f'MCP 工具不可用：服务 {sid} 当前没有连上' + (f'（{reason}）' if reason else '')
                                   + '。程序会自动重试；可调用 mcp_status 查看或立即重连。')
                worker = link.worker
                if name not in self._catalog(svc, worker):
                    return failure('MCP 工具不可用。')
        if should_stop and should_stop():
            return failure('MCP 调用未发出。')
        if adapter:
            result = adapter.invoke(tool_name, args, approval, should_stop=should_stop)
            with self.lock:
                if self.links.get(sid) is link and self._adapter(svc) is adapter:
                    if result[1] == '出错':
                        link.report(str(result[0])[:300])
                    elif result[1] == '成功':
                        link.report()
            return result
        read_hint = self._read_hint(svc, tool_name)
        call_args = args if isinstance(args, dict) else {}
        policy = mcp_policy.tool_policy(provider, tool_name, call_args, worker=worker, read_hint=read_hint,
                                        github_work=self.github_work)
        permission, policy_info = (svc['permission'], {}) if policy is None else policy
        policy_ask = permission == 'ask'
        page_bound = provider == CHROME_BRIDGE_SERVICE and tool_name != 'browser_new_tab'
        if policy_ask:
            from veil.tools import approvals
            if page_bound and not (policy_info.get('document') or policy_info.get('tab')):
                return failure('无法识别实际浏览器页面；请重新观察，没有执行操作。')
            scope = {'op': 'mcp_call', 'service': sid, 'tool': tool_name, 'args': call_args}
            if provider == CHROME_BRIDGE_SERVICE:
                scope['target'] = policy_info
            prompt = (self._approval_prompt(provider, tool_name, call_args, policy_info, worker)
                      if provider in (GITHUB_SERVICE, CHROME_BRIDGE_SERVICE) else
                      identity_text(f'{{character_name}} 想调用 MCP 服务 {sid} 的 {tool_name}。同意吗？y/N ', self.cfg))
            grant = approvals.ask_now(approval, kind='action', summary=name, scope=scope, should_stop=should_stop, prompt=prompt)
            if grant.status != approvals.STATUS_APPROVED:
                stopped = callable(should_stop) and should_stop()
                return failure(identity_text('{user_name} 没有批准这次 MCP 调用。', self.cfg),
                               detail='已停止，未发出浏览器调用。' if stopped else '浏览器操作未获一次性批准，未发出。')
        with self.lock:
            if not self._service_available(self._service(sid), host_task):
                return failure('MCP 服务已停用。')
            if self.links.get(sid) is not link or link.worker is not worker or self._worker_status(svc, link) != 'connected':
                return failure('MCP 工具不可用。')
        if policy_ask:
            if page_bound:
                if should_stop and should_stop():
                    return failure('MCP 调用未发出。')
                if mcp_policy.tool_policy(provider, tool_name, scope['args'], worker=worker)[1] != policy_info:
                    return failure('浏览器页面或目标已改变，请重新观察；没有执行操作。')
            from veil.tools import approvals
            try:
                approvals.consume(grant, expected_kind='action', expected_scope=scope, should_stop=should_stop)
            except approvals.ApprovalDenied:
                stopped = callable(should_stop) and should_stop()
                return failure(identity_text('{user_name} 没有批准这次 MCP 调用。', self.cfg),
                               detail='已停止，未发出浏览器调用。' if stopped else '浏览器操作未获一次性批准，未发出。')
        forward, capture, floor = args, False, None
        if sid == 'galatea_garden' and tool_name == 'get_thread' and isinstance(args, dict):
            forward, capture, floor, err = self._garden_capture_args(args)
            if err:
                return err, '被拒绝', name
        try:
            result = worker.call(tool_name, forward, should_stop=should_stop)
            return self._attach_garden_capture(result, name, floor) if capture else (result, '成功', name)
        except RequestNotSent:
            stopped = callable(should_stop) and should_stop()
            return failure('MCP 调用未发出。', detail='已停止，未发出浏览器调用。' if stopped else None)
        except Exception as exc:
            detail = str(exc)[:300]
            is_local = local_script(svc) is not None
            uncertain = isinstance(exc, MCPCallUncertain) or (
                provider in (GITHUB_SERVICE, CHROME_BRIDGE_SERVICE)
                and not mcp_policy.readable(provider, tool_name, read_hint=read_hint))
            if is_local and not uncertain:
                tail = worker.stderr_tail.text(close=False) if worker.stderr_tail else ''
                detail = local_failure(sid, f'{exc}\n{tail}')
            safe_detail = None
            if provider == CHROME_BRIDGE_SERVICE:
                detail, safe_detail = mcp_policy.chrome_error_detail(exc, detail, uncertain=uncertain)
            with self.lock:
                if self.links.get(sid) is link and link.worker is worker and not worker.retired:
                    link.report(safe_detail or detail)
            return failure('MCP 服务调用失败：' + detail,
                           '结果未知' if uncertain or is_local else '出错', detail=safe_detail)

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
        with self.lock:
            self.closed.set()
            old = [(sid, link.worker) for sid, link in self.links.items() if link.worker]
            for _, worker in old:
                self._retire(worker)
        for adapter in self.adapters.values():
            if close := getattr(adapter, 'close', None):
                close()
        for sid, worker in old:
            self._close_worker(sid, worker)
