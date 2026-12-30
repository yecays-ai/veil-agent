"""Opt-in LAN transport for the shared desktop renderer; never expose the desktop server."""
import argparse
from http.client import HTTPConnection, HTTPException
import hmac
import ipaddress
import json
from pathlib import Path
import re
from veil.core.agent_types import MESSAGE_ID_RE
from veil.server.chat_timeline import valid_message_action
import ssl
from urllib.parse import urlencode

import anyio

from veil.core.model_settings import OPTIONAL_ROLES, ROLES, basic_request_update
from veil.chat.attachment_utils import MAX_PHOTO_BYTES, MAX_VIDEO_UPLOAD_BYTES
from veil.server.http_transport import (
    MEMORY_EDIT_BODY_LIMIT, PETER_PAGE_BODY_LIMIT, HTTPTransport, Listener, http_response, query_dict,
)
from starlette.requests import Request
from starlette.responses import Response
from veil.server.chat_translation import MAX_BUBBLE_CHARS
from veil.server.iphone_lock import IPhoneLock
from veil.server.mobile_assets import MobileAssets
from veil.phone_activity import METRIC_ACTIONS, PairingError, activity, verify_report_key

# Share feature data with the paired phone, not the desktop process/control plane.
STRICT_QUERIES = {'/api/request-snapshot', '/api/request-snapshots', '/api/memory/read'}
GET = STRICT_QUERIES | {
    '/api/health', '/api/events', '/api/stickers', '/api/config/overview',
    '/api/chat/search', '/api/chat/together',
    '/api/attachment-text',
    '/api/life', '/api/wallet', '/api/bookkeeping', '/api/pending-approvals', '/api/peter-page',
    '/api/memory/library', '/api/memory/events', '/api/memory/event',
    '/api/brain/overview', '/api/brain/growth', '/api/brain/day-changes', '/api/brain/growth-report',
    '/api/brain/recall-turns', '/api/brain/recall-report', '/api/brain/consolidation',
    '/api/brain/health/archive', '/api/brain/health', '/api/brain/health/export',
    '/api/instructions', '/api/budget/summary', '/api/mcp', '/api/mobile/nowhere',
    '/api/diagnostics/overview', '/api/diagnostics/issues',
    '/api/diagnostics/trace', '/api/diagnostics/report',
}
PAGE_WRITES = {
    '/api/peter-page', '/api/instructions',
    '/api/memory/edit', '/api/memory/delete', '/api/memory/versions', '/api/memory/restore-version',
    '/api/memory/archive', '/api/memory/unarchive', '/api/memory/lock', '/api/memory/seen',
    '/api/memory/event/split', '/api/memory/event/move',
    '/api/brain/health/archive', '/api/brain/health/scan', '/api/brain/health/settings', '/api/brain/layer-toggle',
    '/api/brain/consolidation/settings', '/api/brain/consolidation/run',
    '/api/budget/category', '/api/models', '/api/models/fetch', '/api/experience-memory', '/api/work-checkpoint',
    '/api/activity', '/api/glance', '/api/quiet-hours', '/api/mcp',
}
POST = PAGE_WRITES | {
    '/api/send', '/api/composing', '/api/stop', '/api/media',
    '/api/models/use', '/api/message/action', '/api/chat/translate', '/api/request-reply',
    '/api/life', '/api/wallet', '/api/bookkeeping', '/api/pending-approvals', '/api/approve', '/api/stickers', '/api/chat/together',
    '/api/stickers/upload', '/api/voice', '/api/voice/retry', '/api/voice-style',
}
PROFILE_ACTIONS = {
    'load', 'save_persona', 'load_response_directive', 'save_response_directive', 'save_background', 'save_user_persona', 'save_learned', 'save_ongoing',
    'save_relationship', 'lock_relationship', 'restore_relationship',
    'reverify_relationship', 'restore', 'save_identity_reference',
}
MCP_STATUS_FIELDS = {'id', 'builtin', 'adapter', 'managed', 'enabled', 'permission', 'direct_grant',
                     'status', 'tools', 'error_at'}
FILES = re.compile(r'^/(?:media|sticker)/[A-Za-z0-9_.-]{1,180}$')

BODY_LIMITS = dict.fromkeys(PAGE_WRITES, 256 * 1024) | {'/api/peter-page': PETER_PAGE_BODY_LIMIT,
               '/api/life': 20_000, '/api/wallet': 20_000, '/api/bookkeeping': PETER_PAGE_BODY_LIMIT, '/api/request-reply': 32,
               '/api/chat/translate': 40 * 1024, '/api/message/action': 128 * 1024,
               '/api/models/use': 2048, '/api/chat/together': 1024,
               '/api/brain/health/archive': PETER_PAGE_BODY_LIMIT, '/api/memory/edit': MEMORY_EDIT_BODY_LIMIT}
UPSTREAM_TIMEOUT = dict.fromkeys(PAGE_WRITES, 27) | {'/api/send': 27, '/api/request-reply': 27, '/api/life': 27,
                    '/api/brain/health/scan': 115,
                    '/api/media': 27, '/api/voice': 13, '/api/voice/retry': 55,
                    '/api/stickers/upload': 55, '/api/chat/translate': 40}


def _mcp_config_for_phone(current, requested):
    """A paired phone may switch installed services, never supply a host command."""
    if (set(requested) != {'enabled', 'services', 'revision'}
            or type(requested['enabled']) is not bool
            or not isinstance(requested['services'], list)
            or type(requested['revision']) is not int):
        raise ValueError('Invalid MCP switch request')
    installed = {row['id']: row for row in current['services']}
    config = []
    for row in requested['services']:
        if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                or row['id'] not in installed or type(row.get('enabled')) is not bool
                or set(row) - {'id', 'enabled', 'builtin', 'adapter', 'permission', 'managed', 'direct_grant'}):
            raise ValueError('Install or edit MCP programs on the desktop')
        existing = installed.pop(row['id'])
        if any(key in row and row[key] != existing.get(key)
               for key in ('builtin', 'adapter', 'permission', 'managed')):
            raise ValueError('Edit MCP permissions and programs on the desktop')
        entry = {key: existing[key] for key in (
            'id', 'builtin', 'adapter', 'managed', 'direct_grant', 'command', 'args', 'cwd',
            'permission', 'enabled') if key in existing}
        entry['enabled'] = row['enabled']
        if entry.get('managed') == 'nowhere' and not row['enabled']:
            entry['direct_grant'] = False
        if row.get('direct_grant') is True and not entry.get('direct_grant'):
            raise ValueError('A phone switch cannot grant direct tool permission')
        config.append(entry)
    if installed:
        raise ValueError('Remove installed MCP programs on the desktop')
    return {'enabled': requested['enabled'], 'services': config, 'revision': requested['revision']}


class MobileGateway(MobileAssets, HTTPTransport):
    def _same_host(self):
        address, port = self.server.server_address
        host = f'{address}:{port}'
        return (self.headers.get('Host') == host
                and self.headers.get('Origin') in (None, f'{self.server.scheme}://{host}'))

    def _denial(self, supplied):
        if not hmac.compare_digest((supplied or '').encode(), self.server.phone_token.encode()):
            return http_response(403, {'error': 'token'})
        role_id = self.headers.get('X-Veil-Role')
        browser_api = self.request.url.path.startswith('/api/') and (self.headers.get('Sec-Fetch-Mode') or self.headers.get('Origin'))
        if (role_id or browser_api) and role_id != self.server.character:
            return http_response(409, {'error': '手机连接已切换角色，请关闭旧页面并重新打开对应角色的连接。'})

    @classmethod
    def _dispatcher(cls, server):
        async def dispatch(request: Request):
            method = request.method
            if method not in ('GET', 'POST'):
                return Response(status_code=501)
            raw_path = request.scope['raw_path'].decode('latin-1')
            handler = cls(server, request)
            url = request.url
            if (not raw_path.startswith('/') or raw_path.startswith('//')
                    or not handler._same_host()
                    or ipaddress.ip_address(handler.client_address[0]) not in server.network):
                return http_response(403, {'error': 'phone link restricted to home network'})

            post = method == 'POST'
            if not post and (raw_path == '/mobile' or raw_path.startswith('/mobile/')):
                return await anyio.to_thread.run_sync(handler._get_mobile, url, query_dict(request))

            if not post and (raw_path.startswith('/mobile-preview/')
                             or raw_path.startswith('/media/')
                             or raw_path.startswith('/sticker/')):
                preview = re.fullmatch(r'/mobile-preview/([0-9a-f]{32}\.html)', raw_path)
                path = '/media/' + preview.group(1) if preview else raw_path
                if FILES.fullmatch(path) and '..' not in path:
                    return await handler._relay_request(path, file_request=True, preview=preview)
                return http_response(404, {'error': 'not available on the phone link'})

            if raw_path == '/api/mobile/screen-share':
                if url.query:
                    return http_response(400, {'error': 'invalid screenshot request'})
                try:
                    body = await handler._read_body_async(MAX_PHOTO_BYTES * 2) if post else None
                    paired = await anyio.to_thread.run_sync(
                        lambda: activity(server.data_dir / server.character, 'list', device=server.phone_token))
                    verify_report_key(paired.get('key'), handler.headers.get('X-Token', ''))
                except PairingError as exc:
                    return http_response(403, {'error': str(exc)})
                except ValueError:
                    return http_response(400, {'error': 'invalid screenshot request'})
                return await anyio.to_thread.run_sync(handler._forward, raw_path, {}, body, False, None, None)

            if raw_path in ('/api/mobile/activity', '/api/mobile/report'):
                reporting = raw_path == '/api/mobile/report'
                key = handler.headers.get('X-Token', '')
                if not reporting and (denied := handler._denial(key)):
                    return denied
                if url.query or (reporting and not post):
                    return http_response(400, {'error': '请使用无参数的上报地址'})
                try:
                    body = await handler._read_json_body_async(32768) if post else {}
                    action = 'report' if reporting else body.get('action', 'list')
                    if action == 'wifi_status':
                        return http_response(200, server.iphone.status)
                    if action in ('wifi_on', 'wifi_off', 'disable', 'pair', 'clear') or (
                        action == 'metrics_settings' and 'paused' in body
                    ):
                        result = await server.iphone.configure(action, handler.client_address[0], body)
                    elif reporting or action in METRIC_ACTIONS or action in (
                        'list', 'stats', 'pwa_view', 'pulse_scan', 'pulse_on', 'pulse_off'
                    ):
                        result = await anyio.to_thread.run_sync(
                            lambda: activity(server.data_dir / server.character, action, device=server.phone_token,
                                             key=key, report=body.get('event'), locked=body.get('locked'),
                                             view=body.get('view'), session=body.get('session'), observed_at=body.get('at'),body=body))
                    else:
                        raise ValueError
                    if not reporting:
                        result['wifi_status'] = server.iphone.status
                except PairingError as exc:
                    return http_response(403, {'error': str(exc)})
                except (ValueError, OverflowError) as exc:
                    reason = str(exc)
                    if reason == 'invalid JSON request':
                        reason = '上报的 JSON 格式错误，请检查快捷指令里的数值是否为空或带了单位。'
                    elif reason in ('invalid body', 'invalid request'):
                        reason = '请求内容不完整或格式错误，请发送不超过 32 KiB 的 JSON 对象。'
                    elif not reason or not '\u4e00' <= reason[0] <= '\u9fff':
                        reason = '请检查活动格式和时间。普通记录仅接收今昨，每批最多 128 条。'
                    return http_response(400, {'error': reason})
                except OSError:
                    return http_response(500, {'error': '无法读写手机活动'})
                return http_response(200, result)

            if raw_path == '/api/mobile/push':
                if denied := handler._denial(handler.headers.get('X-Token')):
                    return denied
                body = None
                if post:
                    try:
                        body = await handler._read_json_body_async(4096)
                    except (ValueError, KeyError, TypeError):
                        return http_response(400, {'error': '网页通知订阅格式不正确。'})
                return await anyio.to_thread.run_sync(handler._mobile_push, body)

            if raw_path == '/api/mobile/background':
                if denied := handler._denial(handler.headers.get('X-Token')):
                    return denied
                if not post:
                    return await anyio.to_thread.run_sync(handler._get_mobile_background)
                try:
                    body = await handler._read_json_body_async(7 * 1024 * 1024)
                except ValueError:
                    return http_response(400, {'error': 'invalid background'})
                return await anyio.to_thread.run_sync(handler._post_mobile_background, body)

            if post and raw_path == '/api/mobile/notification-icon':
                if denied := handler._denial(handler.headers.get('X-Token')):
                    return denied
                try:
                    body = await handler._read_json_body_async(7 * 1024 * 1024)
                except ValueError:
                    return http_response(400, {'error': 'invalid notification icon'})
                return await anyio.to_thread.run_sync(handler._post_mobile_icon, body)

            allowed = POST if post else GET
            if raw_path not in allowed:
                return http_response(404, {'error': 'not available on the phone link'})
            return await handler._relay_request(raw_path)

        return dispatch

    async def _relay_request(self, path, *, file_request=False, preview=None):
        query = query_dict(self.request, keep_blank_values=path in STRICT_QUERIES)
        if denied := self._denial((query.get('t') or [''])[0] if file_request else self.headers.get('X-Token')):
            return denied
        if file_request:
            role = query.pop('role', None)
            if (role or self.headers.get('Sec-Fetch-Mode')) and role != [self.server.character]:
                return http_response(409, {'error': '手机连接已切换角色，请重新打开页面。'})
        try:
            memory_message = self._check_query(path, query)
            body = await self._post_body(path, query) if self.request.method == 'POST' else None
        except ValueError as exc:
            return http_response(400, {'error': str(exc)})
        return await anyio.to_thread.run_sync(
            self._forward, path, query, body, file_request, preview, memory_message)

    def _check_query(self, path, query):
        if path in {'/api/life', '/api/wallet', '/api/bookkeeping'} and self.request.url.query:
            raise ValueError('invalid life request')
        if path not in STRICT_QUERIES:
            return None
        if any(len(values) != 1 for values in query.values()):
            raise ValueError('invalid message details request')
        fields = set(query)
        if path == '/api/request-snapshots':
            if fields - {'limit'} or ('limit' in query and not re.fullmatch(r'[1-9]|[1-3][0-9]|40', query['limit'][0])):
                raise ValueError('invalid snapshot list request')
            return None
        if path == '/api/request-snapshot':
            if fields not in ({'id'}, {'message_id'}) or not MESSAGE_ID_RE.fullmatch(next(iter(query.values()))[0]):
                raise ValueError('invalid snapshot request')
            return None
        if (not {'id'} <= fields <= {'id', 'offset', 'version', 'message_id'}
                or not all(MESSAGE_ID_RE.fullmatch(query[key][0]) for key in ('id', 'message_id') if key in query)
                or not re.fullmatch(r'[0-9]{1,8}', query.get('offset', ['0'])[0])
                or ('version' in query and not re.fullmatch(r'[a-fA-F0-9]{64}', query['version'][0]))):
            raise ValueError('invalid message details request')
        return query.pop('message_id', [None])[0]

    async def _post_body(self, path, query):
        bulk = path in {'/api/voice', '/api/stickers/upload'}
        limit = BODY_LIMITS.get(path, MAX_VIDEO_UPLOAD_BYTES * 2 if path == '/api/media' else (21 if bulk else 8) * 1024 * 1024)
        body = await self._read_body_async(limit, allow_empty=True)
        if path not in BODY_LIMITS:
            return body
        if query:
            raise ValueError('invalid request')
        payload = self._json_object(body)
        if path == '/api/peter-page':
            action = payload.get('action')
            if not isinstance(action, str) or action not in PROFILE_ACTIONS:
                raise ValueError('This profile action is desktop-only')
        elif path == '/api/models' and 'request_parameters' in payload:
            basic_request_update(payload)
        elif path == '/api/models/use':
            role, mid = payload.get('role'), payload.get('model')
            allow_empty = role in OPTIONAL_ROLES and mid == ''
            if (set(payload) != {'role', 'model'} or role not in ROLES
                    or not isinstance(mid, str) or (not allow_empty and not mid.strip())):
                raise ValueError('invalid model selection')
        elif path == '/api/request-reply' and payload:
            raise ValueError('invalid reply request')
        elif path == '/api/chat/translate':
            if (set(payload) - {'text', 'revision'} or not isinstance(payload.get('text'), str)
                    or len(payload['text']) > MAX_BUBBLE_CHARS
                    or ('revision' in payload and (not isinstance(payload['revision'], str) or len(payload['revision']) != 64))):
                raise ValueError('invalid translation request')
        elif path == '/api/message/action' and not valid_message_action(payload):
            raise ValueError('invalid message action')
        return body

    def _forward(self, path, query, body, file_request, preview, memory_message):
        # Only the fixed loopback endpoint is trusted; never accept a target from a phone request.
        conn = None
        try:
            endpoint = json.loads((self.server.data_dir / 'web_service.json').read_text(encoding='utf-8'))
            headers = {'X-Token': endpoint['token']}
            conn = HTTPConnection('127.0.0.1', int(endpoint['port']), timeout=UPSTREAM_TIMEOUT.get(path, 12))
            role_id = endpoint.get('role_id')
            if role_id is None:  # Old endpoint index: verify identity on the same connection.
                conn.request('GET', '/api/health', headers=headers)
                reply = conn.getresponse()
                raw = reply.read(16385)
                if reply.status != 200 or len(raw) > 16384:
                    return http_response(503, {'error': '桌面角色身份暂不可用，请重启连接。'})
                health = json.loads(raw)
                role_id = health.get('role_id') if isinstance(health, dict) else None
                if not role_id:
                    return http_response(503, {'error': '桌面角色身份暂不可用，请重启连接。'})
            if role_id != self.server.character:
                return http_response(409, {'error': '电脑已切换角色，请重启正确角色的手机连接后再打开页面。'})
            if path in ('/api/send', '/api/composing', '/api/mobile/screen-share') and endpoint.get('gateway_token'):
                headers['X-Veil-Gateway'] = endpoint['gateway_token']
            if path == '/api/events' and (view := self.headers.get('X-Veil-Phone-View')) and endpoint.get('gateway_token'):
                headers.update({'X-Veil-Gateway': endpoint['gateway_token'], 'X-Veil-Phone-View': view})
            query.pop('t', None)
            if file_request:
                query['t'] = [endpoint['token']]
            target = path + ('?' + urlencode(query, doseq=True) if query else '')
            if body is not None:
                headers['Content-Type'] = self.headers.get('Content-Type', 'application/json')
            if memory_message is not None:
                conn.request('POST', '/api/message/action',
                             json.dumps({'action':'memory', 'message_id':memory_message}),
                             {**headers, 'Content-Type':'application/json'})
                linked = conn.getresponse()
                refs = linked.read(16385)
                if linked.status != 200 or len(refs) > 16384:
                    return http_response(404, {'error':'No linked memory for this message'})
                items = json.loads(refs).get('items')
                if not isinstance(items, list) or query['id'][0] not in items:
                    return http_response(404, {'error':'No linked memory for this message'})
            if path == '/api/mobile/nowhere':
                if query:
                    return http_response(400, {'error': 'invalid observer request'})
                return self._nowhere_observation(conn, headers)
            if path == '/api/mcp' and body is not None:
                requested = json.loads(body)
                conn.request('GET', path, headers=headers)
                state = conn.getresponse()
                raw = state.read(512 * 1024 + 1)
                if state.status != 200 or len(raw) > 512 * 1024:
                    return http_response(503, {'error': 'MCP configuration unavailable'})
                current = json.loads(raw)
                if requested.get('revision') != current['revision']:
                    return http_response(409, {'error': 'MCP settings changed; refresh and retry'})
                try:
                    body = json.dumps(_mcp_config_for_phone(current, requested)).encode()
                except ValueError:
                    return http_response(400, {'error': '请在电脑上安装、移除或编辑 MCP 程序；手机可以开关已安装的服务'})
            conn.request('POST' if body is not None else 'GET', target, body, headers)
            upstream = conn.getresponse()
            if 300 <= upstream.status < 400:
                return http_response(502, {'error':'unexpected redirect from desktop'})
            result = upstream.read(32 * 1024 * 1024 + 1)
            if len(result) > 32 * 1024 * 1024:
                return http_response(502, {'error':'reply too large'})
            if preview and upstream.status == 200:
                if upstream.getheader('Content-Type') != 'application/octet-stream':
                    return http_response(415, {'error':'not an HTML attachment'})
                return http_response(200, result, 'text/html; charset=utf-8', {
                    'Content-Security-Policy': "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; form-action 'none'",
                    'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
                })
            if path == '/api/mcp' and upstream.status == 200:
                view = json.loads(result)
                result = json.dumps({
                    'enabled': view['enabled'], 'revision': view['revision'],
                    'error': 'MCP settings could not be loaded on the computer' if view.get('error') else None,
                    'services': [{**{key: row[key] for key in MCP_STATUS_FIELDS if key in row},
                                  'error': 'Check the computer for MCP error details' if row.get('error') else None}
                                 for row in view['services']],
                }).encode()
            return http_response(upstream.status, result, upstream.getheader('Content-Type', 'application/json'))
        except TimeoutError:
            return http_response(504, {'error': '操作结果未确认，请刷新查看，不要重复提交'
                             if body is not None else '桌面读取超时'})
        except (OSError, ValueError, KeyError, TypeError, HTTPException):
            return http_response(503, {'error':'Desktop service unavailable, please retry'})
        finally:
            if conn is not None:
                conn.close()


    def _nowhere_observation(self, desktop, headers):
        desktop.request('GET', '/api/mcp', headers=headers)
        reply = desktop.getresponse()
        raw = reply.read(512 * 1024 + 1)
        if reply.status != 200 or len(raw) > 512 * 1024:
            return http_response(503, {'error': 'Unable to read the MCP status'})
        services = json.loads(raw)['services']
        service = next((row for row in services if row.get('managed') == 'nowhere'
                        and row.get('status') == 'connected'), {})
        origin = service.get('observer_url') or ''
        # Only the desktop's registered observer may be queried. Never accept
        # a client destination, follow a redirect, or forward either token.
        match = re.fullmatch(r'http://127\.0\.0\.1:([0-9]{1,5})/?', origin)
        if not match or not 1 <= int(match[1]) <= 65535:
            return http_response(503, {'error': 'Nowhere is not connected'})
        observer = HTTPConnection('127.0.0.1', int(match[1]), timeout=5)
        try:
            result = {}
            for name in ('state', 'postcards'):
                observer.request('GET', '/' + name)
                reply = observer.getresponse()
                raw = reply.read(2 * 1024 * 1024 + 1)
                if reply.status != 200 or len(raw) > 2 * 1024 * 1024:
                    return http_response(503, {'error': 'Nowhere sent an unavailable page'})
                result[name] = json.loads(raw)
            return http_response(200, result)
        finally:
            observer.close()


def create_server(host, port, network, data_dir, phone_token, character, *, tls=None):
    address = ipaddress.IPv4Address(host)
    network = ipaddress.IPv4Network(network)
    if (address not in network or not address.is_private or address.is_unspecified
            or address.is_link_local or address.is_multicast or network.prefixlen < 24):
        raise ValueError('Use a local IPv4 address and its local subnet')
    if not re.fullmatch(r'[A-Za-z0-9_-]{20,128}', phone_token):
        raise ValueError('Invalid phone key; use a random key file')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', character):
        raise ValueError('Invalid character')
    if not address.is_loopback and tls is None:
        raise ValueError('The LAN phone gateway requires HTTPS')
    iphone = IPhoneLock(Path(data_dir) / character, phone_token)
    server = Listener((host, port), MobileGateway, tls=tls, lifespan=iphone.lifespan)
    server.iphone = iphone
    server.network, server.data_dir = network, Path(data_dir)
    server.phone_token, server.character = phone_token, character
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('host', 'network', 'data-dir', 'key-file', 'character'):
        parser.add_argument(f'--{option}', required=True)
    parser.add_argument('--port', required=True, type=int)
    parser.add_argument('--certificate')
    parser.add_argument('--certificate-key')
    args = parser.parse_args()
    try:
        key = Path(args.key_file).read_text(encoding='utf-8').strip()
        if bool(args.certificate) != bool(args.certificate_key):
            raise ValueError('A certificate and its key are both required')
        tls = None
        if args.certificate:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(args.certificate, args.certificate_key)
        server = create_server(args.host, args.port, args.network, args.data_dir, key, args.character,
                               tls=tls)
    except (ValueError, OSError) as exc:
        parser.error('Could not start mobile gateway: ' + type(exc).__name__)
    with server:
        server.serve_forever()


if __name__ == '__main__':
    main()
