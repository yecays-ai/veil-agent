"""HTTP listener, request decoding and response limits shared by desktop and phone."""

import asyncio
import json
import os
import socket
import threading

import h11
import uvicorn
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.routing import Route, Router
from uvicorn.protocols.http.h11_impl import H11Protocol

from veil.brain.memory_tool_protocol import (
    MERGED_MEMORY_LIMIT_BYTES,
    TITLE_LIMIT,
    WHY_LIMIT,
)
from veil.chat.attachment_utils import MAX_ATTACHMENT_BYTES, MAX_VIDEO_UPLOAD_BYTES

REQUEST_TIMEOUT = 15
MAX_MEDIA_BYTES = MAX_VIDEO_UPLOAD_BYTES
MAX_GENERATED_VOICE_BYTES = 25 * 1024 * 1024
MAX_BODY = 200_000
# The profile page carries the optional identity reference image as one base64 data URI.
PETER_PAGE_BODY_LIMIT = MAX_ATTACHMENT_BYTES * 2
# JSON can escape each control byte as six ASCII bytes. Content limits still apply after parsing.
MEMORY_EDIT_BODY_LIMIT = 6 * MERGED_MEMORY_LIMIT_BYTES + 12 * (TITLE_LIMIT + WHY_LIMIT) + 1024

SECURITY_HEADERS = {
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
}


def http_response(code, body, ctype='application/json; charset=utf-8', extra_headers=None):
    data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode('utf-8')
    headers = {'Content-Type': ctype, **SECURITY_HEADERS}
    if extra_headers:
        headers.update(extra_headers)
    return Response(data, status_code=code, headers=headers)


def query_dict(request: Request, *, keep_blank_values=False):
    if not request.scope['query_string']:
        return {}
    out = {}
    for key, value in request.query_params.multi_items():
        if keep_blank_values or value:
            out.setdefault(key, []).append(value)
    return out


class _TimedH11Protocol(H11Protocol):
    """Enforce a total timeout for receiving HTTP request headers (Slowloris defense)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._header_timer = None

    def _arm_header_timer(self):
        self._cancel_header_timer()
        self._header_timer = self.loop.call_later(REQUEST_TIMEOUT, self._on_header_timeout)

    def _cancel_header_timer(self):
        if self._header_timer is not None:
            self._header_timer.cancel()
            self._header_timer = None

    def _on_header_timeout(self):
        self._header_timer = None
        if self.transport is not None and not self.transport.is_closing():
            self.transport.close()

    def connection_made(self, transport):
        super().connection_made(transport)
        self._arm_header_timer()

    def data_received(self, data):
        super().data_received(data)
        if (self.conn.their_state is h11.IDLE
                and (self.cycle is None or self.cycle.response_complete)
                and self._header_timer is None
                and self.transport is not None and not self.transport.is_closing()):
            self._arm_header_timer()
        elif self.conn.their_state is not h11.IDLE:
            self._cancel_header_timer()

    def handle_events(self):
        super().handle_events()
        if self.cycle is not None and not self.cycle.response_complete:
            self._cancel_header_timer()

    def connection_lost(self, exc):
        self._cancel_header_timer()
        super().connection_lost(exc)


class _Server(uvicorn.Server):
    """Apply a 15s TLS handshake timeout to uvicorn's listener creation."""

    async def startup(self, sockets=None):
        if self.config.ssl is None:
            return await super().startup(sockets)
        loop = asyncio.get_running_loop()
        original = loop.create_server

        def create_server(*args, **kwargs):
            if kwargs.get('ssl') is not None:
                kwargs.setdefault('ssl_handshake_timeout', REQUEST_TIMEOUT)
            return original(*args, **kwargs)

        loop.create_server = create_server
        try:
            return await super().startup(sockets)
        finally:
            loop.create_server = original


class HTTPTransport:
    """Translate domain handlers into Starlette request and response objects."""

    def __init__(self, server, request: Request):
        self.server = server
        self.request = request
        self.headers = request.headers
        self.client_address = request.scope['client']

    async def _read_body_async(self, limit, *, allow_empty=False):
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            raise ValueError('invalid body') from None
        if not (0 if allow_empty else 1) <= length <= limit or self.headers.get('Transfer-Encoding'):
            raise ValueError('invalid body')
        if not length:
            return b''
        data = bytearray()
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                async for chunk in self.request.stream():
                    if len(data) + len(chunk) > length:
                        raise ValueError('invalid request')
                    data.extend(chunk)
        except (TimeoutError, ClientDisconnect):
            raise ValueError('invalid request') from None
        if len(data) != length:
            raise ValueError('invalid request')
        return bytes(data)

    @staticmethod
    def _json_object(body):
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError):
            raise ValueError('invalid JSON request') from None
        if not isinstance(payload, dict):
            raise ValueError('invalid request')
        return payload

    async def _read_json_body_async(self, limit):
        return self._json_object(await self._read_body_async(limit))

    @classmethod
    def routes(cls, server):
        dispatch = cls._dispatcher(server)
        return [Route('/{path:path}', dispatch, methods=['GET', 'POST'])]

    @classmethod
    def asgi(cls, server):
        dispatch = cls._dispatcher(server)

        async def app(scope, receive, send):
            response = await dispatch(Request(scope, receive))
            await response(scope, receive, send)

        return app


class Listener:
    def __init__(self, address, handler, *, tls=None, lifespan=None):
        self.socket = socket.socket()
        try:
            if os.name != 'nt':
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.socket.bind(address)
            self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.socket.listen()
        except OSError:
            self.socket.close()
            raise
        self.server_address = self.socket.getsockname()
        self.scheme = 'https' if tls else 'http'
        self.thread = None
        self._thread_lock = threading.Lock()
        self._stop_requested = False
        app = handler.asgi(self)
        if lifespan:
            app = Router(default=app, redirect_slashes=False, lifespan=lifespan)
        config = uvicorn.Config(app, access_log=False, log_config=None, lifespan='on' if lifespan else 'off',
                                proxy_headers=False, ws='none', timeout_graceful_shutdown=5,
                                http=_TimedH11Protocol)
        try:
            config.load()
        except BaseException:
            self.socket.close()
            raise
        config.ssl = tls
        self.server = _Server(config)

    def serve_forever(self):
        with self._thread_lock:
            self.thread = threading.current_thread()
            stop_early = self._stop_requested
        try:
            if not stop_early:
                self.server.run(sockets=[self.socket])
        finally:
            self.socket.close()

    def shutdown(self):
        with self._thread_lock:
            self._stop_requested = True
            self.server.should_exit = True
            thread = self.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=7)

    def server_close(self):
        self.socket.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.server_close()
