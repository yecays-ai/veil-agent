"""Local stdio MCP services, isolated from VEIL's built-in tool runtime."""
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from veil.core.agent_types import RequestNotSent, ToolRejected, identity_text
from veil.core.facts import decode_tool_arguments, stable_hash
from veil.integrations import mcp_policy
from veil.integrations.mcp_local import (
    BUILTIN_ADAPTERS,
    CHROME_BRIDGE_PORT,
    CHROME_BRIDGE_SERVICE,
    GITHUB_SERVICE,
    TOOL_PREFIX,
    MCPConfigError,
    MCPSourceError,
    default_services,
    editable_config,
    local_failure,
    local_script,
    local_source,
    registry_config,
    split_tool_name,
    validate_config,
)
from veil.integrations.mcp_policy import parse_json_result
from veil.integrations.mcp_schema import model_schema
from veil.integrations.mcp_stdio import START_WATCHDOG, MCPCallUncertain, StdioWorker
from veil.paths import atomic_write_bytes
from veil.tools.tool_access import READ_ONLY_TOOLS

HEAL_DELAYS, HEAL_POLL, RECOVERED_NOTICE_SECONDS = (15, 60, 300, 900, 1800), 5, 600
STATUS_TOOL_NAME = 'mcp_status'
STATUS_TOOL_SCHEMA = {'type': 'function', 'function': {
    'name': STATUS_TOOL_NAME,
    'description': (
        'MCP status, errors and retries. Pass retry to reconnect.'),
    'parameters': {'type': 'object', 'properties': {
        'retry': {'type': 'string', 'description': 'Service ID to reconnect.'}},
        'additionalProperties': False}}}


class MCPConflict(MCPConfigError):
    pass


@dataclass
class _Link:
    worker: StdioWorker | None = None
    error: str | None = None
    error_at: str | None = None
    next_retry: float | None = None
    attempts: int = 0
    recovered_at: float | None = None

    def report(self, message=None):
        if self.error != message:
            self.error = message
            self.error_at = datetime.now().astimezone().isoformat(timespec='seconds') if message else None


class MCPServices:
    @classmethod
    def for_character(cls, cfg, role_dir, files):
        from veil.life.nowhere_integration import service_config, service_environment
        services, env = default_services(cfg)
        services.append(service_config())
        env['nowhere'] = service_environment(role_dir / 'nowhere')
        manager = cls(role_dir / 'mcp-services.json', services, env, cfg,
                      host_execution_allowed=lambda: getattr(files, 'host_execution_enabled', False) is True)
        if (cfg.tools or {}).get('enabled', True):
            manager.start_healing()
        return manager

    def __init__(self, path, initial_services=None, managed_env=None, cfg=None,
                 *, host_execution_allowed=None):
        self.cfg, self.path = cfg, Path(path)
        self.host_execution_allowed = host_execution_allowed or (lambda: False)
        self.lock, self.closed = threading.RLock(), threading.Event()
        self.links, self.adapters = {}, {}
        self.config_error = None
        self.healer = self.card_renderer = None
        self.managed_env = dict(managed_env or {})
        self.checkout_grants = mcp_policy.checkout_handoffs(cfg) if CHROME_BRIDGE_SERVICE in self.managed_env else {}
        self.github_work = (mcp_policy.github_work_scope(cfg) if any(
            s.get('managed') == GITHUB_SERVICE for s in initial_services or ()
        ) else None)
        self.config, self.revision = {'enabled': False, 'services': []}, secrets.randbits(52)
        try:
            self.config, proposed = registry_config(self.path, initial_services, getattr(self.cfg, 'id', 'veil'))
            if proposed is not None:
                migrated = validate_config(proposed)
                self._write_config(migrated)
                self.config = migrated
        except (OSError, ValueError, TypeError) as exc:
            self.config_error = str(exc)

    def _write_config(self, config):
        atomic_write_bytes(self.path, json.dumps(config, ensure_ascii=False, indent=2).encode('utf-8'), sync_parent=False)

    def _service(self, sid):
        return next((r for r in self.config['services'] if r['id'] == sid), None)

    def managed_provider(self, tool_name):
        sid, _ = split_tool_name(tool_name)
        with self.lock:
            service = self._service(sid)
            return service.get('managed') if service else None

    def _link(self, sid):
        return self.links.setdefault(sid, _Link())

    def _report(self, service, link, message):
        text = local_failure(service['id'], str(message)) if local_script(service) and not isinstance(message, MCPSourceError) else str(message)
        link.report(text[:300])

    def _check_revision(self, expected_revision, *, required=False):
        if self.closed.is_set():
            raise MCPConfigError('MCP services closed.')
        if (required or expected_revision is not None) and expected_revision != self.revision:
            raise MCPConflict('MCP 配置已在另一个窗口改变，请重试。')

    def _commit_config(self, raw, expected_revision=None, *, verified=None, imported=None):
        self._check_revision(expected_revision)
        config = editable_config(raw, self.config)
        old = {r['id']: r for r in self.config['services']}
        for row in config['services']:
            previous = old.get(row['id'], {})
            if row['id'] == imported:
                row['enabled'] = False
                row.pop('trusted_reads', None)
                continue
            if any(row.get(k) != previous.get(k) for k in ('command', 'args', 'cwd', 'managed', 'builtin', 'package')):
                row.pop('trusted_reads', None)
            elif 'trusted_reads' in row:
                prior = previous.get('trusted_reads', {})
                added = {name: signature for name, signature in row['trusted_reads'].items() if prior.get(name) != signature}
                if added:
                    link = self._link(row['id'])
                    candidates = (self._read_candidates(previous, link.worker)
                                  if self._service_available(previous, True) and self._worker_status(previous, link) == 'connected' else {})
                    if any(candidates.get(name) != signature for name, signature in added.items()):
                        raise MCPConflict('工具目录已改变，请刷新后重新确认只读授权。')
                if not row['trusted_reads']:
                    row.pop('trusted_reads')
            elif previous.get('trusted_reads'):
                row['trusted_reads'] = previous['trusted_reads']
            if row.get('package') or previous.get('package'):
                if any(row.get(k) != previous.get(k) for k in ('package', 'command', 'args', 'cwd')):
                    raise MCPConfigError('请通过扩展清单更新或移除扩展。')
                if row['enabled'] and not previous.get('enabled'):
                    if not self.host_execution_allowed():
                        raise MCPConfigError('当前角色未开启本机执行，不能启用本地扩展。')
                    try:
                        local_source(self.path.parent.resolve(), row)
                    except ValueError as exc:
                        raise MCPConfigError(str(exc)) from exc
        self._write_config(config)
        # Revision guards config saves. Only the affected service gets a new link;
        # a receipt may update status only while its link and worker still own it.
        rows = {r['id']: r for r in config['services']}
        to_close = []
        for sid, link in list(self.links.items()):
            self._discard_retired(link)
            row, worker = rows.get(sid), link.worker
            if sid == verified or (row and row == old.get(sid) and (row.get('builtin') or (
                    config['enabled'] and row['enabled'] and
                    (not worker or worker.environment == self.managed_env.get(row.get('managed')))))):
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
            return bool(self.config['enabled'] and row and not row['enabled'] and not row.get('managed') and not row.get('package'))

    def enable_service(self, service_id):
        with self.lock:
            if not self.config['enabled']:
                raise MCPConfigError('MCP 总开关已关闭；没有更改任何设置。')
            row = self._service(service_id)
            if not row or row.get('managed') or row.get('package'):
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
        sid, _ = split_tool_name(name)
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
        return (service['permission'] == 'direct' or bool(service.get('package'))) and not self.host_execution_allowed() and local_script(service) is not None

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
            if link and link.worker is worker:
                self._discard_retired(link)
                if link.worker is None and not self._service(sid):
                    self.links.pop(sid)

    def _check_activation(self, row, revision, stop):
        self._check_revision(revision, required=True)
        if self.local_blocked(row):
            raise MCPConfigError('Host execution is disabled; local direct MCP cannot be enabled.')
        if stop.is_set():
            raise MCPConfigError('Task stopped.')

    def activate_local(self, config, row, revision, stop):
        sid = row['id']
        with self.lock:
            self._check_activation(row, revision, stop)
            validate_config(config)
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
                entries = self._catalog(row, worker)
                if not entries or len(entries) != len(worker.tools):
                    raise MCPConfigError('No usable tools or invalid/duplicate schema.')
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
        return StdioWorker(service, environment=dict(env) if env is not None else None,
                           call_timeout=60 if service.get('managed') == CHROME_BRIDGE_SERVICE else None)

    def _worker(self, service, retry=False, *, host_task=True):
        if service.get('builtin'):
            return None
        sid = service['id']
        link = self._link(sid)
        state = self._worker_status(service, link)
        worker = link.worker
        blocked = self.local_blocked(service) or (worker and worker.environment != self.managed_env.get(service.get('managed')))
        missing_cwd = not blocked and state != 'closing' and service['cwd'] and not Path(service['cwd']).is_dir()
        if blocked or missing_cwd:
            if missing_cwd:
                link.report('工作目录不存在。')
            if worker:
                self._retire(worker)
            return None
        if state == 'closing' or (not host_task and local_script(service)):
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

    def schemas(self, retry=False, *, host_task=True, start=True):
        result = []
        with self.lock:
            for svc in list(self.config['services']):
                if not self._active(svc):
                    continue
                if adapter := self._adapter(svc):
                    entries = dict(self._schema_entries(svc, adapter.tools))
                    label = f"MCP 服务 {svc['id']}："
                else:
                    if not start and not self._service_available(svc, host_task):
                        continue
                    link = self._link(svc['id'])
                    worker = self._worker(svc, retry=retry, host_task=host_task) if start else link.worker
                    if not worker or self._worker_status(svc, link) != 'connected':
                        continue
                    entries = self._catalog(svc, worker)
                    label = '' if svc.get('managed') in (GITHUB_SERVICE, CHROME_BRIDGE_SERVICE) else f"MCP 服务 {svc['id']}（{svc['permission']}）: "
                result.extend({'type': 'function', 'function': {'name': name, 'description': label + desc, 'parameters': params}}
                              for name, (desc, params) in entries.items())
        return result

    def _catalog(self, service, worker):
        tools = worker.tools
        if getattr(worker, 'schema_tools', None) is not tools:
            worker.schema_entries = dict(self._schema_entries(service, tools, record_error=False))
            worker.schema_tools = tools
        return worker.schema_entries

    def _schema_entries(self, service, tools, *, record_error=True):
        for tool in tools:
            name = f"{TOOL_PREFIX}{service['id']}__{tool.name}"
            if not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', name) or len(json.dumps(tool.inputSchema, ensure_ascii=False)) > 12000:
                if record_error:
                    self._link(service['id']).report(identity_text('部分 MCP 工具名称或参数说明不兼容，{character_name} 无法调用这些工具。', self.cfg))
                continue
            yield name, model_schema(service, tool, self.github_work)

    def _active(self, service):
        return bool(service and not self.closed.is_set() and self.config['enabled'] and service['enabled'])

    def _service_available(self, service, host_task):
        return self._active(service) and not self.local_blocked(service) and (host_task or not local_script(service))

    def _approval_prompt(self, sid, tool, args, info, worker, should_stop=None):
        if sid == GITHUB_SERVICE and worker is not None and not hasattr(worker, 'github_login'):
            worker.github_login = ''
            with suppress(Exception):
                text = worker.call('get_me', {}, should_stop=should_stop)
                data = parse_json_result(text) or {}
                match = re.search(r'"login"\s*:\s*"([^"]+)"', text)
                worker.github_login = str(data.get('login') or (match[1] if match else ''))[:80]
        return mcp_policy.approval_prompt(sid, tool, args, info, who=identity_text('{character_name}', self.cfg),
                                          login=getattr(worker, 'github_login', ''))

    def _read_candidates(self, service, worker):
        if (not service or not worker or service.get('managed') or service.get('builtin')
                or service.get('package') or local_script(service)):
            return {}
        catalog = self._catalog(service, worker)
        return {t.name: stable_hash(t.model_dump(mode='json')) for t in worker.tools
                if f"{TOOL_PREFIX}{service['id']}__{t.name}" in catalog and hasattr(t, 'model_dump')}

    def _trusted_read_tool(self, service, tool, worker):
        signature = (service or {}).get('trusted_reads', {}).get(tool)
        if (not signature or not worker or service.get('managed') or service.get('builtin')
                or service.get('package') or local_script(service)):
            return None
        return next((t for t in worker.tools if t.name == tool and hasattr(t, 'model_dump')
                     and stable_hash(t.model_dump(mode='json')) == signature), None)

    def _stdio_readable(self, service, name, *, trusted=None):
        sid, tool = split_tool_name(name)
        provider = service.get('managed') if service else None
        if provider not in (GITHUB_SERVICE, CHROME_BRIDGE_SERVICE):
            if trusted is None:
                trusted = self._trusted_read_tool(service, tool, self._link(sid).worker) is not None
            return trusted or (sid != GITHUB_SERVICE and name in READ_ONLY_TOOLS)
        worker = self._link(sid).worker
        hint = provider == GITHUB_SERVICE and worker and any(
            t.name == tool and getattr(getattr(t, 'annotations', None), 'readOnlyHint', None) is True
            for t in worker.tools)
        return mcp_policy.readable(provider, tool, hint)

    def available_for_chat(self, service_id):
        with self.lock:
            return self._service_available(self._service(service_id), host_task=False)

    def permission_for(self, name, *, host_task=True):
        sid, tool = split_tool_name(name)
        with self.lock:
            svc = self._service(sid)
            if not self._service_available(svc, host_task):
                return 'deny'
            if svc.get('builtin'):
                return 'allow'
            policy = mcp_policy.tool_policy(svc.get('managed'), tool, read_hint=self._stdio_readable(svc, name))
            if policy is not None:
                return policy[0]
            return 'allow' if svc['permission'] == 'direct' or self._trusted_read_tool(svc, tool, self._link(sid).worker) else 'ask'

    def subagent_readable(self, name):
        sid, _ = split_tool_name(name)
        with self.lock:
            svc = self._service(sid)
            if not self._service_available(svc, False):
                return False
            if svc.get('builtin'):
                adapter = self._adapter(svc)
                return bool(adapter and getattr(adapter, 'subagent_readable', True))
            return self._stdio_readable(svc, name)

    def needs_checkpoint(self, name, args=None):
        sid, tool = split_tool_name(name)
        with self.lock:
            svc = self._service(sid)
            if svc and svc.get('managed') == CHROME_BRIDGE_SERVICE:
                return mcp_policy.needs_checkpoint(CHROME_BRIDGE_SERVICE, tool, args)
            if adapter := self._adapter(svc):
                return adapter.needs_checkpoint(tool, args)
            return not self._stdio_readable(svc, name)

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
                if svc.get('builtin') or not self._active(svc):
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
            return bool(self.config_error or self.config['services']) if include_disabled else bool(self._stateful_services())

    def problem_note(self):
        with self.lock:
            if self.config_error:
                return 'MCP configuration could not be read. Check MCP settings before retrying.'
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

    def status_tool(self, arguments, *, can_request=True, host_task=True, should_stop=None):
        try:
            args = decode_tool_arguments(arguments)
        except ValueError:
            args = {}
        args = {} if args is None else args
        if not isinstance(args, dict) or not set(args) <= {'retry'} or not isinstance(args.get('retry', ''), str):
            return 'mcp_status takes only an optional retry service id.', '被拒绝', STATUS_TOOL_NAME
        if self.config_error:
            return self.problem_note(), '出错', STATUS_TOOL_NAME
        target, note = args.get('retry') or None, ''
        if target:
            with self.lock:
                row = self._service(target)
                if self._active(row) and not host_task and local_script(row):
                    return 'Local script tools require an owner task.', '被拒绝', STATUS_TOOL_NAME
                if not self._service_available(row, host_task) or row.get('builtin'):
                    if self.can_enable(target):
                        if not can_request:
                            return f'{target} is switched off. Enable it in MCP settings.', '被拒绝', STATUS_TOOL_NAME
                        return f'{target} is switched off. To ask the user to enable it, use request_approval, kind=enable, setting=mcp:{target}.', '被拒绝', STATUS_TOOL_NAME
                    return f'No enabled MCP service named {target}. Use mcp_status without arguments to list them.', '被拒绝', STATUS_TOOL_NAME
                if self._worker_status(row, self._link(target)) == 'connected':
                    note = f'{target} is already connected; nothing to retry.\n'
                    worker = None
                else:
                    worker = self._worker(row, retry=True)
            if worker and not worker.wait_start(should_stop, 20):
                return 'Stopped waiting for the MCP service.', '已停止', STATUS_TOOL_NAME
        with self.lock:
            view, now, out = self.view(), time.monotonic(), []
            for row in view['services']:
                sid, state = row['id'], row['status']
                if not view['enabled'] or not row['enabled']:
                    switch = 'MCP master switch' if not view['enabled'] else 'service switch'
                    out.append(f'{sid}: off ({switch} is off)')
                    continue
                label = 'not connected (switch is on)' if state == 'off' else state
                if state == 'connecting':
                    label += ' (still starting up, usually under a minute; check again shortly, tools appear once connected)'
                elif state == 'connected' and not host_task and local_script(row):
                    label += ' (local script tools require an owner task)'
                elif state == 'connected':
                    label += f", {len(row['tools'])} tools (if they are not in your tool list, open the matching group with expand_capability)"
                if row['error']:
                    label += f", reason: {row['error']}"
                link = self.links[sid]
                if state != 'connected' and link.next_retry is not None:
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
                source = {'source': local_script(svc)} if svc.get('package') else {}
                if self.local_blocked(svc):
                    rows.append({**svc, **source,
                                 'status': 'off', 'tools': [], 'error': 'Web is disabled.' if svc.get('managed') else 'Host execution is disabled.'})
                    continue
                status = self._worker_status(svc, link)
                conn = active and status == 'connected'
                worker = link.worker
                entries = self._catalog(svc, worker) if conn else {}
                error = '旧 MCP 进程正在关闭，请稍后刷新。' if status == 'closing' else link.error
                if conn and len(entries) != len(worker.tools):
                    missing = identity_text('部分 MCP 工具名称或参数说明不兼容，{character_name} 无法调用这些工具。', self.cfg)
                    error = f'{missing} {error}' if error else missing
                rows.append({
                    **svc, **source,
                    'status': 'error' if status == 'closing' else status if active else 'off',
                    'tools': [n.removeprefix(f'{TOOL_PREFIX}{sid}__') for n in entries],
                    'read_candidates': self._read_candidates(svc, worker) if conn else {},
                    'observer_url': worker.observer_url if conn and svc.get('managed') == 'nowhere' else None,
                    'error': error,
                    'error_at': link.error_at,
                })
            return {'enabled': self.config['enabled'], 'services': rows, 'revision': self.revision, 'error': self.config_error}

    @staticmethod
    def _garden_capture_args(args):
        floor = args.get('capture_floor')
        if 'capture' in args and type(args['capture']) is not bool:
            return None, False, None, 'capture 必须是布尔值。'
        if 'capture_floor' in args:
            if type(floor) is not int or floor < 1:
                return None, False, None, 'capture_floor 必须是大于等于 1 的整数。'
            if args.get('capture') is False:
                return None, False, None, '指定 capture_floor 时不能同时将 capture 设为 false。'
        return ({k: v for k, v in args.items() if k not in {'capture', 'capture_floor'}},
                bool(args.get('capture')) or floor is not None, floor, None)

    def invoke(self, name, args, approval, should_stop=None, *, host_task=True, expected_read_only=False):
        sid, tool_name = split_tool_name(name)
        if sid is None:
            return 'MCP 工具名称无效。', '被拒绝', name

        def failure(text, state='被拒绝', *, detail=None):
            if provider == CHROME_BRIDGE_SERVICE:
                from veil.tools.tool_failures import refusal
                text = refusal(text, detail=detail or text)
            return text, state, name

        def approval_denied(reason):
            return failure(*approvals.refusal(reason, self.cfg, '{user_name} 没有批准这次 MCP 调用。'))

        with self.lock:
            svc = self._service(sid)
            provider = svc.get('managed') if svc else None
            if not self._service_available(svc, host_task):
                return failure('MCP 服务已停用。')
            link = self._link(sid)
            adapter = self._adapter(svc)
            if svc.get('builtin'):
                if not adapter or not any(t.name == tool_name for t in adapter.tools):
                    return failure('MCP 工具不可用。')
            else:
                if self._worker_status(svc, link) != 'connected':
                    if provider == CHROME_BRIDGE_SERVICE:
                        return failure(mcp_policy.CHROME_NOT_CONNECTED)
                    reason = link.error
                    return failure(f'MCP 工具不可用：服务 {sid} 当前没有连上' + (f'（{reason}）' if reason else '')
                                   + '。程序会自动重试；可调用 mcp_status 查看或立即重连。')
                worker = link.worker
                catalog = self._catalog(svc, worker)
                if name not in catalog:
                    return failure('MCP 工具不可用。')
                trusted_tool = self._trusted_read_tool(svc, tool_name, worker)
                read_only = self._stdio_readable(svc, name, trusted=trusted_tool is not None)
                if expected_read_only and not provider and not read_only:
                    return failure('只读工具授权已改变，请重新查看工具；调用未发出。')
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
        call_args = args if isinstance(args, dict) else {}
        policy = mcp_policy.tool_policy(provider, tool_name, call_args, worker=worker, read_hint=read_only,
                                        github_work=self.github_work, checkout_grants=self.checkout_grants, should_stop=should_stop)
        if should_stop and should_stop():
            return failure('已停止，MCP 调用未发出。', '已停止')
        permission, policy_info = ('direct' if trusted_tool else svc['permission'], {}) if policy is None else policy
        if policy is None and isinstance(required := catalog[name][1].get('required'), list):
            missing = [key for key in required if isinstance(key, str) and key not in call_args]
            if missing:
                return failure('MCP 调用未发出，缺少参数：' + ', '.join(missing)[:240], '出错')
        if policy_info.get('observation_failed'):
            return failure('浏览器观察失败，请检查连接并重新观察。未发送操作。')
        if provider == CHROME_BRIDGE_SERVICE and tool_name == 'browser_click' and call_args.get('text') and not policy_info.get('point'):
            return failure('No unique, visible and unobstructed text target. Scroll or take a fresh snapshot; no click sent.')
        policy_ask = permission == 'ask'
        page_bound = provider == CHROME_BRIDGE_SERVICE and tool_name != 'browser_new_tab'
        if policy_ask:
            from veil.tools import approvals
            from veil.tools.tool_failures import redact
            if page_bound and not (policy_info.get('document') or policy_info.get('tab')):
                return failure('无法识别实际浏览器页面；请重新观察，没有执行操作。')
            scope = {'op': 'mcp_call', 'service': sid, 'tool': tool_name, 'args': call_args}
            if provider == CHROME_BRIDGE_SERVICE:
                scope['target'] = policy_info
            prompt = (self._approval_prompt(provider, tool_name, call_args, policy_info, worker, should_stop)
                      if provider in (GITHUB_SERVICE, CHROME_BRIDGE_SERVICE) else
                      identity_text(f'{{character_name}} 想调用 MCP 服务 {sid} 的 {tool_name}。', self.cfg)
                      + f'\n参数（数据） {redact(call_args)}\n同意吗？y/N ')
            grant = approvals.ask_now(approval, kind='action', summary=name, scope=scope, should_stop=should_stop, prompt=prompt)
            if grant.status != approvals.STATUS_APPROVED:
                return approval_denied(grant.reason)
        with self.lock:
            if not self._service_available(self._service(sid), host_task):
                return failure('MCP 服务已停用。')
            if self.links.get(sid) is not link or link.worker is not worker or self._worker_status(svc, link) != 'connected':
                return failure('MCP 工具不可用。')
        if page_bound and (policy_ask or (tool_name == 'browser_click' and (call_args.get('text') or self.checkout_grants))):
            if should_stop and should_stop():
                return failure('MCP 调用未发出。')
            fresh = mcp_policy.tool_policy(provider, tool_name, call_args, worker=worker,
                                           checkout_grants=self.checkout_grants, should_stop=should_stop)
            if should_stop and should_stop():
                return failure('已停止，MCP 调用未发出。', '已停止')
            if fresh and fresh[1].get('observation_failed'):
                return failure('浏览器复查失败，请检查连接并重新观察。未发送操作。')
            if fresh != (permission, policy_info):
                return failure('浏览器页面或目标已改变，请重新观察；没有执行操作。')
        if policy_ask:
            try:
                approvals.consume(grant, expected_kind='action', expected_scope=scope, should_stop=should_stop)
            except approvals.ApprovalDenied as exc:
                return approval_denied(exc.reason)
        forward, capture, floor = args, False, None
        if provider == CHROME_BRIDGE_SERVICE and tool_name == 'browser_click' and call_args.get('text'):
            forward = {**{k: v for k, v in call_args.items() if k not in ('text', 'ref', 'x', 'y')}, **policy_info['point']}
        if sid == 'galatea_garden' and tool_name == 'get_thread' and isinstance(args, dict):
            forward, capture, floor, err = self._garden_capture_args(args)
            if err:
                return err, '被拒绝', name
        try:
            options = {'expected_tool': trusted_tool} if trusted_tool is not None else {}
            result = worker.call(tool_name, forward, should_stop=should_stop, **options)
            answer = self._attach_garden_capture(result, name, floor) if capture else (result, '成功', name)
            error = None
        except RequestNotSent:
            stopped = should_stop and should_stop()
            return failure('MCP 调用未发出。', detail='已停止，未发出浏览器调用。' if stopped else None)
        except Exception as exc:
            detail, state, safe_detail = self._worker_failure(svc, worker, read_only, exc)
            error = safe_detail or detail
            prefix = 'MCP 执行结果未知，请先核实：' if state == '结果未知' else 'MCP 服务调用失败：'
            answer = failure(prefix + detail, state, detail=safe_detail)
        with self.lock:
            if self.links.get(sid) is link and link.worker is worker and not worker.retired:
                link.report(error)
        return answer

    @staticmethod
    def _worker_failure(svc, worker, read_only, exc):
        detail = str(exc)[:300]
        # A tool can report an error after writing. Only an explicit rejection rules out the write.
        uncertain = isinstance(exc, MCPCallUncertain) or (not read_only and not isinstance(exc, ToolRejected))
        if local_script(svc) and not isinstance(exc, MCPCallUncertain):
            tail = worker.stderr_tail.text(close=False) if worker.stderr_tail else ''
            detail = local_failure(svc['id'], f'{exc}\n{tail}')
        safe_detail = None
        if svc.get('managed') == CHROME_BRIDGE_SERVICE:
            detail, safe_detail = mcp_policy.chrome_error_detail(exc, detail, uncertain=uncertain)
        return detail, '结果未知' if uncertain else '出错', safe_detail

    def _attach_garden_capture(self, result, name, capture_floor):
        from veil.chat.attachment_utils import (
            CapturePayload,
            CaptureToolResult,
            decode_image_data_uri,
            render_garden_thread_png,
        )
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
