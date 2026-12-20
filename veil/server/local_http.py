"""Loopback HTTP transport and endpoint handlers for the desktop."""
from veil.persona import persona_versions
from veil.prompts import instructions
import base64
import hmac
import socket

import anyio
import uvicorn
from anyio.from_thread import run
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import FileResponse, Response
from starlette.routing import Route
import json
import os
import re
import threading
from urllib.parse import parse_qs, urlparse

from veil.chat.attachment_utils import MAX_ATTACHMENT_BYTES, MAX_PHOTO_BYTES, MAX_VOICE_UPLOAD_BYTES, MEDIA_ID_PATTERN, VOICE_MIME
from veil.core.agent_types import identity_text, UserError
from veil.server.http_routes import ApiRoutes, MAX_BODY, MEMORY_CHANGE_PATHS


profile_page_write_lock = threading.Lock()

MAX_MEDIA_BYTES = MAX_PHOTO_BYTES

MAX_GENERATED_VOICE_BYTES = 25 * 1024 * 1024


def _get_desktop_icons_manager(hub):
    if hasattr(hub, 'desktop_icons_manager') and hub.desktop_icons_manager:
        return hub.desktop_icons_manager
    if hub.chat:
        tools = getattr(hub.chat, 'tools', None)
        if tools:
            mgr = getattr(getattr(tools, 'windows_interaction_tools', None), 'desktop_icons_manager', None)
            if not mgr and hasattr(tools, 'files'):
                mgr = getattr(getattr(tools.files, 'windows_interaction_tools', None), 'desktop_icons_manager', None)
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


class HTTPTransport:
    """Translate domain handlers into Starlette request and response objects."""

    def __init__(self, server, request: Request):
        self.server = server
        self.request = request
        scope = request.scope
        self.headers = request.headers
        self.client_address = scope['client']
        self.path = scope['raw_path'].decode('latin-1')
        if scope['query_string']:
            self.path += '?' + scope['query_string'].decode('latin-1')

    async def _body(self, length):
        data = bytearray()
        try:
            with anyio.fail_after(15):
                async for chunk in self.request.stream():
                    if len(data) + len(chunk) > length:
                        raise ValueError('invalid request')
                    data.extend(chunk)
        except (TimeoutError, ClientDisconnect):
            raise ValueError('invalid request') from None
        if len(data) != length:
            raise ValueError('invalid request')
        return bytes(data)

    def _read_body(self, limit, *, allow_empty=False):
        length = int(self.headers.get('Content-Length') or 0)
        if not (0 if allow_empty else 1) <= length <= limit or self.headers.get('Transfer-Encoding'):
            raise ValueError('invalid body')
        return run(self._body, length) if length else b''

    @staticmethod
    def _json_object(body):
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError):
            raise ValueError('invalid JSON request') from None
        if not isinstance(payload, dict):
            raise ValueError('invalid request')
        return payload

    def _read_json_body(self, limit):
        return self._json_object(self._read_body(limit))

    def _send(self, code, body, ctype='application/json; charset=utf-8', extra_headers=None):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode('utf-8')
        headers = {'Content-Type': ctype, 'Cache-Control': 'no-store',
                   'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer'}
        headers.update(extra_headers or {})
        self.response = Response(data, status_code=code, headers=headers)


class Listener:
    def __init__(self, address, handler, *, tls=None):
        self.socket = socket.socket()
        try:
            self.socket.bind(address)
            self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.socket.listen()
        except OSError:
            self.socket.close()
            raise
        self.server_address = self.socket.getsockname()
        self.RequestHandlerClass = handler
        self.scheme = 'https' if tls else 'http'
        app = Starlette(routes=handler.routes(self), exception_handlers={405: self.unsupported})
        app.router.redirect_slashes = False
        config = uvicorn.Config(app, access_log=False, log_config=None, lifespan='off',
                                proxy_headers=False, ws='none', timeout_graceful_shutdown=5)
        try:
            config.load()
        except BaseException:
            self.socket.close()
            raise
        config.ssl = tls
        self.server = uvicorn.Server(config)

    @staticmethod
    async def unsupported(_request, _exc):
        return Response(status_code=501)

    def serve_forever(self):
        self.thread = threading.current_thread()
        try:
            self.server.run(sockets=[self.socket])
        finally:
            self.socket.close()

    def shutdown(self):
        self.server.should_exit = True
        thread = getattr(self, 'thread', None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=7)

    def server_close(self):
        self.socket.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.server_close()


class LocalRequestHandler(ApiRoutes, HTTPTransport):
    @classmethod
    def routes(cls, server):
        def endpoint(method, path, action, mode):
            def respond(request: Request):
                if request.method != method:
                    return Response(status_code=501)
                handler = cls(server, request)
                url = urlparse(handler.path)
                raw_match = (url.path.startswith(path.split('{', 1)[0]) if '{' in path
                             else url.path == path)
                if not raw_match or mode != 'public':
                    if not handler._guard(handler.headers.get('X-Token')):
                        return handler.response
                if mode == 'json':
                    try:
                        body = handler._read_json_body(MAX_BODY)
                    except ValueError:
                        handler._send(400, {'error': 'bad request'})
                        return handler.response
                else:
                    body = None
                if raw_match:
                    action(handler, url, parse_qs(url.query), body)
                else:
                    handler._send(404, {'error': 'not found'})
                return handler.response
            return Route(path, respond, methods=[method])

        def get(action, *paths, mode='query'):
            return (endpoint('GET', path, action, mode) for path in paths)

        def post(action, *paths, mode='json'):
            return (endpoint('POST', path, action, mode) for path in paths)

        def missing(handler, *_):
            handler._send(404, {'error': 'not found'})

        return [
            *get(lambda h, u, q, b: h._get_game(u), '/game/{path:path}', mode='public'),
            *get(lambda h, u, q, b: h._get_media(u, q), '/media/{path:path}', mode='public'),
            *get(lambda h, u, q, b: h._get_sticker_file(u, q), '/sticker/{path:path}', mode='public'),
            *get(lambda h, u, q, b: h._get_health(), '/api/health'),
            *get(lambda h, u, q, b: h._get_chat_archive(u, q), '/api/chat/search', '/api/chat/together'),
            *get(lambda h, u, q, b: h._get_brain(u, q), '/api/brain/{path:path}'),
            *get(lambda h, u, q, b: h._get_peter_page_versions(), '/api/peter-page/versions'),
            *get(lambda h, u, q, b: h._get_memory(u, q), '/api/memory/library', '/api/memory/read',
                 '/api/memory/events', '/api/memory/event'),
            *get(lambda h, u, q, b: h._get_attachment(u, q), '/api/attachment', '/api/attachment-text'),
            *get(lambda h, u, q, b: h._get_config_overview(u, q), '/api/config/overview'),
            *get(lambda h, u, q, b: h._get_budget_summary(u), '/api/budget/summary'),
            *get(lambda h, u, q, b: h._get_pending_approvals(), '/api/pending-approvals'),
            *get(lambda h, u, q, b: h._get_memory_review(), '/api/diagnostics/memory-review'),
            *post(lambda h, u, q, b: h._post_game_score(u), '/game/{path:path}', mode='public'),
            *post(lambda h, u, q, b: h._post_screen_pop(u), '/api/screen-pop/claim', '/api/screen-pop/event', mode='raw'),
            *post(lambda h, u, q, b: h._post_memory_change(u), *MEMORY_CHANGE_PATHS, mode='raw'),
            *post(lambda h, u, q, b: h._post_life(), '/api/life', mode='raw'),
            *post(lambda h, u, q, b: h._post_sticker_upload(), '/api/stickers/upload', mode='raw'),
            *post(lambda h, u, q, b: h._post_upload(), '/api/media', mode='raw'),
            *post(lambda h, u, q, b: h._post_upload(voice=True), '/api/voice', mode='raw'),
            *post(lambda h, u, q, b: h._post_chat_archive(b), '/api/chat/together'),
            *post(lambda h, u, q, b: h._post_translate(b), '/api/chat/translate'),
            *post(lambda h, u, q, b: h._post_message_action(b), '/api/message/action'),
            *post(lambda h, u, q, b: h._post_switch(u.path, b), '/api/activity', '/api/glance', '/api/quiet-hours'),
            *post(lambda h, u, q, b: h._post_stickers(b), '/api/stickers'),
            *post(lambda h, u, q, b: h._post_models(u, b), '/api/models', '/api/models/use', '/api/models/fetch'),
            *post(lambda h, u, q, b: h._post_brain(u, b), '/api/brain/{path:path}'),
            *post(lambda h, u, q, b: h._post_pending_approvals(b), '/api/pending-approvals'),
            *post(lambda h, u, q, b: h._post_memory_review(b), '/api/diagnostics/memory-review'),
            *post(lambda h, u, q, b: h._post_maintenance(u, b), '/api/diagnostics/handoff', '/api/diagnostics/verify-tool'),
            *post(lambda h, u, q, b: h._post_send(b), '/api/send'),
            *post(lambda h, u, q, b: h._post_voice_retry(b), '/api/voice/retry'),
            *post(lambda h, u, q, b: h._post_approve(b), '/api/approve'),
            *post(lambda h, u, q, b: h._post_stop(b), '/api/stop'),
            *post(lambda h, u, q, b: h._post_desktop_icons_restore(b), '/api/desktop-icons/restore'),
            *post(lambda h, u, q, b: h._post_composing(b), '/api/composing'),
            *post(lambda h, u, q, b: h._post_request_reply(b), '/api/request-reply'),
            *post(lambda h, u, q, b: h._post_category_budget(b), '/api/budget/category'),
            *post(lambda h, u, q, b: h._post_mcp(b), '/api/mcp'),
            *post(lambda h, u, q, b: h._post_experience_memory(b), '/api/experience-memory'),
            *post(lambda h, u, q, b: h._post_work_checkpoint(b), '/api/work-checkpoint'),
            *post(lambda h, u, q, b: h._post_voice_style(b), '/api/voice-style'),
            *post(lambda h, u, q, b: h._post_instructions(b), '/api/instructions'),
            *post(lambda h, u, q, b: h._post_windows_apps(b), '/api/windows-apps'),
            *post(lambda h, u, q, b: h._post_peter_page(b), '/api/peter-page'),
            *post(lambda h, u, q, b: h._post_exit(b), '/api/exit'),
            *get(lambda h, u, q, b: h._get_stickers(q), '/api/stickers'),
            *get(lambda h, u, q, b: h._get_life(q), '/api/life'),
            *get(lambda h, u, q, b: h._get_windows_apps(q), '/api/windows-apps'),
            *get(lambda h, u, q, b: h._get_peter_page(q), '/api/peter-page'),
            *get(lambda h, u, q, b: h._get_instructions(q), '/api/instructions'),
            *get(lambda h, u, q, b: h._get_diagnostics(q), '/api/diagnostics/overview', '/api/diagnostics/links',
                 '/api/diagnostics/issues', '/api/diagnostics/trace', '/api/diagnostics/report'),
            *get(lambda h, u, q, b: h._get_desktop_icon_snapshots(q), '/api/desktop-icons/snapshots'),
            *get(lambda h, u, q, b: h._get_events(q), '/api/events'),
            *get(lambda h, u, q, b: h._get_mcp(q), '/api/mcp'),
            *get(lambda h, u, q, b: h._get_request_snapshots(q), '/api/request-snapshots'),
            *get(lambda h, u, q, b: h._get_request_snapshot(q), '/api/request-snapshot'),
            *get(lambda h, u, q, b: h._get_screen_pop_next(q), '/api/screen-pop/next'),
            *get(missing, '/{path:path}'),
            *post(missing, '/{path:path}'),
        ]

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

    def _guard(self, supplied):
        error = self._origin_error(allow_localhost=True)
        if error is None and not hmac.compare_digest((supplied or '').encode(), self.token.encode()):
            error = 'token'
        if error:
            self._send(403, {'error': error})
        return error is None

    gateway_token = None

    def chat_device(self):
        proof = self.headers.get('X-Veil-Gateway', '')
        if self.gateway_token and hmac.compare_digest(proof.encode(), self.gateway_token.encode()):
            return 'phone'
        origin = self.headers.get('Origin')
        if origin in {f'http://127.0.0.1:{self.server.server_address[1]}', f'http://localhost:{self.server.server_address[1]}'}:
            return 'desktop'
        return None

    def _game_origin_guard(self, *, post=False):
        error = self._origin_error(require_origin=post)
        if error is None and post and self.headers.get('Sec-Fetch-Site') not in (None, 'same-origin'):
            error = 'source'
        if error:
            self._send(403, {'error': error})
        return error is None

    def _get_game(self, url):
        parts = url.path.split('/', 3)
        if len(parts) != 4:
            self._send(404, {'error': 'game resource unavailable'})
            return
        if not self._game_origin_guard():
            return
        from urllib.parse import unquote
        try:
            parts[3] = unquote(parts[3], errors='strict')
        except UnicodeError:
            self._send(404, {'error': 'game resource unavailable'})
            return
        manager = getattr(self.hub, 'game_manager', None)
        if manager is None:
            self._send(404, {'error': 'game unavailable'})
            return
        try:
            if parts[3] == 'veil-score.js':
                from veil.life.lab_games import score_helper
                _folder, _entry, game_id = manager._entry(parts[2])
                body = score_helper(parts[2], game_id).encode('utf-8')
                mime = 'text/javascript; charset=utf-8'
            else:
                body, mime = manager.resource(parts[2], parts[3])
        except (OSError, ValueError):
            self._send(404, {'error': 'game resource unavailable'})
            return
        from veil.life.lab_preview import _csp
        self._send(200, body, mime, {
            'Content-Security-Policy': _csp(),
            'Cross-Origin-Resource-Policy': 'same-origin'})
        return

    def _get_attachment(self, url, query):
        media_ids = query.get('id', [])
        if len(query) != 1 or len(media_ids) != 1 or not MEDIA_ID_PATTERN.fullmatch(media_ids[0]):
            self._send(400, {'error': 'invalid attachment'})
            return
        saved = self.hub.media.read_attachment(media_ids[0])
        if not saved:
            self._send(404, {'error': 'attachment not found'})
            return
        media, raw = saved
        if url.path == '/api/attachment':
            self._send(200, {'attachment': media})
        elif media.get('view') != 'text':
            self._send(415, {'error': 'attachment is not plain text'})
        else:
            try:
                self._send(200, {'text': raw.decode('utf-8')})
            except UnicodeDecodeError:
                self._send(415, {'error': 'attachment is not UTF-8 text'})

    def _get_stickers(self, _query):
        library = self.hub.sticker_library
        if library is None:
            self._send(503, {'error': '表情包暂不可用。'})
            return
        try:
            self._send(200, library.snapshot())
        except ValueError as exc:
            self._send(500, {'error': str(exc)})

    def _get_sticker_file(self, url, query):
        if not self._guard((query.get('t') or [''])[0]):
            return
        read = self.hub.sticker_library.read_file(url.path.rsplit('/', 1)[-1]) if self.hub.sticker_library else None
        if not read:
            self._send(404, {'error': 'not found'})
            return
        data, mime = read
        headers = {}
        if mime == 'image/svg+xml':
            headers['Content-Security-Policy'] = "default-src 'none'; style-src 'unsafe-inline'; img-src data:"
        self._send(200, data, mime, headers)

    def _post_stickers(self, body):
        library = self.hub.sticker_library
        if library is None:
            self._send(503, {'error': '表情包暂不可用。'})
            return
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
                self._send(400, {'error': 'bad request'})
                return
        except StickerError as exc:
            self._send(400, {'error': str(exc)})
            return
        except OSError:
            self._send(500, {'error': '表情包没能保存到本机。'})
            return
        self._send(200, {'ok': True, **result, **library.snapshot()})

    def _post_sticker_upload(self):
        library = self.hub.sticker_library
        try:
            if library is None:
                raise ValueError
            body = self._read_json_body(3_300_000)
            raw = base64.b64decode(body['data'], validate=True)
            name, pack = body.get('name'), body.get('pack')
            if not isinstance(name, str) or not isinstance(pack, str):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            self._send(400, {'error': 'bad request'})
            return
        from veil.chat.stickers import StickerError
        try:
            library.add_bytes(pack, name, raw)
        except StickerError as exc:
            self._send(400, {'error': str(exc)})
            return
        except OSError:
            self._send(500, {'error': '表情包没能保存到本机。'})
            return
        self._send(200, {'ok': True, **library.snapshot()})

    def _get_life(self, _query):
        if self.hub.chat is None:
            self._send(503, {'error': '服务尚未就绪，请稍后重试。'})
            return
        try:
            from veil.life.life_records import desktop_records
            self._send(200, desktop_records(self.hub.chat))
        except (OSError, ValueError, UnicodeError, UserError):
            self._send(500, {'error': '生活记录无法安全读取。'})

    def _get_screen_pop_next(self, query):
        if query:
            self._send(400, {'error': 'query'})
        else:
            self._send(200, {'commands': self.hub.next_screen_pop()})

    def _get_desktop_icon_snapshots(self, _query):
        mgr = _get_desktop_icons_manager(self.hub)
        snapshots = mgr.list_snapshots(limit=10)
        self._send(200, {'snapshots': snapshots})

    def _get_media(self, url, query):
        if not self._guard((query.get('t') or [''])[0]):
            return
        media_id = url.path.rsplit('/', 1)[-1].split('.', 1)[0]
        media = self.hub.media.info(media_id)
        if not media:
            self._send(404, {'error': 'not found'})
            return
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
                self.response = FileResponse(path, media_type=media['mime'], stat_result=stat_result, headers={
                    'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
                    'Referrer-Policy': 'no-referrer',
                })
                return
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
                    self._send(416, b'', media['mime'], {
                        'Accept-Ranges': 'bytes', 'Content-Range': f'bytes */{size}'})
                    return
                end = min(end, size - 1)
                status = 206
            length = max(0, end - start + 1)
            data = attachment_data[start:start + length]
        except OSError:
            self._send(404, {'error': 'not found'})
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
            self._send(status, data, content_type, headers)

    def _post_game_score(self, url):
        parts = url.path.split('/')
        if len(parts) != 4 or parts[3] != 'score':
            self._send(404, {'error': 'game endpoint unavailable'})
            return
        if not self._game_origin_guard(post=True):
            return
        manager = getattr(self.hub, 'game_manager', None)
        if manager is None:
            self._send(404, {'error': 'game unavailable'})
            return
        try:
            if self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
                raise ValueError('JSON is required.')
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= 2048:
                raise ValueError('Score body exceeds the limit.')
            result = manager.save(parts[2], self._read_body(2048))
        except ValueError as exc:
            self._send(400, {'error': str(exc)})
        except OSError:
            self._send(500, {'error': 'Score could not be saved.'})
        else:
            self._send(200, result)
        return

    def _post_screen_pop(self, url):
        try:
            body = self._read_json_body(2048)
        except (ValueError, TypeError, UnicodeError):
            self._send(400, {'error': 'invalid screen-pop request'})
            return
        if url.path == '/api/screen-pop/claim':
            if set(body) != {'id'} or not isinstance(body.get('id'), str):
                self._send(400, {'error': 'invalid screen-pop id'})
                return
            command = self.hub.claim_screen_pop(body['id'])
            if command is None:
                self._send(409, {'error': 'screen-pop is no longer pending'})
            else:
                self._send(200, {'command': command})
            return
        event = body.get('event')
        expected = ({'id', 'event', 'style', 'total'} if event == 'shown'
                    else {'id', 'event', 'item'})
        if set(body) != expected:
            self._send(409, {'error': 'screen-pop event was rejected'})
            return
        try:
            accepted = self.hub.record_screen_pop_event(body)
        except (OSError, UserError):
            self._send(500, {'error': 'screen-pop event could not be saved'})
            return
        self._send(200 if accepted else 409,
                   {'ok': True} if accepted else {'error': 'screen-pop event was rejected'})
        return

    def _post_upload(self, *, voice=False):
        kind = 'voice' if voice else 'image'
        try:
            body = self._read_json_body((MAX_VOICE_UPLOAD_BYTES if voice else MAX_MEDIA_BYTES) * 2)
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
            return self._send(400, {'error': f'invalid {kind}'})
        except OSError:
            return self._send(500, {'error': f'{kind} storage failed'})
        if not voice:
            return self._send(201, {'ok': True, 'media': media})
        if body.get('send_first') is True:
            self.hub.start_voice_transcription(media['id'])
            media = self.hub.media.info(media['id'])
            self._send(202, {'ok': True, 'media': media})
        else:
            transcript, error = self.hub.transcribe_voice(media['id'])
            media = self.hub.media.info(media['id'])
            self._send(200, {'ok': True, 'media': media, 'transcript': transcript,
                             'transcription_error': error})
        return

    def _post_desktop_icons_restore(self, body):
        from veil.windows.desktop_icons import DesktopIconsError
        mgr = _get_desktop_icons_manager(self.hub)
        snap_id = body.get('snapshot_id') if isinstance(body, dict) else None
        try:
            res = mgr.restore_snapshot(snapshot_id=snap_id)
            self._send(200, {'ok': True, 'result': res})
        except (DesktopIconsError, UserError, ValueError, OSError) as exc:
            self._send(400, {'error': str(exc)})

    def _post_switch(self, path, body):
        enabled = body.get('enabled')
        if not isinstance(enabled, bool):
            return self._send(400, {'error': 'enabled'})
        try:
            if path == '/api/activity':
                if not self.hub.set_activity(enabled):
                    return self._send(409, {'error': 'stopping'})
            elif path == '/api/glance':
                if not self.hub.set_glance(enabled):
                    return self._send(409, {'error': 'unavailable'})
                enabled = self.hub.glance.enabled()
            else:
                if not self.hub.set_quiet_hours(enabled):
                    return self._send(409, {'error': 'unavailable'})
                enabled = self.hub.autonomy.quiet_enabled()
        except UserError as exc:
            return self._send(500, {'error': str(exc)})
        self._send(200, {'ok': True, 'enabled': enabled})

    def _post_models(self, url, body):
        from veil.core.model_settings import SettingsError
        try:
            with self.hub.cond:
                if self.hub.stopping or self.hub.stopped or self.hub.chat is None or self.hub.chat.cfg.models is None:
                    self._send(409, {'error': 'unavailable'})
                    return
            if url.path == '/api/models/fetch':
                fetched = self.hub.chat.cfg.models.fetch_models(
                    endpoint_id=body.get('endpoint_id'),
                    base_url=body.get('base_url'),
                    key=body.get('key'),
                )
                self._send(200, {'ok': True, 'models': fetched})
                return
            if url.path == '/api/models':
                view = self.hub.save_models(body)
            else:
                view = self.hub.use_model(body.get('role'), body.get('model'))
        except SettingsError as exc:
            self._send(400, {'ok': False, 'message': str(exc)})
        except OSError:
            self._send(500, {'ok': False, 'message': '模型设置保存结果未确认，请检查磁盘权限，重启后核对再重试。'})
        else:
            self._send(200, {'ok': True, 'models': view})

    def _windows_apps_path(self):
        chat = self.hub.chat
        tools = getattr(chat, 'tools', None) if chat else None
        files = getattr(tools, 'files', None) or tools
        interaction = getattr(files, 'windows_interaction_tools', None)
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
            self._send(500, {'error': str(exc)})
            return
        self._send(200, view)

    def _get_instructions(self, _query):
        try:
            self._send(200, instructions.page(self.hub.chat) if self.hub.chat else {'categories': [], 'generated_at': ''})
        except UserError as exc:
            self._send(400, {'error': str(exc)})
        except OSError as exc:
            self._send(500, {'error': f'读取指令清单失败：{exc}'})


    def _post_instructions(self, body):
        try:
            self._send(200, instructions.save_page(self.hub.chat, body))
        except UserError as exc:
            self._send(400, {'error': str(exc)})
        except OSError as exc:
            self._send(500, {'error': f'保存指令失败：{exc}'})

    def _get_peter_page(self, _query):
        try:
            data = persona_versions.peter_page(self.hub.chat)
            if isinstance(data, dict) and isinstance(data.get('learned'), dict):
                from veil.brain.profile_maintenance import cognition_budget_for
                data['learned']['budget'] = cognition_budget_for(data['learned'])
            self._send(200, data)
        except UserError as exc:
            self._send(400, {'error': str(exc)})
        except OSError as exc:
            self._send(500, {'error': identity_text(f'读取 {{character_name}} 页失败：{exc}', getattr(self.hub.chat, 'cfg', None))})

    def _post_peter_page(self, body):
        try:
            with profile_page_write_lock:
                data = persona_versions.save_peter_page(self.hub.chat, body)
            self._send(200, data)
        except UserError as exc:
            text = str(exc)
            self._send(409 if ('又改过' in text or '覆盖' in text) else 400, {'error': text})
        except OSError as exc:
            self._send(500, {'error': f'保存失败：{exc}'})

    def _post_windows_apps(self, body):
        """Lan adds an open app to Peter's list, or removes one she added (both take effect at once)."""
        path, interaction = self._windows_apps_path()
        body = body if isinstance(body, dict) else {}
        try:
            if path is not None and isinstance(body.get('add'), str):
                if interaction is None or not interaction.approve_open_app(body['add']):
                    self._send(400, {'error': '没找到这个软件的窗口，请先把它打开再添加。'})
                    return
            elif not (path is not None and isinstance(body.get('remove'), str)
                      and interaction.revoke_approved_app(body['remove'])):
                self._send(400, {'error': 'remove'})
                return
            self._send(200, self._windows_apps_view(path, interaction))
        except UserError as exc:
            self._send(400, {'error': str(exc)})
        except OSError as exc:
            self._send(500, {'error': f'保存失败：{exc}'})


    def _post_experience_memory(self, body):
        enabled = body.get('enabled')
        experience = getattr(self.hub.chat, 'experience', None)
        if experience is None:
            self._send(409, {'error': 'unavailable'})
        else:
            try:
                if 'daily_budget_cny' in body:
                    experience.set_daily_budget(body['daily_budget_cny'])
                elif isinstance(enabled, bool):
                    experience.set_enabled(enabled)
                else:
                    self._send(400, {'error': 'enabled or daily_budget_cny required'})
                    return
                self._send(200, {'ok': True, 'experience': experience.status()})
            except ValueError as exc:
                self._send(400, {'error': str(exc)})
            except (OSError, UserError) as exc:
                self._send(500, {'error': str(exc)})

    def _post_work_checkpoint(self, body):
        checkpoint = getattr(self.hub.chat, 'investigation', None)
        checkpoint_id = body.get('id')
        if checkpoint is None:
            self._send(409, {'error': 'unavailable'})
        elif body.get('action') != 'close' or not isinstance(checkpoint_id, str) or not checkpoint_id:
            self._send(400, {'error': 'action'})
        else:
            try:
                checkpoint.close_work(checkpoint_id)
                self._send(200, {'ok': True, 'work_checkpoint': checkpoint.work_view()})
            except UserError as exc:
                self._send(409, {'error': str(exc)})
            except OSError as exc:
                self._send(500, {'error': str(exc)})

    def _post_voice_style(self, body):
        # Ticket 355: Lan switches his "how I talk" reference on or off, or saves an edited text.
        voice_style = getattr(self.hub.chat, 'voice_style', None)
        enabled, text = body.get('enabled'), body.get('text')
        if (enabled is None) == (text is None) or (enabled is not None and not isinstance(enabled, bool)) \
                or (text is not None and not isinstance(text, str)):
            self._send(400, {'error': 'enabled or text'})
        elif voice_style is None:
            self._send(409, {'error': 'unavailable'})
        else:
            try:
                if text is not None:
                    voice_style.save(text)
                else:
                    voice_style.set_enabled(enabled)
                self._send(200, {'ok': True, 'voice_style': voice_style.status(with_text=True)})
            except UserError as exc:
                self._send(400, {'error': str(exc)})
            except OSError as exc:
                self._send(500, {'error': str(exc)})

    def _post_exit(self, _body):
        state = self.hub.request_stop()
        active = state in {'accepted', 'stopping'}
        self._send(202 if active else 200, {'ok': True, 'state': state if active else 'stopped'})

    def _post_life(self):
        try:
            body = self._read_json_body(20000)
            from veil.life.life_records import edit_desktop_record
            if self.hub.chat is None:
                self._send(409, {'error': identity_text('{character_name} 尚未就绪。', getattr(self.hub.chat, 'cfg', None))})
                return
            self._send(*edit_desktop_record(self.hub.chat, body))
        except (ValueError, TypeError, UnicodeError):
            self._send(400, {'error': 'invalid life record'})
