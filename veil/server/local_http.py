"""Loopback endpoint, authentication and dispatch for the desktop API."""

import hmac
import json
from contextlib import suppress

import anyio
from starlette.requests import Request
from starlette.responses import Response

from veil.chat.attachment_utils import MAX_PHOTO_BYTES, MAX_VOICE_UPLOAD_BYTES
from veil.paths import atomic_write_bytes
from veil.server.http_routes import MEMORY_FLAGS, ApiRoutes
from veil.server.http_transport import (
    MAX_BODY,
    MAX_MEDIA_BYTES,
    MEMORY_EDIT_BODY_LIMIT,
    PETER_PAGE_BODY_LIMIT,
    HTTPTransport,
    http_response,
    query_dict,
)


def save_endpoint(path, port, token, gateway_token=None, *, role_id):
    endpoint = {'port': port, 'token': token, 'role_id': role_id}
    if gateway_token:
        endpoint['gateway_token'] = gateway_token
    atomic_write_bytes(path, json.dumps(endpoint).encode('utf-8'), sync_parent=False)


def clear_endpoint(path, token):
    try:
        current = json.loads(path.read_text(encoding='utf-8'))
        if hmac.compare_digest(str(current.get('token', '')).encode(), token.encode()):
            path.unlink(missing_ok=True)
    except (OSError, ValueError, UnicodeError, AttributeError):
        pass


JSON_BODY = (MAX_BODY, 'bad request')
LARGE_JSON_BODY = (PETER_PAGE_BODY_LIMIT, 'bad request')


class LocalRequestHandler(ApiRoutes, HTTPTransport):
    GET_ROUTES = {
        '/api/health': ApiRoutes._get_health,
        '/api/events': ApiRoutes._get_events,
        '/api/mobile/screen-share': lambda h, q: h._phone_screen_share(),
        '/api/screen-pop/next': ApiRoutes._get_screen_pop_next,
        '/api/chat/search': ApiRoutes._get_chat_archive,
        '/api/chat/together': ApiRoutes._get_chat_archive,
        '/api/memory/library': ApiRoutes._get_memory_library,
        '/api/memory/read': ApiRoutes._get_memory_read,
        '/api/memory/events': ApiRoutes._get_memory_events,
        '/api/memory/event': ApiRoutes._get_memory_event,
        '/api/attachment': ApiRoutes._get_attachment,
        '/api/attachment-text': ApiRoutes._get_attachment,
        '/api/config/overview': lambda h, q: h._get_config_overview(h.request.url, q),
        '/api/budget/summary': lambda h, q: h._get_budget_summary(h.request.url),
        '/api/pending-approvals': lambda h, q: h._get_pending_approvals(),
        '/api/stickers': ApiRoutes._get_stickers,
        '/api/life': ApiRoutes._get_life,
        '/api/wallet': lambda h, q: h._wallet(q=q),
        '/api/bookkeeping': lambda h, q: h._bookkeeping(q=q),
        '/api/windows-apps': ApiRoutes._get_windows_apps,
        '/api/peter-page': ApiRoutes._get_peter_page,
        '/api/instructions': ApiRoutes._get_instructions,
        '/api/diagnostics/overview': ApiRoutes._get_diagnostics,
        '/api/diagnostics/issues': ApiRoutes._get_diagnostics,
        '/api/diagnostics/trace': ApiRoutes._get_diagnostics,
        '/api/diagnostics/report': ApiRoutes._get_diagnostics,
        '/api/desktop-icons/snapshots': lambda h, q: h._desktop_icons(),
        '/api/mcp': ApiRoutes._get_mcp,
        '/api/request-snapshots': ApiRoutes._get_request_snapshots,
        '/api/request-snapshot': ApiRoutes._get_request_snapshot,
    }
    POST_ROUTES = {
        **dict.fromkeys(
            ('/api/screen-pop/claim', '/api/screen-pop/event'),
            (ApiRoutes._post_screen_pop, (2048, 'invalid screen-pop request')),
        ),
        '/api/life': (ApiRoutes._post_life, (20_000, 'invalid life record')),
        '/api/wallet': (ApiRoutes._wallet, JSON_BODY),
        '/api/bookkeeping': (ApiRoutes._bookkeeping, LARGE_JSON_BODY),
        '/api/stickers/upload': (ApiRoutes._post_sticker_upload, (3_300_000, 'bad request')),
        '/api/media': (ApiRoutes._post_upload, (MAX_MEDIA_BYTES * 2, 'invalid image')),
        '/api/mobile/screen-share': (ApiRoutes._phone_screen_share, (MAX_PHOTO_BYTES * 2, 'invalid image')),
        '/api/voice': (lambda h, b: h._post_upload(b, voice=True), (MAX_VOICE_UPLOAD_BYTES * 2, 'invalid voice')),
        '/api/chat/together': (ApiRoutes._post_chat_archive, JSON_BODY),
        '/api/chat/translate': (ApiRoutes._post_translate, JSON_BODY),
        '/api/message/action': (ApiRoutes._post_message_action, JSON_BODY),
        **dict.fromkeys(
            ('/api/activity', '/api/glance', '/api/quiet-hours'),
            (lambda h, b: h._post_switch(h.request.url.path, b), JSON_BODY),
        ),
        '/api/stickers': (ApiRoutes._post_stickers, JSON_BODY),
        **dict.fromkeys(
            ('/api/models', '/api/models/use', '/api/models/fetch'),
            (lambda h, b: h._post_models(h.request.url, b), JSON_BODY),
        ),
        '/api/pending-approvals': (ApiRoutes._post_pending_approvals, JSON_BODY),
        '/api/send': (ApiRoutes._post_send, JSON_BODY),
        '/api/voice/retry': (ApiRoutes._post_voice_retry, JSON_BODY),
        '/api/approve': (ApiRoutes._post_approve, JSON_BODY),
        '/api/stop': (ApiRoutes._post_stop, JSON_BODY),
        '/api/desktop-icons/restore': (ApiRoutes._desktop_icons, JSON_BODY),
        '/api/composing': (ApiRoutes._post_composing, JSON_BODY),
        '/api/request-reply': (ApiRoutes._post_request_reply, JSON_BODY),
        '/api/budget/category': (ApiRoutes._post_category_budget, JSON_BODY),
        '/api/mcp': (ApiRoutes._post_mcp, JSON_BODY),
        '/api/garden/wake': (ApiRoutes._post_garden_wake, (1024, 'invalid Garden wake request')),
        '/api/experience-memory': (ApiRoutes._post_experience_memory, JSON_BODY),
        '/api/work-checkpoint': (ApiRoutes._post_work_checkpoint, JSON_BODY),
        '/api/voice-style': (ApiRoutes._post_voice_style, JSON_BODY),
        '/api/instructions': (ApiRoutes._post_instructions, JSON_BODY),
        '/api/windows-apps': (ApiRoutes._post_windows_apps, JSON_BODY),
        '/api/peter-page': (ApiRoutes._post_peter_page, LARGE_JSON_BODY),
        '/api/exit': (ApiRoutes._post_exit, JSON_BODY),
        '/api/brain/health/archive': (ApiRoutes._health_archive, LARGE_JSON_BODY),
        '/api/brain/health/scan': (ApiRoutes._post_brain_health_scan, JSON_BODY),
        '/api/brain/health/settings': (ApiRoutes._post_brain_health_settings, JSON_BODY),
        '/api/brain/layer-toggle': (ApiRoutes._post_layer_toggle, JSON_BODY),
        '/api/brain/consolidation/settings': (ApiRoutes._post_consolidation_settings, JSON_BODY),
        '/api/brain/consolidation/run': (ApiRoutes._post_consolidation_run, JSON_BODY),
        '/api/memory/edit': (ApiRoutes._post_memory_change, (MEMORY_EDIT_BODY_LIMIT, '无效请求。')),
        **dict.fromkeys(
            (*MEMORY_FLAGS, '/api/memory/delete', '/api/memory/versions', '/api/memory/restore-version',
             '/api/memory/event/split', '/api/memory/event/move'),
            (ApiRoutes._post_memory_change, (64 * 1024, '无效请求。')),
        ),
    }

    @classmethod
    def _dispatcher(cls, server):
        async def dispatch(request: Request):
            method = request.method
            if method not in ('GET', 'POST'):
                return Response(status_code=501)
            raw_path = request.scope['raw_path'].decode('latin-1')
            handler = cls(server, request)
            if raw_path.startswith('/game/'):
                if method == 'GET':
                    return await anyio.to_thread.run_sync(handler._get_game, raw_path)
                return await handler._handle_game_score(request.url)

            if method == 'GET':
                if raw_path.startswith('/media/'):
                    return await anyio.to_thread.run_sync(handler._get_media, request.url, query_dict(request))
                if raw_path.startswith('/sticker/'):
                    return await anyio.to_thread.run_sync(handler._get_sticker_file, request.url, query_dict(request))
                action = cls._get_brain if raw_path.startswith('/api/brain/') else cls.GET_ROUTES.get(raw_path)
            else:
                action, rule = cls.POST_ROUTES.get(raw_path, (None, None))
            if action is None:
                # On Windows an early close can abort the client's separate body write before it sees the 404.
                if method == 'POST' and handler._denial(handler.headers.get('X-Token')) is None:
                    with suppress(ValueError):
                        await handler._read_body_async(MAX_BODY, allow_empty=True)
                return http_response(404, {'error': 'not found'})
            if denied := handler._denial(handler.headers.get('X-Token')):
                return denied
            if method == 'GET':
                payload = query_dict(request)
                if raw_path == '/api/health':
                    return action(handler, payload)
            else:
                limit, error = rule
                try:
                    if raw_path == '/api/stickers/upload' and handler.hub.sticker_library is None:
                        raise ValueError
                    payload = await handler._read_json_body_async(limit)
                except (ValueError, KeyError, TypeError):
                    return http_response(400, {'error': error})
            return await anyio.to_thread.run_sync(action, handler, payload)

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
