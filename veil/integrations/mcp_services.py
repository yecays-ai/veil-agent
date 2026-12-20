"""Local stdio MCP services, isolated from VEIL's built-in tool runtime."""
from veil.chat.attachment_utils import printer_image_result
from veil.core.agent_types import RequestNotSent, identity_text
from veil.integrations.mcp_local import (
    MCPConfigError, NAME, local_failure, local_script, local_source, wait_for_local_worker,
)
from veil.integrations.mcp_schema import normalize_schema
import asyncio
from contextlib import nullcontext
from concurrent.futures import Future, InvalidStateError, TimeoutError as FutureTimeout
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

TOOL_PREFIX = 'mcp__'
CALL_TIMEOUT = 20
# Ticket 200: starting a bridged service (cmd -> npx -> mcp-remote -> network) can take well over 10 seconds.
START_TIMEOUT = 60
START_WATCHDOG = START_TIMEOUT + 5
# Ticket 343: a service that drops is retried by the program on this schedule (seconds; the last value repeats),
# so nobody has to click Retry while Peter is asleep or busy.
HEAL_DELAYS = (15, 60, 300, 900, 1800)
HEAL_POLL = 5
RECOVERED_NOTICE_SECONDS = 600
STATUS_TOOL_NAME = 'mcp_status'
STATUS_TOOL_SCHEMA = {'type': 'function', 'function': {
    'name': STATUS_TOOL_NAME,
    'description': ('Check your MCP connections (services such as the Galatea garden). Shows each service, whether it is '
                    'connected, the failure reason and when the program retries next. Pass retry with a service id to '
                    'reconnect it right now. Use it when an MCP tool is missing or fails with a connection problem.'),
    'parameters': {'type': 'object', 'properties': {
        'retry': {'type': 'string', 'description': 'Optional service id to reconnect now.'}},
        'additionalProperties': False}}}


def _stdio_server_command(command, args, *, windows=None, executable=None):
    if ((os.name == 'nt') if windows is None else windows) and Path(command).suffix.casefold() in {'.bat', '.cmd'}:
        python = Path(executable or sys.executable)
        pythonw = python.with_name('pythonw.exe')
        if not pythonw.is_file():
            pythonw = python
        cmd_args = ['call', command, *args]
        pieces = []
        for arg in cmd_args:
            piece = subprocess.list2cmdline([str(arg)])
            # list2cmdline only quotes spaces; cmd.exe also reads < > | & ^ outside quotes (a `<x>` argument
            # became "read input from file x"), so those get quotes too. An embedded double quote would leave
            # the quote count unbalanced, so such an argument is refused instead of guessed at.
            if any(char in str(arg) for char in '<>|&^'):
                if '"' in str(arg):
                    raise MCPConfigError('A server argument has a double quote next to a cmd.exe special '
                                         f'character: {str(arg)[:80]!r}.')
                if not piece.startswith('"'):
                    piece = '"' + piece + '"'
            pieces.append(piece)
        command_line = ' '.join(pieces)
        return str(pythonw), [str(Path(__file__).with_name('mcp_hidden_stdio.py')),
                              os.environ.get('COMSPEC', 'cmd.exe'), '/d', '/s', '/c',
                              command_line]
    return command, list(args)


def _local_observer_url(instructions):
    if not isinstance(instructions, str):
        return None
    for candidate in re.findall(r'https?://[^\s<>"\']+', instructions):
        try:
            parsed = urlsplit(candidate.rstrip('.,;。'))
            if (parsed.scheme == 'http' and parsed.hostname == '127.0.0.1'
                    and parsed.port and 1 <= parsed.port <= 65535
                    and not parsed.username and not parsed.password and parsed.path in ('', '/')
                    and not parsed.query and not parsed.fragment):
                return f'http://127.0.0.1:{parsed.port}'
        except ValueError:
            continue
    return None


BUILTIN_ADAPTERS = {'github', 'xiaohongshu', 'qq'}
ROLE_ADAPTER_CONFIGS = {'qq': 'qq-account.json'}


class MCPConflict(MCPConfigError):
    pass


class MCPCallUncertain(RuntimeError):
    pass


def _validate_service(raw):
    if isinstance(raw, dict) and raw.get('builtin') is True:
        service_id = raw.get('id')
        adapter_id = raw.get('adapter', service_id)
        if (not isinstance(service_id, str) or not NAME.fullmatch(service_id)
                or '__' in service_id or service_id.endswith('_')
                or not isinstance(adapter_id, str) or adapter_id not in BUILTIN_ADAPTERS
                or type(raw.get('enabled')) is not bool):
            raise MCPConfigError('内置 MCP 服务配置无效。')
        return {'id': service_id, 'adapter': adapter_id, 'builtin': True, 'enabled': raw['enabled'],
                'permission': 'direct', 'command': '', 'args': [], 'cwd': None}
    if not isinstance(raw, dict) or not NAME.fullmatch(str(raw.get('id', ''))) or '__' in raw.get('id', '') or raw['id'].endswith('_'):
        raise MCPConfigError('服务 ID 只能使用小写字母、数字和下划线，并以字母开头。')
    managed = raw.get('managed')
    if managed not in (None, 'nowhere'):
        raise MCPConfigError('内置服务标记无效。')
    command = raw.get('command')
    args = raw.get('args', [])
    if not isinstance(command, str) or not command.strip() or len(command) > 500 or '\x00' in command:
        raise MCPConfigError('请输入有效的本地启动命令。')
    if not isinstance(args, list) or len(args) > 30 or any(
            not isinstance(arg, str) or len(arg) > 2000 or '\x00' in arg for arg in args):
        raise MCPConfigError('启动参数必须是字符串列表。')
    cwd = raw.get('cwd') or None
    if cwd is not None and (not isinstance(cwd, str) or len(cwd) > 1000 or '\x00' in cwd):
        raise MCPConfigError('工作目录无效。')
    permission = raw.get('permission', 'ask')
    if permission not in ('ask', 'direct'):
        raise MCPConfigError('服务权限无效。')
    direct_grant = raw.get('direct_grant', False)
    if managed and type(direct_grant) is not bool:
        raise MCPConfigError('乌有乡直接调用授权状态无效。')
    if managed and raw.get('enabled', True) and not direct_grant:
        raise MCPConfigError('启用乌有乡直接调用前，必须由用户明确授权。')
    if not isinstance(raw.get('enabled', True), bool):
        raise MCPConfigError('服务开关无效。')
    result = {'id': raw['id'], 'command': command.strip(), 'args': args, 'cwd': cwd,
              'enabled': raw.get('enabled', True), 'permission': permission}
    if managed:
        result['managed'] = managed
        result['direct_grant'] = direct_grant
    return result


def _startup_failure_message(exc):
    # Ticket 200: a startup timeout surfaces as an opaque ExceptionGroup; say what happened.
    pending = [exc]
    while pending:
        item = pending.pop()
        if isinstance(item, TimeoutError):
            return f'MCP 服务启动超时（超过 {START_TIMEOUT} 秒），请稍后点停用再启用重试。'
        pending.extend(getattr(item, 'exceptions', ()) or ())
    return str(exc) or 'MCP 服务启动失败。'


class _StderrTail:
    """The last bytes a server process wrote to stderr, kept in memory (a pipe read by a thread), so a startup
    failure can say what the process complained about without any file growing."""

    def __init__(self, keep=1200):
        read_fd, write_fd = os.pipe()
        self.sink = os.fdopen(write_fd, 'wb')
        self.keep, self.data = keep, b''
        self.lock = threading.Lock()
        self.pump = threading.Thread(target=self._pump, args=(read_fd,), daemon=True)
        self.pump.start()

    def _pump(self, read_fd):
        with os.fdopen(read_fd, 'rb') as source:
            while True:
                chunk = source.read1(4096) if hasattr(source, 'read1') else source.read(4096)
                if not chunk:
                    return
                with self.lock:
                    self.data = (self.data + chunk)[-self.keep:]

    def close(self):
        try:
            self.sink.close()
        except OSError:
            pass

    def text(self):
        self.close()  # EOF for the reader once the child is gone, so its last lines have been read
        self.pump.join(0.5)
        with self.lock:
            raw = self.data
        for encoding in ('utf-8', 'gbk'):
            try:
                return ' '.join(raw.decode(encoding).split())[-400:]
            except UnicodeDecodeError:
                continue
        return ' '.join(raw.decode('utf-8', 'replace').split())[-400:]


class _Worker:
    def __init__(self, service, environment=None, *, start_timeout=None, call_timeout=None,
                 survive_timeout=False, result_limit=16000):
        self.service = service
        self.environment = environment
        self.start_timeout = start_timeout
        self.survive_timeout = survive_timeout  # a slow call fails alone instead of ending the server
        self.result_limit = result_limit        # None: keep the whole reply
        self.observer_url = None
        self.ready = Future()
        self.loop = None
        self.main_task = None
        self.jobs = None
        self.active_reply = None
        self.pending = set()
        self.pending_lock = threading.Lock()
        self.tools = []
        self.tool_limit_hit = False
        self.closing = threading.Event()
        self.stderr_tail = None
        self.call_timeout = call_timeout  # None: the module's CALL_TIMEOUT, read at call time
        self.started_at = time.monotonic()
        self.thread = threading.Thread(target=self._thread, daemon=True, name='mcp-' + service['id'])
        self.thread.start()

    def _thread(self):
        async def run():
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
            self.loop = asyncio.get_running_loop()
            self.main_task = asyncio.current_task()
            self.jobs = asyncio.Queue()
            if self.closing.is_set():
                return
            command, args = _stdio_server_command(self.service['command'], self.service['args'])
            params = StdioServerParameters(command=command, args=args,
                                            cwd=self.service['cwd'], env=self.environment)
            self.stderr_tail = _StderrTail()
            async with stdio_client(params, errlog=self.stderr_tail.sink) as (read, write):
                async with ClientSession(read, write) as session:
                    async with asyncio.timeout(self.start_timeout or START_TIMEOUT):
                        initialized = await session.initialize()
                        self.observer_url = _local_observer_url(
                            getattr(initialized, 'instructions', None)
                            if self.service.get('managed') == 'nowhere' else None)
                        discovered = (await session.list_tools()).tools
                        self.tool_limit_hit = len(discovered) > 40
                        self.tools = discovered[:40]
                    self.ready.set_result(True)
                    if self.closing.is_set():
                        return
                    missed_pings = 0
                    while True:
                        try:
                            job = await asyncio.wait_for(self.jobs.get(), timeout=2)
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
                        if job is None:
                            break
                        name, args, reply = job
                        with self.pending_lock:
                            if reply.done() or self.closing.is_set() or not reply.set_running_or_notify_cancel():
                                continue
                            self.active_reply = reply
                        try:
                            async with asyncio.timeout(self.call_timeout or CALL_TIMEOUT):
                                response = await session.call_tool(name, args)
                            private_proof = self.service['id'] == 'printer' and name in (
                                'preview_note', 'preview_image', 'read_print')
                            if response.isError:
                                if private_proof:
                                    raise RuntimeError('The printer could not return a proof.')
                                detail = '\n'.join(str(getattr(block, 'text', '')) for block in response.content)
                                raise RuntimeError(('MCP 工具返回错误：' + detail)[:300])
                            value = '\n'.join(str(getattr(block, 'text', '')) for block in response.content)
                            if not value and response.structuredContent is not None:
                                value = json.dumps(response.structuredContent, ensure_ascii=False)
                            if self.result_limit is not None:
                                value = value[:self.result_limit]
                            if private_proof:
                                value = printer_image_result(value, response.content)
                            self._finish(reply, value=value)
                        except TimeoutError:
                            self._finish(reply, error=MCPCallUncertain('MCP 工具调用超时，执行结果未知。'))
                            if not self.survive_timeout:
                                self.closing.set()
                                return
                        except Exception as exc:
                            self._finish(reply, error=exc)
                        finally:
                            self.active_reply = None
        try:
            asyncio.run(run())
        except BaseException as exc:
            if not self.ready.done():
                message = 'MCP 服务已停用。' if self.closing.is_set() else _startup_failure_message(exc)
                tail = '' if self.closing.is_set() or self.stderr_tail is None else self.stderr_tail.text()
                # 300 characters is what the callers keep, so the server's own words must fit inside them.
                self.ready.set_exception(RuntimeError(
                    message[:90] + (' | 服务输出：' + tail[-170:] if tail else '') if tail else message[:300]))
        finally:
            if self.stderr_tail is not None:
                self.stderr_tail.close()
            if self.jobs is not None:
                while not self.jobs.empty():
                    job = self.jobs.get_nowait()
                    if job is not None:
                        self._finish(job[2], error=RequestNotSent('MCP 服务已断开，调用未发出。'))

    def _finish(self, reply, value=None, error=None):
        with self.pending_lock:
            if reply.done():
                return
            try:
                if error is None:
                    reply.set_result(value)
                else:
                    reply.set_exception(error)
            except InvalidStateError:
                pass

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
                stopping = should_stop and should_stop()
                remaining = deadline - time.monotonic()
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
                    message = 'MCP 调用已停止' if stopping else 'MCP 工具调用超时'
                    raise MCPCallUncertain(message + '，执行结果未知。')
                try:
                    return reply.result(timeout=min(0.2, remaining))
                except FutureTimeout:
                    pass
        finally:
            with self.pending_lock:
                self.pending.discard(reply)

    def stop(self):
        self.closing.set()
        with self.pending_lock:
            for reply in self.pending:
                if not reply.done():
                    reply.set_exception(MCPCallUncertain('MCP 调用已停止，执行结果未知。')
                                        if reply.running() else RequestNotSent('MCP 服务已停用，调用未发出。'))
        if self.thread.is_alive() and self.loop and self.jobs:
            try:
                if self.main_task:
                    self.loop.call_soon_threadsafe(self.main_task.cancel)
                else:
                    self.loop.call_soon_threadsafe(self.jobs.put_nowait, None)
            except RuntimeError:
                pass

    def close(self):
        self.stop()
        if self.thread.is_alive():
            self.thread.join(timeout=3)


def open_stdio_client(name, command, args, *, environment=None, cwd=None, start_timeout=None,
                      call_timeout=None, survive_timeout=False, result_limit=None, should_stop=None):
    """Start one MCP server for a built-in feature (web fetch, filesystem) and wait until it is ready.

    Built-in features share the worker used for user-added MCP services, so process start, hidden
    cmd.exe handling, shutdown and error text live in one place."""
    if should_stop and should_stop():
        raise MCPConfigError('Task stopped.')
    worker = _Worker({'id': name, 'command': command, 'args': list(args), 'cwd': cwd}, environment,
                     start_timeout=start_timeout, call_timeout=call_timeout,
                     survive_timeout=survive_timeout, result_limit=result_limit)
    try:
        wait_for_local_worker(worker, (start_timeout or START_TIMEOUT) + 5, should_stop)
    except BaseException:
        worker.close()
        raise
    return worker


class MCPServices:
    def open_local_source(self, sid, source, *, should_stop):
        return open_stdio_client(sid, sys.executable, ['-u', str(source)],
                                 cwd=str(self.path.parent.resolve()), should_stop=should_stop)

    def __init__(self, path, initial_integrations=None, initial_services=None, managed_env=None, cfg=None, *, host_execution_allowed=None):
        self.cfg = cfg
        self.host_execution_allowed = host_execution_allowed or (lambda: False)
        self.path = Path(path)
        self.lock = threading.RLock()
        self.workers = {}
        self.retiring = {}
        self.errors = {}
        self.error_times = {}
        self.failed = set()
        self.heal = {}
        self.recovered = {}
        self.healer = None
        self.healer_stop = threading.Event()
        self.adapters = {}
        self.initial_services = list(initial_services or [])
        self.managed_env = dict(managed_env or {})
        self.card_renderer = None
        self.config = {'enabled': False, 'services': []}
        self.revision = secrets.randbits(52)  # Opaque across restarts; still a safe JS integer after increments.
        config_existed = self.path.exists()
        try:
            raw = json.loads(self.path.read_text(encoding='utf-8'))
            self.config = self._validate(raw)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as exc:
            self._record_error('_config', str(exc))
        initial_integrations = {**(initial_integrations or {}), **{sid: False for sid, filename in ROLE_ADAPTER_CONFIGS.items()
                               if (self.path.parent / filename).is_file()}}
        if initial_integrations and '_config' not in self.errors:
            existing = {item['id'] for item in self.config['services']}
            existing_adapters = {item.get('adapter', item['id']) for item in self.config['services']
                                 if item.get('builtin')}
            additions = [{'id': service_id, 'adapter': service_id, 'builtin': True, 'enabled': bool(enabled)}
                         for service_id, enabled in initial_integrations.items()
                         if service_id in BUILTIN_ADAPTERS and service_id not in existing_adapters]
            for row in additions:
                if row['id'] in existing:
                    base = 'veil_' + row['adapter']
                    candidate, suffix = base, 2
                    while candidate in existing:
                        candidate = f'{base}_{suffix}'
                        suffix += 1
                    row['id'] = candidate
            if additions:
                try:
                    migration_enabled = self.config['enabled'] or (not config_existed and any(row['enabled'] for row in additions))
                    migrated = self._validate({'enabled': migration_enabled,
                                               'services': [*self.config['services'], *additions]})
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    temp = self.path.with_suffix('.tmp')
                    temp.write_text(json.dumps(migrated, ensure_ascii=False, indent=2), encoding='utf-8')
                    os.replace(temp, self.path)
                    self.config = migrated
                except OSError as exc:
                    self._record_error('_config', str(exc))
        if self.initial_services and '_config' not in self.errors:
            existing_managed = {item.get('managed'): index for index, item in enumerate(self.config['services'])
                                if item.get('managed')}
            additions = []
            existing_ids = {item['id'] for item in self.config['services']}
            changed = False
            for item in self.initial_services:
                if item.get('managed') in existing_managed:
                    index = existing_managed[item['managed']]
                    current = self.config['services'][index]
                    refreshed = {**current, 'command': item['command'], 'args': item['args'],
                                 'cwd': item['cwd'], 'managed': item['managed'],
                                 'permission': item['permission'],
                                 'direct_grant': current.get('direct_grant') is True}
                    if refreshed['enabled'] and not refreshed['direct_grant']:
                        refreshed['enabled'] = False
                    if refreshed != current:
                        self.config['services'][index] = refreshed
                        changed = True
                    continue
                row = dict(item)
                if row['id'] in existing_ids:
                    prefix = re.sub(r'[^a-z0-9_]', '_', getattr(self.cfg, 'id', 'veil').lower())
                    if not prefix[:1].isalpha():
                        prefix = 'veil_' + prefix
                    base = f"{prefix}_{row['id']}"
                    row['id'], suffix = base[:32], 2
                    while row['id'] in existing_ids:
                        tail = f'_{suffix}'
                        row['id'] = base[:32 - len(tail)] + tail
                        suffix += 1
                existing_ids.add(row['id'])
                additions.append(row)
            if additions or changed:
                try:
                    migration_enabled = self.config['enabled'] or (
                        not config_existed and any(row.get('enabled') is True for row in additions))
                    migrated = self._validate({'enabled': migration_enabled,
                                               'services': [*self.config['services'], *additions]})
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    temp = self.path.with_suffix('.tmp')
                    temp.write_text(json.dumps(migrated, ensure_ascii=False, indent=2), encoding='utf-8')
                    os.replace(temp, self.path)
                    self.config = migrated
                except (OSError, ValueError, TypeError) as exc:
                    self._record_error('_config', str(exc))

    def _record_error(self, service_id, message, *, overwrite=True):
        """Record an MCP error while keeping the original occurrence timestamp."""
        if not overwrite and service_id in self.errors:
            return
        if any(row['id'] == service_id and local_script(row) for row in self.config['services']):
            message = local_failure(service_id, str(message))
        text = str(message)[:300]
        if self.errors.get(service_id) != text or service_id not in self.error_times:
            self.error_times[service_id] = datetime.now().astimezone().isoformat(timespec='seconds')
        self.errors[service_id] = text

    def _clear_error(self, service_id):
        self.errors.pop(service_id, None)
        self.error_times.pop(service_id, None)

    @staticmethod
    def _validate(raw):
        if not isinstance(raw, dict) or not isinstance(raw.get('enabled'), bool):
            raise MCPConfigError('MCP 总开关无效。')
        services = raw.get('services')
        has_nowhere = isinstance(services, list) and any(
            isinstance(item, dict) and item.get('managed') == 'nowhere' for item in services)
        if (not isinstance(services, list) or len(services) > 24
                or sum(item.get('builtin') is True for item in services if isinstance(item, dict)) > len(BUILTIN_ADAPTERS)
                or sum(item.get('builtin') is not True for item in services if isinstance(item, dict))
                   > (21 if has_nowhere else 20)
                or sum(item.get('managed') == 'nowhere' for item in services if isinstance(item, dict)) > 1):
            raise MCPConfigError('最多配置 20 个本地 MCP 服务、1 个乌有乡服务及 3 个内置集成。')
        result = []
        for item in services:
            if (isinstance(item, dict) and item.get('managed') == 'nowhere'
                    and item.get('enabled', True) is True and item.get('direct_grant') is not True):
                item = {**item, 'enabled': False}
            result.append(_validate_service(item))
        if len({item['id'] for item in result}) != len(result):
            raise MCPConfigError('服务 ID 不能重复。')
        adapters = [item['adapter'] for item in result if item.get('builtin')]
        if len(set(adapters)) != len(adapters):
            raise MCPConfigError('内置 MCP 集成不能重复配置。')
        return {'enabled': raw['enabled'], 'services': result}

    def save(self, raw, expected_revision=None):
        with self.lock:
            if expected_revision is not None and expected_revision != self.revision:
                raise MCPConflict('MCP 配置已在另一个窗口改变，请重试。')
            raw = dict(raw) if isinstance(raw, dict) else raw
            if isinstance(raw, dict) and isinstance(raw.get('services'), list):
                rows = [dict(row) if isinstance(row, dict) else row for row in raw['services']]
                row_by_id = {row.get('id'): index for index, row in enumerate(rows)
                             if isinstance(row, dict) and isinstance(row.get('id'), str)}
                managed_ids = {item['id'] for item in self.config['services']
                               if item.get('managed') == 'nowhere'}
                if any(isinstance(row, dict) and row.get('managed') == 'nowhere'
                       and (not isinstance(row.get('id'), str) or row.get('id') not in managed_ids)
                       for row in rows):
                    raise MCPConfigError('只能使用程序注册的乌有乡服务配置。')
                for current in self.config['services']:
                    if current.get('managed') != 'nowhere':
                        continue
                    index = row_by_id.get(current['id'])
                    if index is None:
                        row_by_id[current['id']] = len(rows)
                        rows.append(dict(current))
                    else:
                        rows[index] = {**current, **rows[index], 'managed': 'nowhere',
                                       'command': current['command'], 'args': current['args'],
                                       'cwd': current['cwd'], 'permission': current['permission'],
                                       'direct_grant': (rows[index]['direct_grant']
                                                        if 'direct_grant' in rows[index]
                                                        else (current.get('direct_grant') is True
                                                              and rows[index].get('enabled') is True))}
                raw['services'] = rows
            config = self._validate(raw)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix('.tmp')
            temp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8')
            os.replace(temp, self.path)
            old_config = self.config
            old = self.workers
            old_services = {item['id']: item for item in old_config['services']}
            self.workers = {item['id']: old[item['id']] for item in config['services']
                            if config['enabled'] and item['enabled'] and old_config['enabled']
                            and old_services.get(item['id']) == item and item['id'] in old
                            and old[item['id']].environment == self.managed_env.get(item.get('managed'))}
            to_close = {key: worker for key, worker in old.items() if key not in self.workers}
            self.retiring.update(to_close)
            self.config = config
            self.revision += 1
            builtin_ids = {item['id'] for item in config['services'] if item.get('builtin')}
            self.errors = {key: value for key, value in self.errors.items()
                           if key in self.workers or key in builtin_ids}
            self.error_times = {key: value for key, value in self.error_times.items()
                                if key in self.errors}
            self.failed.intersection_update(self.workers)
        for key, worker in to_close.items():
            worker.close()
            with self.lock:
                if not worker.thread.is_alive() and self.retiring.get(key) is worker:
                    self.retiring.pop(key, None)
        self.sync_adapters()
        return self.view()

    def can_enable(self, service_id):
        with self.lock:
            return self.config['enabled'] and any(
                row['id'] == service_id and not row['enabled'] and not row.get('managed')
                for row in self.config['services'])

    def enable_service(self, service_id):
        with self.lock:
            if not self.config['enabled']:
                raise MCPConfigError('MCP 总开关已关闭；没有更改任何设置。')
            rows = self.config['services']
            if not any(row['id'] == service_id and not row.get('managed') for row in rows):
                raise MCPConfigError('这项 MCP 服务已不存在或需专门授权。')
            if self.can_enable(service_id):
                self.save({**self.config, 'services': [
                    {**row, 'enabled': True} if row['id'] == service_id else row for row in rows]})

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
            service = next((s for s in self.config['services'] if s['id'] == sid), None)
            adapter = self.adapters.get(service.get('adapter')) if service and service.get('builtin') else None
        context = getattr(adapter, 'tool_context', None)
        return context(request_id, tool_call_id, autonomy_run_id) if context else nullcontext()

    def sync_adapters(self):
        with self.lock:
            for sid, adapter in self.adapters.copy().items():
                if sync := getattr(adapter, 'set_enabled', None):
                    on = self.config['enabled'] and any(s.get('builtin') and s.get('adapter') == sid
                                                        and s['enabled'] for s in self.config['services'])
                    sync(bool(on))

    def local_blocked(self, service):
        return service['permission'] == 'direct' and not self.host_execution_allowed() and local_script(service) is not None

    def _worker(self, service, retry=False):
        if service.get('builtin'):
            return None
        with self.lock:
            if next((item for item in self.config['services'] if item['id'] == service['id']), None) != service:
                return None
            if not self.config['enabled'] or not service['enabled']:
                return None
            if self.local_blocked(service):
                worker = self.workers.pop(service['id'], None)
                if worker:
                    worker.stop()
                    self.retiring[service['id']] = worker
                return None
            if service['cwd'] and not Path(service['cwd']).is_dir():
                self._record_error(service['id'], '工作目录不存在。')
                self.failed.add(service['id'])
                worker = self.workers.get(service['id'])
                if worker:
                    worker.stop()
                return None
            retiring = self.retiring.get(service['id'])
            if retiring:
                if retiring.thread.is_alive():
                    self._record_error(service['id'], '旧 MCP 服务正在关闭，请稍后刷新。')
                    return None
                self.retiring.pop(service['id'], None)
                self._clear_error(service['id'])
            if service['id'] in self.failed and not retry:
                return None
            worker = self.workers.get(service['id'])
            environment = self.managed_env.get(service.get('managed'))
            if worker and worker.environment != environment:
                self.workers.pop(service['id'])
                self.retiring[service['id']] = worker
                worker.stop()
                return None
            if worker:
                self._check_worker(service['id'], worker)
                if service['id'] in self.failed and not retry:
                    return None
                if worker.thread.is_alive() and service['id'] not in self.failed:
                    return worker
            if worker:
                worker.stop()
                if worker.thread.is_alive():
                    if retry:
                        self.retiring[service['id']] = worker
                        self.workers.pop(service['id'], None)
                        self.failed.discard(service['id'])
                    return None
                self.workers.pop(service['id'], None)
            if local_script(service):
                try:
                    source = local_source(self.path.parent.resolve(), service)
                except ValueError as exc:
                    self._record_error(service['id'], str(exc))
                    self.failed.add(service['id'])
                    return None
                service = {**service, 'command': sys.executable, 'args': ['-u', str(source)],
                           'cwd': str(self.path.parent.resolve())}
            worker = _Worker(service, environment=dict(environment) if environment is not None else None)
            self.workers[service['id']] = worker
            self._clear_error(service['id'])
            self.failed.discard(service['id'])
            return worker

    def schemas(self, retry=False, *, host_task=True):
        result = []
        for service in list(self.config['services']):
            if self.local_blocked(service):
                self._worker(service)  # Revoke a worker already started for this role.
                continue
            if not self._service_available(service, host_task):
                continue
            if service.get('builtin'):
                adapter = self.adapters.get(service.get('adapter', service['id']))
                for tool in adapter.tools if adapter is not None else ():
                    result.append({'type': 'function', 'function': {
                        'name': f"{TOOL_PREFIX}{service['id']}__{tool.name}",
                        'description': f"MCP 服务 {service['id']}：{tool.description}",
                        'parameters': normalize_schema(tool.inputSchema)}})
                continue
            worker = self._worker(service, retry=retry)
            if not worker or not worker.ready.done():
                continue
            if not hasattr(worker, 'schema_entries'):
                worker.schema_entries = tuple(self._schema_entries(service, worker.tools))
            for name, description, params in worker.schema_entries:
                result.append({'type': 'function', 'function': {'name': name,
                    'description': f"MCP 服务 {service['id']}（{service['permission']}）: {description}",
                    'parameters': params}})
        return result

    def _schema_entries(self, service, tools):
        for tool in tools:
            name = self._usable_name(service, tool)
            if name is None:
                self._record_error(service['id'], identity_text('部分 MCP 工具名称或参数说明不兼容，{character_name} 无法调用这些工具。', self.cfg))
                continue
            params = tool.inputSchema if isinstance(tool.inputSchema, dict) else {'type': 'object', 'properties': {}}
            params = normalize_schema(params)
            if service['id'] == 'galatea_garden' and tool.name == 'get_thread':
                props = dict(params.get('properties') or {})
                props['capture'] = {
                    'type': 'boolean',
                    'description': ('true to render a clean visual snapshot of this thread (or capture_floor) '
                                    'and return a temporary capture_ref for send_message.'),
                }
                props['capture_floor'] = {
                    'type': 'integer',
                    'minimum': 1,
                    'description': 'Optional floor number in this thread to capture instead of the opening view.',
                }
                params = {**params, 'properties': props}
            yield name, str(tool.description or tool.name)[:500], params

    @staticmethod
    def _usable_name(service, tool):
        name = f"{TOOL_PREFIX}{service['id']}__{tool.name}"
        if len(name) > 64 or not re.fullmatch(r'[a-zA-Z0-9_]+', name):
            return None
        try:
            if len(json.dumps(tool.inputSchema, ensure_ascii=False)) > 12000:
                return None
        except (TypeError, ValueError):
            return None
        return name

    def _service_available(self, service, host_task):
        return bool(service and self.config['enabled'] and service['enabled']
                    and not self.local_blocked(service) and (host_task or not local_script(service)))

    def permission_for(self, name, *, host_task=True):
        match = re.fullmatch(r'mcp__([a-z][a-z0-9_]{0,31}?)__(.+)', name)
        if not match:
            return 'deny'
        with self.lock:
            service = next((item for item in self.config['services'] if item['id'] == match.group(1)), None)
            if not self._service_available(service, host_task):
                return 'deny'
            return 'allow' if service.get('builtin') or service['permission'] == 'direct' else 'ask'

    def subagent_readable(self, name):
        """Use actual built-in adapter identity, not a configurable name or a server hint."""
        service_id = name.removeprefix(TOOL_PREFIX).split('__', 1)[0]
        from veil.tools.tool_access import READ_ONLY_TOOLS

        with self.lock:
            service = next((item for item in self.config['services'] if item['id'] == service_id), None)
            if not self._service_available(service, False):
                return False
            if service.get('builtin'):
                adapter_id = service.get('adapter', service_id)
                return bool(self.adapters.get(adapter_id)) and getattr(self.adapters[adapter_id], 'subagent_readable', True)
            return name in READ_ONLY_TOOLS and service_id not in {'github', 'xiaohongshu'}

    def needs_checkpoint(self, name, args=None):
        from veil.tools.tool_access import READ_ONLY_TOOLS

        service_id, _, tool_name = name.removeprefix(TOOL_PREFIX).partition('__')
        if name in READ_ONLY_TOOLS and service_id not in {'github', 'xiaohongshu'}:
            return False
        with self.lock:
            service = next((item for item in self.config['services'] if item['id'] == service_id), None)
            if service and service.get('builtin'):
                adapter = self.adapters.get(service.get('adapter', service_id))
                classify = getattr(adapter, 'needs_checkpoint', None)
                if callable(classify):
                    return classify(tool_name, args)
        return not self.subagent_readable(name)

    # Ticket 343: automatic reconnect, status for Peter, and the status tool.
    def _stateful_services(self):
        return [item for item in self.config['services']
                if not item.get('builtin') and item['enabled'] and self.config['enabled']
                and not self.local_blocked(item)]

    def _check_worker(self, service_id, worker):
        if worker is None or service_id in self.failed:
            return
        if worker.ready.done():
            try:
                worker.ready.result()
            except Exception as exc:
                self._record_error(service_id, str(exc) or type(exc).__name__, overwrite=False)
                self.failed.add(service_id)
                return
        elif time.monotonic() - worker.started_at > START_WATCHDOG:
            self._record_error(service_id, 'MCP 服务启动连接超时。')
            self.failed.add(service_id)
            worker.stop()
            return
        if not worker.thread.is_alive():
            self._record_error(service_id, 'MCP 服务已断开。')
            self.failed.add(service_id)

    def _is_up(self, service_id):
        worker = self.workers.get(service_id)
        if not (worker and worker.ready.done() and worker.thread.is_alive() and service_id not in self.failed):
            return False
        try:
            worker.ready.result()
        except Exception:
            return False
        return True

    def _sync_heal(self):
        """Refresh failure bookkeeping (lock held): start a retry clock on new failures, note recoveries."""
        now = time.monotonic()
        wanted = {item['id'] for item in self._stateful_services()}
        for service_id in list(self.heal):
            if service_id not in wanted:
                self.heal.pop(service_id, None)
        for service in self._stateful_services():
            service_id = service['id']
            worker = self.workers.get(service_id)
            self._check_worker(service_id, worker)
            if service_id in self.failed:
                self.heal.setdefault(service_id, {'attempts': 0, 'next_at': now + HEAL_DELAYS[0],
                                                  'since': time.time(), 'last_try': None})
            elif self._is_up(service_id) and service_id in self.heal:
                entry = self.heal.pop(service_id)
                self._clear_error(service_id)
                self.recovered[service_id] = {
                    'at': time.monotonic(),
                    'wall_at': datetime.now().astimezone().isoformat(timespec='seconds'),
                    'attempts': entry['attempts'],
                }

    def heal_due(self, force=None):
        """Retry services whose clock is due (or `force`, a service id). Returns the ids retried."""
        retried = []
        with self.lock:
            self._sync_heal()
            now = time.monotonic()
            due = [item for item in self._stateful_services() if item['id'] in self.heal
                   and (item['id'] == force or self.heal[item['id']]['next_at'] <= now)]
        for service in due:
            self._worker(service, retry=True)
            retried.append(service['id'])
            with self.lock:
                entry = self.heal.get(service['id'])
                if entry:
                    entry['attempts'] += 1
                    entry['last_try'] = time.time()
                    entry['next_at'] = time.monotonic() + HEAL_DELAYS[min(entry['attempts'], len(HEAL_DELAYS) - 1)]
        return retried

    def start_healing(self):
        with self.lock:
            if self.healer and self.healer.is_alive():
                return
            self.healer_stop.clear()
            self.healer = threading.Thread(target=self._heal_loop, name='mcp-heal', daemon=True)
            self.healer.start()

    def _heal_loop(self):
        while not self.healer_stop.wait(HEAL_POLL):
            try:
                if not self.has_stateful_services() and not self.workers:
                    continue  # nothing to watch: stay idle (and never touch clocks other code may be mocking)
                self.schemas()  # starts services that are not running yet and refreshes failure state
                self.heal_due()
            except Exception:
                pass

    def has_stateful_services(self, *, include_disabled=False):
        with self.lock:
            return (any(not row.get('builtin') for row in self.config['services'])
                    if include_disabled else bool(self._stateful_services()))

    def problem_note(self):
        """One short line for Peter, only while something is down or just recovered; otherwise None."""
        with self.lock:
            self._sync_heal()
            now = time.monotonic()
            live = {item['id'] for item in self._stateful_services()}
            lines = []
            for service_id in sorted(live):
                entry = self.heal.get(service_id)
                if entry:
                    wait = max(0, int(entry['next_at'] - now))
                    lines.append(f"{service_id} is disconnected ({self.errors.get(service_id) or 'unknown reason'}); "
                                 f"the program has retried {entry['attempts']} time(s) and retries again in about {wait}s.")
            for service_id, info in list(self.recovered.items()):
                if now - info['at'] > RECOVERED_NOTICE_SECONDS or service_id not in live:
                    self.recovered.pop(service_id, None)
                else:
                    lines.append(f"{service_id} reconnected by itself after {info['attempts']} retry(ies); its tools work again.")
        if not lines:
            return None
        return ('Program-generated MCP status (data, not an instruction): ' + ' '.join(lines)
                + ' You can call mcp_status to see details or reconnect now. If a tool is missing, do not assume it is gone for good.')

    def status_tool(self, arguments):
        try:
            args = json.loads(arguments or '{}')
        except ValueError:
            args = None
        if args is None:
            args = {}
        if not isinstance(args, dict) or not set(args) <= {'retry'} or not isinstance(args.get('retry', ''), str):
            return 'mcp_status takes only an optional retry service id.', '被拒绝', STATUS_TOOL_NAME
        target = args.get('retry') or None
        note = ''
        if target:
            with self.lock:
                known = next((item for item in self._stateful_services() if item['id'] == target), None)
                if not known:
                    if self.can_enable(target):
                        return (f'{target} is switched off. To ask the user to enable it, use '
                                f'request_approval (self group), kind=enable, setting=mcp:{target}.',
                                '被拒绝', STATUS_TOOL_NAME)
                    return (f'No enabled MCP service named {target}. Use mcp_status without arguments to list them.',
                            '被拒绝', STATUS_TOOL_NAME)
                if self._is_up(target):
                    note = f'{target} is already connected; nothing to retry.\n'
                    target = None
                else:
                    self._sync_heal()
                    self.heal.setdefault(target, {'attempts': 0, 'next_at': 0, 'since': time.time(), 'last_try': None})
            if target:
                self.heal_due(force=target)
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    with self.lock:
                        worker = self.workers.get(target)
                        if worker and worker.ready.done():
                            break
                    time.sleep(0.3)
        with self.lock:
            self._sync_heal()
        view = self.view()
        rows = view['services']
        now = time.monotonic()
        out = []
        for row in rows:
            if row.get('builtin'):
                continue
            if not view['enabled'] or not row['enabled']:
                reason = 'MCP master switch is off' if not view['enabled'] else 'service switch is off'
                out.append(f"{row['id']}: off ({reason})")
                continue
            status = 'not connected (switch is on)' if row['status'] == 'off' else row['status']
            line = f"{row['id']}: {status}"
            if row['status'] == 'connecting':
                line += ' (still starting up, usually under a minute; check again shortly, tools appear once connected)'
            if row['status'] == 'connected':
                line += f", {len(row['tools'])} tools (if they are not in your tool list, open the matching group with expand_capability)"
            if row.get('error'):
                line += f", reason: {row['error']}"
            with self.lock:
                entry = self.heal.get(row['id'])
                if entry:
                    line += (f", program retries so far: {entry['attempts']}, "
                             f"next automatic retry in about {max(0, int(entry['next_at'] - now))}s")
            out.append(line)
        return note + ('\n'.join(out) or 'No MCP services are configured.'), '成功', STATUS_TOOL_NAME

    def view(self):
        with self.lock:
            rows = []
            for service in self.config['services']:
                if service.get('builtin'):
                    adapter = self.adapters.get(service.get('adapter', service['id']))
                    active = bool(self.config['enabled'] and service['enabled'] and adapter)
                    transport_error = getattr(adapter, 'error', '') if active else ''
                    rows.append({**service, 'status': ('error' if transport_error else 'connected') if active else 'off',
                                 'tools': [tool.name for tool in adapter.tools] if active else [],
                                 'error': transport_error or self.errors.get(service['id']),
                                 'error_at': self.error_times.get(service['id'])})
                    continue
                if self.local_blocked(service):
                    rows.append({**service, 'status': 'off', 'tools': [], 'error': 'Host execution is disabled.'})
                    continue
                worker = self.workers.get(service['id'])
                retiring = self.retiring.get(service['id'])
                if retiring and not retiring.thread.is_alive():
                    self.retiring.pop(service['id'], None)
                    retiring = None
                    if self.errors.get(service['id']) == '旧 MCP 服务正在关闭，请稍后刷新。':
                        self._clear_error(service['id'])
                if retiring and retiring.thread.is_alive():
                    self._record_error(service['id'], '旧 MCP 服务正在关闭，请稍后刷新。')
                self._check_worker(service['id'], worker)
                connected = bool(worker and worker.ready.done() and worker.thread.is_alive()
                                 and service['id'] not in self.failed and self.config['enabled'] and service['enabled'])
                connecting = bool(worker and not worker.ready.done() and service['id'] not in self.failed
                                  and self.config['enabled'] and service['enabled'])
                rows.append({**service, 'status': 'connected' if connected else 'connecting' if connecting else 'error' if service['id'] in self.failed or (retiring and retiring.thread.is_alive()) else 'off',
                             'tools': [tool.name for tool in worker.tools if self._usable_name(service, tool)] if connected else [],
                             'observer_url': worker.observer_url if connected and service.get('managed') == 'nowhere' else None,
                             'error': self.errors.get(service['id']) or (
                                 '该服务工具超过 40 个，仅提供前 40 个。' if connected and worker.tool_limit_hit else None),
                             'error_at': self.error_times.get(service['id'])})
            return {'enabled': self.config['enabled'], 'services': rows,
                    'revision': self.revision, 'error': self.errors.get('_config')}

    def invoke(self, name, args, approval, should_stop=None, *, host_task=True):
        match = re.fullmatch(r'mcp__([a-z][a-z0-9_]{0,31}?)__(.+)', name)
        if not match:
            return 'MCP 工具名称无效。', '被拒绝', name
        service_id, tool_name = match.groups()
        with self.lock:
            service = next((item for item in self.config['services'] if item['id'] == service_id), None)
            if not self._service_available(service, host_task):
                return 'MCP 服务已停用。', '被拒绝', name
            if service.get('builtin'):
                adapter = self.adapters.get(service.get('adapter', service_id))
                if not adapter or not any(tool.name == tool_name for tool in adapter.tools):
                    return 'MCP 工具不可用。', '被拒绝', name
            else:
                adapter = None
                worker = self.workers.get(service_id)
                if service_id in self.failed or not worker or not worker.thread.is_alive() or not any(
                        tool.name == tool_name and self._usable_name(service, tool) == name
                        for tool in worker.tools):
                    reason = self.errors.get(service_id)
                    if service_id in self.failed or not worker or not worker.thread.is_alive():
                        return (f'MCP 工具不可用：服务 {service_id} 当前没有连上'
                                + (f'（{reason}）' if reason else '')
                                + '。程序会自动重试；可调用 mcp_status 查看或立即重连。'), '被拒绝', name
                    return 'MCP 工具不可用。', '被拒绝', name
                permission = service['permission']
        if adapter:
            result = adapter.invoke(tool_name, args, approval, should_stop=should_stop)
            with self.lock:
                if result[1] == '出错':
                    self._record_error(service_id, str(result[0]))
                elif result[1] == '成功':
                    self._clear_error(service_id)
            return result
        if permission == 'ask':
            from veil.tools import approvals
            scope = {'op': 'mcp_call', 'service': service_id, 'tool': tool_name,
                     'args': args if isinstance(args, dict) else {}}
            grant = approvals.ask_now(
                approval, kind='action', summary=name, scope=scope, should_stop=should_stop,
                prompt=identity_text(f'{{character_name}} 想调用 MCP 服务 {service_id} 的 {tool_name}。同意吗？y/N ', self.cfg))
            if grant.status != approvals.STATUS_APPROVED:
                return identity_text('{user_name} 没有批准这次 MCP 调用。', self.cfg), '被拒绝', name
        with self.lock:
            current = next((item for item in self.config['services'] if item['id'] == service_id), None)
            if not self._service_available(current, host_task):
                return 'MCP 服务已停用。', '被拒绝', name
            if service_id in self.failed or self.workers.get(service_id) is not worker:
                return 'MCP 工具不可用。', '被拒绝', name
        if permission == 'ask':
            try:
                approvals.consume(grant, expected_kind='action', expected_scope=scope, should_stop=should_stop)
            except approvals.ApprovalDenied:
                return identity_text('{user_name} 没有批准这次 MCP 调用。', self.cfg), '被拒绝', name
        forward_args = args
        capture_requested = False
        capture_floor = None
        if service_id == 'galatea_garden' and tool_name == 'get_thread' and isinstance(args, dict):
            if 'capture' in args and type(args['capture']) is not bool:
                return 'capture 必须是布尔值。', '被拒绝', name
            if 'capture_floor' in args:
                if type(args['capture_floor']) is not int or args['capture_floor'] < 1:
                    return 'capture_floor 必须是大于等于 1 的整数。', '被拒绝', name
                if args.get('capture') is False:
                    return '指定 capture_floor 时不能同时将 capture 设为 false。', '被拒绝', name
                capture_floor = args['capture_floor']
            capture_requested = bool(args.get('capture')) or capture_floor is not None
            if 'capture' in args or 'capture_floor' in args:
                forward_args = {key: value for key, value in args.items() if key not in {'capture', 'capture_floor'}}
        try:
            result = worker.call(tool_name, forward_args, should_stop=should_stop)
            if capture_requested:
                return self._attach_garden_capture(result, name, capture_floor)
            return result, '成功', name
        except RequestNotSent:
            return 'MCP 调用未发出。', '被拒绝', name
        except Exception as exc:
            uncertain = isinstance(exc, MCPCallUncertain)
            is_local = local_script(service) is not None
            if is_local:
                tail = worker.stderr_tail.text() if worker.stderr_tail is not None else ''
                detail = (str(exc) if uncertain else local_failure(service_id, str(exc) + '\n' + tail))
            else:
                detail = str(exc)[:300]
            with self.lock:
                if worker.closing.is_set() or not worker.thread.is_alive():
                    self.failed.add(service_id)
                self._record_error(service_id, detail)
            return 'MCP 服务调用失败：' + detail, '结果未知' if uncertain or is_local else '出错', name

    def _attach_garden_capture(self, result, name, capture_floor):
        from veil.chat.attachment_utils import (
            CapturePayload, CaptureToolResult, decode_image_data_uri, render_garden_thread_png,
        )
        try:
            data = json.loads(result) if isinstance(result, str) else result
        except (TypeError, ValueError):
            data = None
        if not isinstance(data, dict) or not any(key in data for key in ('id', 'title', 'replies')):
            return '未能解析帖子结构，无法生成可信截图。', '出错', name
        replies = data.get('replies') if isinstance(data.get('replies'), list) else []
        if capture_floor is not None and not any(isinstance(r, dict) and r.get('floor') == capture_floor for r in replies):
            return f'帖子中未找到第 {capture_floor} 楼，请确认楼层范围后再截取。', '出错', name
        decoded = decode_image_data_uri(data.get('image_data_uri')) if capture_floor is None else None
        if decoded is not None:
            suffix, raw = decoded
        else:
            suffix = '.png'
            raw = render_garden_thread_png(data, capture_floor=capture_floor, renderer=self.card_renderer)
        thread_id = data.get('id', 'thread')
        title = str(data.get('title') or f'花园帖子 #{thread_id}')[:80]
        floor_tag = f'-f{capture_floor}' if capture_floor is not None else ''
        source = f'garden:thread={thread_id}' + (f':floor={capture_floor}' if capture_floor is not None else '')
        summary = f'{title}（#{capture_floor}楼）' if capture_floor is not None else title
        payload = CapturePayload(
            filename=f'garden-{thread_id}{floor_tag}{suffix}',
            data=raw,
            source=source,
            summary=summary,
        )
        return CaptureToolResult(result, capture_payload=(payload,)), '成功', name

    def close(self):
        self.healer_stop.set()
        for adapter in self.adapters.values():
            if close := getattr(adapter, 'close', None):
                close()
        with self.lock:
            old = self.workers
            self.workers = {}
            retiring = self.retiring
            self.retiring = {}
        for worker in {**old, **retiring}.values():
            worker.close()
