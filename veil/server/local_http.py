"""Loopback HTTP transport and endpoint handlers for the desktop."""
from veil.persona import persona_versions
from veil.prompts import instructions
import asyncio
import base64
import hmac
import socket

import anyio
import h11
import uvicorn
from starlette.requests import ClientDisconnect, Request
from starlette.responses import FileResponse, Response
from starlette.routing import Route
from uvicorn.protocols.http.h11_impl import H11Protocol
import json
import logging
import os
import re
import threading

from veil.chat.attachment_utils import (
    MAX_ATTACHMENT_BYTES, MAX_VIDEO_UPLOAD_BYTES, MAX_VOICE_UPLOAD_BYTES, MEDIA_ID_PATTERN, VOICE_MIME,
)
from veil.core.agent_types import identity_text, UserError
from veil.server.http_routes import (
    ApiRoutes, MAX_BODY, MEMORY_CHANGE_PATHS, MEMORY_EDIT_BODY_LIMIT, PETER_PAGE_BODY_LIMIT, SECURITY_HEADERS, http_response,
)

REQUEST_TIMEOUT = 15


profile_page_write_lock = threading.Lock()

MAX_MEDIA_BYTES = MAX_VIDEO_UPLOAD_BYTES

MAX_GENERATED_VOICE_BYTES = 25 * 1024 * 1024


def _get_desktop_icons_manager(hub):
    if hasattr(hub, 'desktop_icons_manager') and hub.desktop_icons_manager:
        return hub.desktop_icons_manager
    if hub.chat:
        mgr = getattr(hub.chat.windows_interaction, 'desktop_icons_manager', None)
        if mgr:
            return mgr
    from veil.windows.desktop_icons import DesktopIconsManager, FakeDesktopIconsBackend, Win32DesktopIconsBackend
    from veil.system.ledger_recovery import Store
    backend = Win32DesktopIconsBackend() if os.name == 'nt' else FakeDesktopIconsBackend()
    store = getattr(hub, 'store', None) or (getattr(hub.chat, 'store', None) if hub.chat else None)
    if store is None:
        store_root = getattr(hub, 'store_root', 'data')
        store = Store(store_root)
    cfg = hub.chat.cfg
    mgr = DesktopIconsManager(store=store, character_id=cfg.id, backend=backend, cfg=cfg)
    hub.desktop_icons_manager = mgr
    return mgr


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

    def _get_game(self, raw_path):
        parts = raw_path.split('/', 3)
        if len(parts) != 4:
            return http_response(404, {'error': 'game resource unavailable'})
        if denied := self._game_origin_denial():
            return denied
        from urllib.parse import unquote
        try:
            parts[3] = unquote(parts[3], errors='strict')
        except UnicodeError:
            return http_response(404, {'error': 'game resource unavailable'})
        manager = getattr(self.hub, 'game_manager', None)
        if manager is None:
            return http_response(404, {'error': 'game unavailable'})
        try:
            if parts[3] == 'veil-score.js':
                from veil.life.lab_games import score_helper
                _folder, _entry, game_id = manager._entry(parts[2])
                body = score_helper(parts[2], game_id).encode('utf-8')
                mime = 'text/javascript; charset=utf-8'
            else:
                body, mime = manager.resource(parts[2], parts[3])
        except (OSError, ValueError):
            return http_response(404, {'error': 'game resource unavailable'})
        from veil.life.lab_preview import _csp
        return http_response(200, body, mime, {
            'Content-Security-Policy': _csp(),
            'Cross-Origin-Resource-Policy': 'same-origin'})

    def _get_attachment(self, url, query):
        media_ids = query.get('id', [])
        if len(query) != 1 or len(media_ids) != 1 or not MEDIA_ID_PATTERN.fullmatch(media_ids[0]):
            return http_response(400, {'error': 'invalid attachment'})
        saved = self.hub.media.read_attachment(media_ids[0])
        if not saved:
            return http_response(404, {'error': 'attachment not found'})
        media, raw = saved
        if url.path == '/api/attachment':
            return http_response(200, {'attachment': media})
        elif media.get('view') != 'text':
            return http_response(415, {'error': 'attachment is not plain text'})
        else:
            try:
                return http_response(200, {'text': raw.decode('utf-8')})
            except UnicodeDecodeError:
                return http_response(415, {'error': 'attachment is not UTF-8 text'})

    def _get_stickers(self, _query):
        library = self.hub.sticker_library
        if library is None:
            return http_response(503, {'error': '表情包暂不可用。'})
        try:
            return http_response(200, library.snapshot())
        except ValueError as exc:
            return http_response(500, {'error': str(exc)})

    def _get_sticker_file(self, url, query):
        if denied := self._denial((query.get('t') or [''])[0]):
            return denied
        read = self.hub.sticker_library.read_file(url.path.rsplit('/', 1)[-1]) if self.hub.sticker_library else None
        if not read:
            return http_response(404, {'error': 'not found'})
        data, mime = read
        headers = {}
        if mime == 'image/svg+xml':
            headers['Content-Security-Policy'] = "default-src 'none'; style-src 'unsafe-inline'; img-src data:"
        return http_response(200, data, mime, headers)

    def _post_stickers(self, body):
        library = self.hub.sticker_library
        if library is None:
            return http_response(503, {'error': '表情包暂不可用。'})
        from veil.chat.stickers import StickerError, parse_sticker_text
        action = body.get('action')
        try:
            if action == 'add_pack':
                pack = library.add_pack(body.get('name'))
                result = {'pack': {'id': pack['id'], 'name': pack['name']}}
            elif action == 'rename_pack':
                library.rename_pack(body.get('id'), body.get('name'))
                result = {}
            elif action == 'delete_pack':
                library.delete_pack(body.get('id'))
                result = {}
            elif action == 'parse':
                rows, skipped = parse_sticker_text(body.get('text') if isinstance(body.get('text'), str) else '')
                result = {'rows': rows, 'skipped': skipped}
            elif action == 'add_links':
                rows = body.get('rows')
                if not isinstance(rows, list):
                    raise StickerError('没有可添加的链接。')
                added, failed = library.add_links(body.get('pack'), rows)
                result = {'added': added, 'failed': failed}
            elif action == 'rename':
                result = {'name': library.rename_sticker(body.get('id'), body.get('name'))}
            elif action == 'delete':
                library.delete_sticker(body.get('id'))
                result = {}
            else:
                return http_response(400, {'error': 'bad request'})
        except StickerError as exc:
            return http_response(400, {'error': str(exc)})
        except OSError:
            return http_response(500, {'error': '表情包没能保存到本机。'})
        return http_response(200, {'ok': True, **result, **library.snapshot()})

    def _post_sticker_upload(self, body):
        library = self.hub.sticker_library
        try:
            if library is None:
                raise ValueError
            raw = base64.b64decode(body['data'], validate=True)
            name, pack = body.get('name'), body.get('pack')
            if not isinstance(name, str) or not isinstance(pack, str):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return http_response(400, {'error': 'bad request'})
        from veil.chat.stickers import StickerError
        try:
            library.add_bytes(pack, name, raw)
        except StickerError as exc:
            return http_response(400, {'error': str(exc)})
        except OSError:
            return http_response(500, {'error': '表情包没能保存到本机。'})
        return http_response(200, {'ok': True, **library.snapshot()})

    def _wallet(self, body=None, q=None):
        from veil.life.wallet import snapshot, update
        if self.hub.chat is None:
            return http_response(503, {'error': '服务尚未就绪。'})
        if q or body is not None and (not isinstance(body, dict) or not isinstance(body.get('id'), str) or not body['id']):
            return http_response(400, {'error': 'Invalid wallet request.'})
        try:
            state = snapshot(self.hub.chat) if body is None else update(self.hub.chat, body, actor='user', record_id=body['id'])
            if body is None:
                from dotenv import dotenv_values
                from veil.core.runtime_env import env_file
                from urllib.parse import urlsplit
                from ipaddress import ip_address
                try:
                    url = urlsplit(dotenv_values(env_file(self.hub.chat.cfg), interpolate=False).get('VEIL_BOOKKEEPING_URL') or '')
                    host = ip_address(url.hostname or '')
                    if (url.port == 18771 and not (url.username or url.password or url.query or url.fragment)
                            and url.path in ('', '/') and (host.is_private or host.is_loopback)
                            and (url.scheme == 'https' or (url.scheme == 'http' and host.is_loopback))):
                        state['bookkeeping_url'] = url.geturl().rstrip('/')
                except (ValueError, OSError):
                    pass
            return http_response(200, state)
        except UserError as exc:
            return http_response(400, {'error': str(exc)})

    def _get_life(self, _query):
        if self.hub.chat is None:
            return http_response(503, {'error': '服务尚未就绪，请稍后重试。'})
        try:
            from veil.life.life_records import desktop_records
            return http_response(200, desktop_records(self.hub.chat))
        except (OSError, ValueError, UnicodeError, UserError):
            return http_response(500, {'error': '生活记录无法安全读取。'})

    def _get_screen_pop_next(self, query):
        if query:
            return http_response(400, {'error': 'query'})
        else:
            return http_response(200, {'commands': self.hub.screen_pop.pending()})

    def _get_desktop_icon_snapshots(self, _query):
        mgr = _get_desktop_icons_manager(self.hub)
        snapshots = mgr.list_snapshots(limit=10)
        return http_response(200, {'snapshots': snapshots})

    def _get_media(self, url, query):
        if denied := self._denial((query.get('t') or [''])[0]):
            return denied
        media_id = url.path.rsplit('/', 1)[-1].split('.', 1)[0]
        media = self.hub.media.info(media_id)
        if not media:
            return http_response(404, {'error': 'not found'})
        try:
            path = self.hub.media.root / media['filename']
            if media.get('kind') == 'attachment':
                saved = self.hub.media.read_attachment(media_id)
                if not saved:
                    raise OSError('attachment unavailable')
                _, attachment_data = saved
                size = len(attachment_data)
            else:
                attachment_data = None
            limit = (MAX_GENERATED_VOICE_BYTES if media.get('mime') == VOICE_MIME else
                     (MAX_VOICE_UPLOAD_BYTES if media.get('kind') == 'voice' else
                      (MAX_ATTACHMENT_BYTES if media.get('kind') == 'attachment' else MAX_MEDIA_BYTES)))
            if attachment_data is None:
                stat_result = path.stat()
                if not path.is_file() or stat_result.st_size > limit:
                    raise OSError('media unavailable')
                return FileResponse(path, media_type=media['mime'], stat_result=stat_result, headers=SECURITY_HEADERS)
            if size > limit:
                raise OSError('media too large')
            status = 200
            start, end = 0, size - 1
            range_header = self.headers.get('Range', '')
            range_match = (re.fullmatch(r'bytes=(\d*)-(\d*)', range_header.strip())
                           if len(range_header) <= 128 else None)
            if range_match:
                first, last = range_match.groups()
                if first:
                    start = int(first)
                    end = int(last) if last else size - 1
                elif last:
                    suffix_length = int(last)
                    start = max(0, size - suffix_length)
                    end = size - 1
                if start >= size or start > end or end < 0 or not first and not last:
                    return http_response(416, b'', media['mime'], {
                        'Accept-Ranges': 'bytes', 'Content-Range': f'bytes */{size}'})
                end = min(end, size - 1)
                status = 206
            length = max(0, end - start + 1)
            data = attachment_data[start:start + length]
        except OSError:
            return http_response(404, {'error': 'not found'})
        else:
            headers = {'Accept-Ranges': 'bytes'}
            content_type = media['mime']
            if media.get('kind') == 'attachment':
                if media.get('view') == 'html':
                    content_type = 'application/octet-stream'
                    headers['Content-Disposition'] = f'attachment; filename="{media["filename"]}"'
                elif media.get('view') == 'text':
                    content_type = 'text/plain; charset=utf-8'
            if status == 206:
                headers['Content-Range'] = f'bytes {start}-{end}/{size}'
            return http_response(status, data, content_type, headers)

    async def _handle_game_score(self, url):
        parts = url.path.split('/')
        if len(parts) != 4 or parts[3] != 'score':
            return http_response(404, {'error': 'game endpoint unavailable'})
        if denied := self._game_origin_denial(post=True):
            return denied
        manager = getattr(self.hub, 'game_manager', None)
        if manager is None:
            return http_response(404, {'error': 'game unavailable'})
        try:
            if self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
                raise ValueError('JSON is required.')
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= 2048:
                raise ValueError('Score body exceeds the limit.')
            raw_body = await self._read_body_async(2048)
        except ValueError as exc:
            return http_response(400, {'error': str(exc)})
        try:
            result = await anyio.to_thread.run_sync(manager.save, parts[2], raw_body)
        except ValueError as exc:
            return http_response(400, {'error': str(exc)})
        except OSError:
            return http_response(500, {'error': 'Score could not be saved.'})
        else:
            return http_response(200, result)

    def _post_screen_pop(self, url, body):
        if url.path == '/api/screen-pop/claim':
            if set(body) != {'id'} or not isinstance(body.get('id'), str):
                return http_response(400, {'error': 'invalid screen-pop id'})
            command = self.hub.screen_pop.claim(body['id'])
            if command is None:
                return http_response(409, {'error': 'screen-pop is no longer pending'})
            else:
                return http_response(200, {'command': command})
        event = body.get('event')
        expected = ({'id', 'event', 'style', 'total'} if event == 'shown'
                    else {'id', 'event', 'item'})
        if set(body) != expected:
            return http_response(409, {'error': 'screen-pop event was rejected'})
        try:
            accepted = self.hub.record_screen_pop_event(body)
        except (OSError, UserError):
            return http_response(500, {'error': 'screen-pop event could not be saved'})
        return http_response(200 if accepted else 409,
                   {'ok': True} if accepted else {'error': 'screen-pop event was rejected'})

    def _post_upload(self, body, *, voice=False):
        kind = 'voice' if voice else 'image'
        try:
            mime, encoded = body.get('mime'), body.get('data')
            if not isinstance(mime, str) or not isinstance(encoded, str):
                raise ValueError
            raw = base64.b64decode(encoded, validate=True)
            name = body.get('name', kind)
            if voice:
                media = self.hub.media.save_voice(mime, raw, name, duration=body.get('duration'))
            else:
                upload_id = body.get('upload_id')
                if upload_id is not None and (not isinstance(upload_id, str) or not re.fullmatch(r'[a-f0-9]{32}', upload_id)):
                    raise ValueError
                media = self.hub.media.save_media(mime, raw, name, **({'upload_id': upload_id} if upload_id else {}))
            if not media:
                raise ValueError
        except (ValueError, TypeError, base64.binascii.Error):
            return http_response(400, {'error': f'invalid {kind}'})
        except OSError:
            return http_response(500, {'error': f'{kind} storage failed'})
        if not voice:
            return http_response(201, {'ok': True, 'media': media})
        if body.get('send_first') is True:
            self.hub.start_voice_transcription(media['id'])
            media = self.hub.media.info(media['id'])
            return http_response(202, {'ok': True, 'media': media})
        else:
            transcript, error = self.hub.transcribe_voice(media['id'])
            media = self.hub.media.info(media['id'])
            return http_response(200, {'ok': True, 'media': media, 'transcript': transcript,
                             'transcription_error': error})

    def _post_desktop_icons_restore(self, body):
        from veil.windows.desktop_icons import DesktopIconsError
        mgr = _get_desktop_icons_manager(self.hub)
        snap_id = body.get('snapshot_id') if isinstance(body, dict) else None
        try:
            res = mgr.restore_snapshot(snapshot_id=snap_id)
            return http_response(200, {'ok': True, 'result': res})
        except (DesktopIconsError, UserError, ValueError, OSError) as exc:
            return http_response(400, {'error': str(exc)})

    def _post_switch(self, path, body):
        enabled = body.get('enabled')
        if not isinstance(enabled, bool):
            return http_response(400, {'error': 'enabled'})
        try:
            if path == '/api/activity':
                if not self.hub.set_activity(enabled):
                    return http_response(409, {'error': 'stopping'})
            elif path == '/api/glance':
                if not self.hub.set_glance(enabled):
                    return http_response(409, {'error': 'unavailable'})
                enabled = self.hub.glance.enabled()
            else:
                if not self.hub.set_quiet_hours(enabled):
                    return http_response(409, {'error': 'unavailable'})
                enabled = self.hub.autonomy.quiet_enabled()
        except UserError as exc:
            return http_response(500, {'error': str(exc)})
        return http_response(200, {'ok': True, 'enabled': enabled})

    def _post_models(self, url, body):
        from veil.core.model_settings import SettingsConflict, SettingsError
        try:
            with self.hub.cond:
                if self.hub.stopping or self.hub.stopped or self.hub.chat is None or self.hub.chat.cfg.models is None:
                    return http_response(409, {'error': 'unavailable'})
            if url.path == '/api/models/fetch':
                fetched = self.hub.chat.cfg.models.fetch_models(
                    endpoint_id=body.get('endpoint_id'),
                    base_url=body.get('base_url'),
                    key=body.get('key'),
                )
                return http_response(200, {'ok': True, 'models': fetched})
            if url.path == '/api/models':
                view = self.hub.save_models(body)
            else:
                view = self.hub.use_model(body.get('role'), body.get('model'))
        except SettingsConflict as exc:
            return http_response(409, {'ok': False, 'message': str(exc), 'models': self.hub.models_view})
        except SettingsError as exc:
            return http_response(400, {'ok': False, 'message': str(exc)})
        except OSError:
            return http_response(500, {'ok': False, 'message': '模型设置保存结果未确认，请检查磁盘权限，重启后核对再重试。'})
        else:
            return http_response(200, {'ok': True, 'models': view})

    def _windows_apps_path(self):
        chat = self.hub.chat
        interaction = chat.windows_interaction if chat else None
        return getattr(interaction, 'approved_apps_path', None), interaction

    def _windows_apps_view(self, path, interaction):
        from veil.windows.windows_interaction import list_approved_apps
        approved = list_approved_apps(path) if path else []
        ids = {row['app_id'] for row in approved}
        builtin, candidates = [], []
        if interaction is not None:
            builtin = [{'app_id': a, 'label': app['label']} for a, app in interaction.applications.items() if a not in ids]
            candidates = interaction.list_candidates()
        return {'apps': approved, 'builtin': builtin, 'candidates': candidates}

    def _get_windows_apps(self, _query):
        path, interaction = self._windows_apps_path()
        try:
            view = self._windows_apps_view(path, interaction)
        except UserError as exc:
            return http_response(500, {'error': str(exc)})
        return http_response(200, view)

    def _get_instructions(self, _query):
        try:
            return http_response(200, instructions.page(self.hub.chat) if self.hub.chat else {'categories': [], 'generated_at': ''})
        except UserError as exc:
            return http_response(400, {'error': str(exc)})
        except OSError as exc:
            return http_response(500, {'error': f'读取指令清单失败：{exc}'})


    def _post_instructions(self, body):
        try:
            return http_response(200, instructions.save_page(self.hub.chat, body))
        except UserError as exc:
            return http_response(400, {'error': str(exc)})
        except OSError as exc:
            return http_response(500, {'error': f'保存指令失败：{exc}'})

    def _get_peter_page(self, query):
        try:
            if query == {'view': ['cognition']}:
                from veil.brain.brain_p4_api import consolidation_status, learned_versions
                profile = getattr(self.hub.chat, 'profile', None)
                learned = profile.status(with_text=True) if profile else None
                try:
                    versions = learned_versions(self.hub)
                except (UserError, OSError, AttributeError, TypeError, ValueError) as exc:
                    logging.getLogger(__name__).warning('Cognition version history unavailable: %s', type(exc).__name__)
                    versions = []
                return http_response(200, {
                    'learned': learned, 'versions': versions,
                    'consolidation': consolidation_status(self.hub),
                })
            data = persona_versions.peter_page(self.hub.chat)
            if isinstance(data, dict) and isinstance(data.get('learned'), dict):
                from veil.brain.profile_maintenance import cognition_budget_for
                data['learned']['budget'] = cognition_budget_for(data['learned'])
            return http_response(200, data)
        except UserError as exc:
            return http_response(400, {'error': str(exc)})
        except OSError as exc:
            return http_response(500, {'error': identity_text(f'读取 {{character_name}} 页失败：{exc}', getattr(self.hub.chat, 'cfg', None))})

    def _post_peter_page(self, body):
        # The page body is only allowed past the normal JSON bound for the optional identity image.
        if not (isinstance(body, dict) and body.get('action') == 'save_identity_reference'):
            if len(json.dumps(body, ensure_ascii=False).encode('utf-8')) > MAX_BODY:
                return http_response(400, {'error': '保存内容过大；请缩短后再试。'})
        try:
            with profile_page_write_lock:
                data = persona_versions.save_peter_page(self.hub.chat, body)
            return http_response(200, data)
        except UserError as exc:
            text = str(exc)
            return http_response(409 if ('又改过' in text or '覆盖' in text) else 400, {'error': text})
        except OSError as exc:
            return http_response(500, {'error': f'保存失败：{exc}'})

    def _post_windows_apps(self, body):
        """Lan adds an open app to Peter's list, or removes one she added (both take effect at once)."""
        path, interaction = self._windows_apps_path()
        body = body if isinstance(body, dict) else {}
        try:
            if path is not None and isinstance(body.get('add'), str):
                if interaction is None or not interaction.approve_open_app(body['add']):
                    return http_response(400, {'error': '没找到这个软件的窗口，请先把它打开再添加。'})
            elif not (path is not None and isinstance(body.get('remove'), str)
                      and interaction.revoke_approved_app(body['remove'])):
                return http_response(400, {'error': 'remove'})
            return http_response(200, self._windows_apps_view(path, interaction))
        except UserError as exc:
            return http_response(400, {'error': str(exc)})
        except OSError as exc:
            return http_response(500, {'error': f'保存失败：{exc}'})


    def _post_experience_memory(self, body):
        enabled = body.get('enabled')
        experience = getattr(self.hub.chat, 'experience', None)
        if experience is None:
            return http_response(409, {'error': 'unavailable'})
        else:
            try:
                if 'daily_budget_cny' in body:
                    experience.set_daily_budget(body['daily_budget_cny'])
                elif isinstance(enabled, bool):
                    experience.set_enabled(enabled)
                else:
                    return http_response(400, {'error': 'enabled or daily_budget_cny required'})
                return http_response(200, {'ok': True, 'experience': experience.status()})
            except ValueError as exc:
                return http_response(400, {'error': str(exc)})
            except (OSError, UserError) as exc:
                return http_response(500, {'error': str(exc)})

    def _post_work_checkpoint(self, body):
        checkpoint = getattr(self.hub.chat, 'investigation', None)
        checkpoint_id = body.get('id')
        if checkpoint is None:
            return http_response(409, {'error': 'unavailable'})
        elif body.get('action') != 'close' or not isinstance(checkpoint_id, str) or not checkpoint_id:
            return http_response(400, {'error': 'action'})
        else:
            try:
                checkpoint.close_work(checkpoint_id)
                return http_response(200, {'ok': True, 'work_checkpoint': checkpoint.work_view()})
            except UserError as exc:
                return http_response(409, {'error': str(exc)})
            except OSError as exc:
                return http_response(500, {'error': str(exc)})

    def _post_voice_style(self, body):
        # Ticket 355: Lan switches his "how I talk" reference on or off, or saves an edited text.
        voice_style = getattr(self.hub.chat, 'voice_style', None)
        enabled, text = body.get('enabled'), body.get('text')
        if (enabled is None) == (text is None) or (enabled is not None and not isinstance(enabled, bool)) \
                or (text is not None and not isinstance(text, str)):
            return http_response(400, {'error': 'enabled or text'})
        elif voice_style is None:
            return http_response(409, {'error': 'unavailable'})
        else:
            try:
                if text is not None:
                    voice_style.save(text)
                else:
                    voice_style.set_enabled(enabled)
                return http_response(200, {'ok': True, 'voice_style': voice_style.status(with_text=True)})
            except UserError as exc:
                return http_response(400, {'error': str(exc)})
            except OSError as exc:
                return http_response(500, {'error': str(exc)})

    def _post_exit(self, _body):
        state = self.hub.request_stop()
        active = state in {'accepted', 'stopping'}
        return http_response(202 if active else 200, {'ok': True, 'state': state if active else 'stopped'})

    def _post_life(self, body):
        try:
            from veil.life.life_records import edit_desktop_record
            if self.hub.chat is None:
                return http_response(409, {'error': identity_text('{character_name} 尚未就绪。', getattr(self.hub.chat, 'cfg', None))})
            return http_response(*edit_desktop_record(self.hub.chat, body))
        except (ValueError, TypeError, UnicodeError):
            return http_response(400, {'error': 'invalid life record'})
