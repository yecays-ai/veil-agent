"""Synchronous access to a single official MCP SDK stdio session."""
import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, wait
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from veil.brain.content_safety import resource_location
from veil.chat.attachment_utils import printer_image_result
from veil.core.agent_types import RequestNotSent, ToolRejected, TruncatedToolResult
from veil.core.facts import mcp_result_object, requests_write_confirmation
from veil.integrations.mcp_local import CHROME_BRIDGE_SERVICE, MCPConfigError

CALL_TIMEOUT, START_TIMEOUT, START_WATCHDOG = 20, 60, 65
_PRINTER_PREVIEW_ERRORS = {
    'Text does not fit': 'This note does not fit the paper. Shorten it, or use smaller type or margins.',
    'Image does not fit': 'The image does not fit the paper. Use a smaller width or set width_mm to 0 to fit.',
    'Margin exceeds': 'The margins leave no printable area. Use a smaller margin.',
    'Printer preview timed out': 'The AY-D33 did not respond in time. Check the printer and try previewing again. Nothing was printed.',
}

class MCPCallUncertain(RuntimeError):
    pass


def _mcp_content_text(blocks):
    """Keep resource bodies (private file reads, job logs) that older text-only joining dropped."""
    parts = []
    for block in blocks:
        if block.type == 'resource_link':
            parts.append(f'[resource link: {resource_location(block.uri)}]')
        elif block.type in ('text', 'resource'):
            body = block.resource if block.type == 'resource' else block
            if hasattr(body, 'text'):
                parts.append(body.text)
            elif body.blob:
                parts.append(f'[binary resource {resource_location(body.uri)}: {len(body.blob)} base64 characters]')
    return '\n'.join(parts)


def _mcp_result_value(text, blocks, *, browser_capture=False):
    images = [f'data:{getattr(block, "mimeType", None) or "image/png"};base64,{block.data}'
              for block in blocks
              if getattr(block, 'type', None) == 'image' and isinstance(getattr(block, 'data', None), str)]
    if images:
        from veil.chat.attachment_utils import (
            CapturePayload,
            CaptureToolResult,
            decode_image_data_uri,
        )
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
    if isinstance(exc, TimeoutError) or (isinstance(exc, BaseExceptionGroup) and exc.subgroup(TimeoutError)):
        return f'MCP 服务启动超时（超过 {START_TIMEOUT} 秒），请稍后点停用再启用重试。'
    return f'Chrome Bridge 启动失败（{type(exc).__name__}）。' if private_browser else (str(exc) or 'MCP 服务启动失败。')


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


class StdioWorker:
    retired = False

    def __init__(self, service, environment=None, *, start_timeout=None, call_timeout=None,
                 survive_timeout=False, result_limit=16000):
        self.service, self.environment = service, environment
        self.start_timeout, self.call_timeout = start_timeout, call_timeout
        self.survive_timeout, self.result_limit = survive_timeout, result_limit
        self.observer_url = self.loop = self.main_task = self.jobs = self.stderr_tail = None
        self.ready = Future()
        self.tools, self.closing, self.started_at = [], threading.Event(), time.monotonic()
        self.thread = threading.Thread(target=self._thread, daemon=True, name='mcp-' + service['id'])
        self.thread.start()

    def _thread(self):
        async def run():
            from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
            from mcp import ClientSession, StdioServerParameters, types
            from mcp.client.stdio import stdio_client
            from mcp.shared.exceptions import McpError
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
            refresh_pending = False

            async def on_message(message):
                nonlocal refresh_pending
                if (isinstance(message, types.ServerNotification)
                        and isinstance(message.root, types.ToolListChangedNotification) and not refresh_pending):
                    refresh_pending = True
                    self.jobs.put_nowait(None)

            async with stdio_client(params, errlog=self.stderr_tail.sink) as (read, write), ClientSession(
                read, write, message_handler=on_message
            ) as session:
                async def refresh_tools():
                    page = await session.list_tools()
                    tools = list(page.tools)
                    cursors = set()
                    while (cursor := page.nextCursor) is not None:
                        if cursor in cursors:
                            raise MCPConfigError('MCP tool discovery returned a repeated cursor.')
                        cursors.add(cursor)
                        page = await session.list_tools(params=types.PaginatedRequestParams(cursor=cursor))
                        tools.extend(page.tools)
                    self.tools = tools

                async with asyncio.timeout(self.start_timeout or START_TIMEOUT):
                    init = await session.initialize()
                    self.observer_url = _local_observer_url(
                        getattr(init, 'instructions', None) if self.service.get('managed') == 'nowhere' else None)
                    await refresh_tools()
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
                                raise RuntimeError('MCP 服务连续三次未回应连接探测。') from None
                        continue
                    if refresh_pending:
                        refresh_pending = False
                        async with asyncio.timeout(self.call_timeout or CALL_TIMEOUT):
                            await refresh_tools()
                    if job is None:
                        continue
                    name, args, reply, expected_tool = job
                    if self.closing.is_set() or not reply.set_running_or_notify_cancel():
                        continue
                    if expected_tool is not None and (refresh_pending or expected_tool not in self.tools):
                        reply.set_exception(RequestNotSent('只读工具目录已改变；调用未发出。'))
                        continue
                    try:
                        async with asyncio.timeout(self.call_timeout or CALL_TIMEOUT):
                            resp = await session.call_tool(name, args)
                        reply.set_result(self._tool_result(name, resp))
                    except TimeoutError:
                        reply.set_exception(MCPCallUncertain('MCP 工具调用超时，执行结果未知。'))
                        if not self.survive_timeout:
                            self.closing.set()
                            return
                    except McpError as exc:
                        if exc.error.code == types.CONNECTION_CLOSED:
                            exc = MCPCallUncertain('MCP 服务在回包前断开，执行结果未知。')
                        elif exc.error.code in (types.INVALID_PARAMS, types.METHOD_NOT_FOUND):
                            exc = ToolRejected(str(exc))
                        reply.set_exception(exc)
                    except (ConnectionError, EOFError, BrokenResourceError, ClosedResourceError, EndOfStream):
                        reply.set_exception(MCPCallUncertain('MCP 服务在回包前断开，执行结果未知。'))
                    except Exception as exc:
                        reply.set_exception(exc)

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

    def _tool_result(self, name, resp):
        printer = self.service['id'] == 'printer'
        private = printer and name in ('preview_note', 'preview_image', 'read_print')
        text = _mcp_content_text(resp.content)
        if resp.isError:
            if printer and name == 'submit_print' and (resp.meta or {}).get('veil/printSubmitted') is False:
                raise ToolRejected(text)
            if private:
                reason = text.removeprefix(f'Error executing tool {name}: ') if name != 'read_print' else ''
                raise RuntimeError(_PRINTER_PREVIEW_ERRORS.get(reason, 'The printer could not return a proof.'))
            raise RuntimeError(('MCP 工具返回错误：' + text)[:300])
        structured = resp.structuredContent
        if structured is not None and (not text or requests_write_confirmation(structured)):
            text = json.dumps(structured, ensure_ascii=False)
        confirmation = False
        if self.result_limit is not None and len(text) > self.result_limit:
            confirmation = requests_write_confirmation(mcp_result_object(text))
            marker = '\n[已截断，请缩小查询范围。]'[:self.result_limit]
            text = TruncatedToolResult(text[:self.result_limit - len(marker)] + marker)
        screenshot = self.service.get('managed') == CHROME_BRIDGE_SERVICE and name == 'browser_screenshot'
        result = (printer_image_result(text, resp.content) if private
                  else _mcp_result_value(text, resp.content, browser_capture=screenshot))
        if confirmation and not private:
            result.fact_status = 'confirmation_required'
        return result

    def call(self, name, args, should_stop=None, *, expected_tool=None):
        if self.closing.is_set() or not self.loop or (should_stop and should_stop()):
            raise RequestNotSent('MCP 调用未发出。')
        reply = Future()
        try:
            self.loop.call_soon_threadsafe(self.jobs.put_nowait, (name, args, reply, expected_tool))
        except RuntimeError as exc:
            raise RequestNotSent('MCP 服务已断开，调用未发出。') from exc
        deadline = time.monotonic() + (self.call_timeout or CALL_TIMEOUT) + 3
        while not reply.done():
            remaining = deadline - time.monotonic()
            stopped = self.closing.is_set() or (should_stop and should_stop())
            if not stopped and remaining > 0:
                wait((reply,), timeout=min(0.2, remaining))
                continue
            # Only the session can mark a request running. Cancel wins exactly while queued.
            if reply.cancel():
                raise RequestNotSent('MCP 调用尚未发出。')
            if reply.done():
                break
            if not self.closing.is_set() and (stopped or not self.survive_timeout):
                self.close()
            reason = 'MCP 调用已停止' if stopped else 'MCP 工具调用超时'
            raise MCPCallUncertain(reason + '，执行结果未知。')
        return reply.result()

    def wait_start(self, should_stop, timeout):
        deadline = time.monotonic() + timeout
        while not self.ready.done() and (left := deadline - time.monotonic()) > 0:
            if should_stop and should_stop():
                return False
            wait((self.ready,), timeout=min(left, 0.2) if should_stop else left)
        return True

    def wait_ready(self, should_stop):
        if not self.wait_start(should_stop, (self.start_timeout or START_TIMEOUT) + 5):
            raise MCPConfigError('Task stopped.')
        self.ready.result(timeout=0)

    def stop(self):
        if self.closing.is_set():
            return
        self.closing.set()
        if self.main_task and self.loop:
            with suppress(RuntimeError):
                self.loop.call_soon_threadsafe(lambda: self.main_task.cancelling() or self.main_task.cancel())

    def close(self):
        self.stop()
        if self.thread.is_alive():
            self.thread.join(timeout=3)
