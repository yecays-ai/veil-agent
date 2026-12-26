"""Loopback transport, authentication and dispatch for the desktop API."""

import asyncio
import hmac
import json
import os
import socket
import threading

import anyio
import h11
import uvicorn
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.routing import Route
from uvicorn.protocols.http.h11_impl import H11Protocol

from veil.chat.attachment_utils import MAX_VOICE_UPLOAD_BYTES
from veil.server.http_contract import (
    MAX_BODY,
    MAX_MEDIA_BYTES,
    MEMORY_EDIT_BODY_LIMIT,
    PETER_PAGE_BODY_LIMIT,
    http_response,
)
from veil.server.http_contract import (
    MAX_GENERATED_VOICE_BYTES as MAX_GENERATED_VOICE_BYTES,
)
from veil.server.http_contract import (
    SECURITY_HEADERS as SECURITY_HEADERS,
)
from veil.server.http_routes import MEMORY_CHANGE_PATHS, ApiRoutes
from veil.server.http_routes import profile_page_write_lock as profile_page_write_lock
from veil.server.http_workspace import (
    _get_desktop_icons_manager as _get_desktop_icons_manager,
)

REQUEST_TIMEOUT = 15


def save_endpoint(path, port, token, gateway_token=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    endpoint = {'port': port, 'token': token}
    if gateway_token:
        endpoint['gateway_token'] = gateway_token
    tmp.write_text(json.dumps(endpoint), encoding='utf-8')
    tmp.replace(path)


def clear_endpoint(path, token):
    try:
        current = json.loads(path.read_text(encoding='utf-8'))
        if hmac.compare_digest(str(current.get('token', '')).encode(), token.encode()):
            path.unlink(missing_ok=True)
    except (OSError, ValueError, UnicodeError, AttributeError):
        pass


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
    def __init__(self, address, handler, *, tls=None):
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
        config = uvicorn.Config(app, access_log=False, log_config=None, lifespan='off',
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


def _raw_routes_get():
    return {
        '/api/health': lambda h, u, q, b: h._get_health(),
        '/api/events': lambda h, u, q, b: h._get_events(q),
        '/api/screen-pop/next': lambda h, u, q, b: h._get_screen_pop_next(q),
        '/api/chat/search': lambda h, u, q, b: h._get_chat_archive(u, q),
        '/api/chat/together': lambda h, u, q, b: h._get_chat_archive(u, q),
        '/api/peter-page/versions': lambda h, u, q, b: h._get_peter_page_versions(),
        '/api/memory/library': lambda h, u, q, b: h._get_memory(u, q),
        '/api/memory/read': lambda h, u, q, b: h._get_memory(u, q),
        '/api/memory/events': lambda h, u, q, b: h._get_memory(u, q),
        '/api/memory/event': lambda h, u, q, b: h._get_memory(u, q),
        '/api/attachment': lambda h, u, q, b: h._get_attachment(u, q),
        '/api/attachment-text': lambda h, u, q, b: h._get_attachment(u, q),
        '/api/config/overview': lambda h, u, q, b: h._get_config_overview(u, q),
        '/api/budget/summary': lambda h, u, q, b: h._get_budget_summary(u),
        '/api/pending-approvals': lambda h, u, q, b: h._get_pending_approvals(),
        '/api/diagnostics/memory-review': lambda h, u, q, b: h._get_memory_review(),
        '/api/stickers': lambda h, u, q, b: h._get_stickers(q),
        '/api/life': lambda h, u, q, b: h._get_life(q),
        '/api/wallet': lambda h, u, q, b: h._wallet(q=q),
        '/api/bookkeeping': lambda h, u, q, b: h._bookkeeping(q=q),
        '/api/windows-apps': lambda h, u, q, b: h._get_windows_apps(q),
        '/api/peter-page': lambda h, u, q, b: h._get_peter_page(q),
        '/api/instructions': lambda h, u, q, b: h._get_instructions(q),
        '/api/diagnostics/overview': lambda h, u, q, b: h._get_diagnostics(q),
        '/api/diagnostics/issues': lambda h, u, q, b: h._get_diagnostics(q),
        '/api/diagnostics/trace': lambda h, u, q, b: h._get_diagnostics(q),
        '/api/diagnostics/report': lambda h, u, q, b: h._get_diagnostics(q),
        '/api/desktop-icons/snapshots': lambda h, u, q, b: h._get_desktop_icon_snapshots(q),
        '/api/mcp': lambda h, u, q, b: h._get_mcp(q),
        '/api/request-snapshots': lambda h, u, q, b: h._get_request_snapshots(q),
        '/api/request-snapshot': lambda h, u, q, b: h._get_request_snapshot(q),
    }


def _raw_routes_post():
    routes = {
        '/api/screen-pop/claim': (lambda h, u, b: h._post_screen_pop(u, b), 'raw_screen_pop'),
        '/api/screen-pop/event': (lambda h, u, b: h._post_screen_pop(u, b), 'raw_screen_pop'),
        '/api/life': (lambda h, u, b: h._post_life(b), 'raw_life'),
        '/api/wallet': (lambda h, u, b: h._wallet(body=b), 'json'),
        '/api/bookkeeping': (lambda h, u, b: h._bookkeeping(body=b), 'json_peter'),
        '/api/stickers/upload': (lambda h, u, b: h._post_sticker_upload(b), 'raw_sticker'),
        '/api/media': (lambda h, u, b: h._post_upload(b, voice=False), 'raw_media'),
        '/api/voice': (lambda h, u, b: h._post_upload(b, voice=True), 'raw_voice'),
        '/api/chat/together': (lambda h, u, b: h._post_chat_archive(b), 'json'),
        '/api/chat/translate': (lambda h, u, b: h._post_translate(b), 'json'),
        '/api/message/action': (lambda h, u, b: h._post_message_action(b), 'json'),
        '/api/activity': (lambda h, u, b: h._post_switch(u.path, b), 'json'),
        '/api/glance': (lambda h, u, b: h._post_switch(u.path, b), 'json'),
        '/api/quiet-hours': (lambda h, u, b: h._post_switch(u.path, b), 'json'),
        '/api/stickers': (lambda h, u, b: h._post_stickers(b), 'json'),
        '/api/models': (lambda h, u, b: h._post_models(u, b), 'json'),
        '/api/models/use': (lambda h, u, b: h._post_models(u, b), 'json'),
        '/api/models/fetch': (lambda h, u, b: h._post_models(u, b), 'json'),
        '/api/pending-approvals': (lambda h, u, b: h._post_pending_approvals(b), 'json'),
        '/api/diagnostics/memory-review': (lambda h, u, b: h._post_memory_review(b), 'json'),
        '/api/send': (lambda h, u, b: h._post_send(b), 'json'),
        '/api/voice/retry': (lambda h, u, b: h._post_voice_retry(b), 'json'),
        '/api/approve': (lambda h, u, b: h._post_approve(b), 'json'),
        '/api/stop': (lambda h, u, b: h._post_stop(b), 'json'),
        '/api/desktop-icons/restore': (lambda h, u, b: h._post_desktop_icons_restore(b), 'json'),
        '/api/composing': (lambda h, u, b: h._post_composing(b), 'json'),
        '/api/request-reply': (lambda h, u, b: h._post_request_reply(b), 'json'),
        '/api/budget/category': (lambda h, u, b: h._post_category_budget(b), 'json'),
        '/api/mcp': (lambda h, u, b: h._post_mcp(b), 'json'),
        '/api/experience-memory': (lambda h, u, b: h._post_experience_memory(b), 'json'),
        '/api/work-checkpoint': (lambda h, u, b: h._post_work_checkpoint(b), 'json'),
        '/api/voice-style': (lambda h, u, b: h._post_voice_style(b), 'json'),
        '/api/instructions': (lambda h, u, b: h._post_instructions(b), 'json'),
        '/api/windows-apps': (lambda h, u, b: h._post_windows_apps(b), 'json'),
        '/api/peter-page': (lambda h, u, b: h._post_peter_page(b), 'json_peter'),
        '/api/exit': (lambda h, u, b: h._post_exit(b), 'json'),
    }
    for path in MEMORY_CHANGE_PATHS:
        routes[path] = (lambda h, u, b: h._post_memory_change(u, b), 'raw_memory')
    return routes


class LocalRequestHandler(ApiRoutes, HTTPTransport):
    GET_ROUTES = _raw_routes_get()
    POST_ROUTES = _raw_routes_post()
    BODY_RULES = {
        'json': (MAX_BODY, 'bad request'),
        'json_peter': (PETER_PAGE_BODY_LIMIT, 'bad request'),
        'raw_memory': (64 * 1024, '无效请求。'),
        'raw_screen_pop': (2048, 'invalid screen-pop request'),
        'raw_life': (20_000, 'invalid life record'),
        'raw_sticker': (3_300_000, 'bad request'),
        'raw_media': (MAX_MEDIA_BYTES * 2, 'invalid image'),
        'raw_voice': (MAX_VOICE_UPLOAD_BYTES * 2, 'invalid voice'),
    }

    @classmethod
    def _dispatcher(cls, server):
        async def dispatch(request: Request):
            method = request.method
            if method not in ('GET', 'POST'):
                return Response(status_code=501)
            raw_path = request.scope['raw_path'].decode('latin-1')
            handler = cls(server, request)
            url = request.url

            if method == 'GET':
                if raw_path.startswith('/game/'):
                    return await anyio.to_thread.run_sync(handler._get_game, raw_path)
                if raw_path.startswith('/media/'):
                    return await anyio.to_thread.run_sync(handler._get_media, url, query_dict(request))
                if raw_path.startswith('/sticker/'):
                    return await anyio.to_thread.run_sync(handler._get_sticker_file, url, query_dict(request))
                if raw_path.startswith('/api/brain/'):
                    if denied := handler._denial(handler.headers.get('X-Token')):
                        return denied
                    return await anyio.to_thread.run_sync(handler._get_brain, url, query_dict(request))
                action = cls.GET_ROUTES.get(raw_path)
                if action is None:
                    return http_response(404, {'error': 'not found'})
                if denied := handler._denial(handler.headers.get('X-Token')):
                    return denied
                query = query_dict(request)
                if raw_path == '/api/health':
                    return action(handler, url, query, None)
                return await anyio.to_thread.run_sync(action, handler, url, query, None)

            # POST
            if raw_path.startswith('/game/'):
                return await handler._handle_game_score(url)
            if raw_path.startswith('/api/brain/'):
                if denied := handler._denial(handler.headers.get('X-Token')):
                    return denied
                try:
                    body = await handler._read_json_body_async(MAX_BODY)
                except ValueError:
                    return http_response(400, {'error': 'bad request'})
                return await anyio.to_thread.run_sync(handler._post_brain, url, body)
            entry = cls.POST_ROUTES.get(raw_path)
            if entry is None:
                return http_response(404, {'error': 'not found'})
            if denied := handler._denial(handler.headers.get('X-Token')):
                return denied
            action, mode = entry
            limit, error = cls.BODY_RULES[mode]
            if raw_path == '/api/memory/edit':
                limit = MEMORY_EDIT_BODY_LIMIT
            try:
                if mode == 'raw_sticker' and handler.hub.sticker_library is None:
                    raise ValueError
                body = await handler._read_json_body_async(limit)
            except (ValueError, KeyError, TypeError, UnicodeError):
                return http_response(400, {'error': error})
            return await anyio.to_thread.run_sync(action, handler, url, body)

        return dispatch

    def _origin_error(self, *, allow_localhost=False, require_origin=False):
        port = self.server.server_address[1]
        hosts = {f'127.0.0.1:{port}'}
        if allow_localhost:
            hosts.add(f'localhost:{port}')
        if self.headers.get('Host') not in hosts:
            return 'host'
        origin = self.headers.get('Origin')
        if (require_origin or origin is not None) and origin not in {f'http://{host}' for host in hosts}:
            return 'origin'
        return None

    def _denial(self, supplied):
        error = self._origin_error(allow_localhost=True)
        if error is None and not hmac.compare_digest((supplied or '').encode(), self.server.token.encode()):
            error = 'token'
        if error:
            return http_response(403, {'error': error})

    @property
    def hub(self):
        return self.server.hub

    def chat_device(self):
        proof = self.headers.get('X-Veil-Gateway', '')
        if self.server.gateway_token and hmac.compare_digest(proof.encode(), self.server.gateway_token.encode()):
            return 'phone'
        origin = self.headers.get('Origin')
        if origin in {f'http://127.0.0.1:{self.server.server_address[1]}', f'http://localhost:{self.server.server_address[1]}'}:
            return 'desktop'
        return None

    def _game_origin_denial(self, *, post=False):
        error = self._origin_error(require_origin=post)
        if error is None and post and self.headers.get('Sec-Fetch-Site') not in (None, 'same-origin'):
            error = 'source'
        if error:
            return http_response(403, {'error': error})
