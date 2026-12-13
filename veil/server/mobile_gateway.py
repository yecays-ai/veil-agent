"""Opt-in LAN transport for the shared desktop renderer; never expose the desktop server."""
import argparse
from http.client import HTTPConnection, HTTPException
from http.server import ThreadingHTTPServer
import hmac
import ipaddress
import json
from pathlib import Path
import re
import ssl
from urllib.parse import parse_qs, urlencode, urlsplit


from veil.core.model_settings import BASIC_REQUEST_FIELDS, ROLES, basic_request_update
from veil.server.local_http import LocalRequestHandler
from veil.server.mobile_assets import MobileAssets

# Share feature data with the paired phone, not the desktop process/control plane.
GET = {
    '/api/health', '/api/events', '/api/stickers', '/api/config/overview',
    '/api/chat/search', '/api/chat/together',
    '/api/attachment-text', '/api/request-snapshot', '/api/request-snapshots',
    '/api/life', '/api/pending-approvals', '/api/peter-page', '/api/peter-page/versions',
    '/api/memory/library', '/api/memory/read', '/api/memory/events', '/api/memory/event',
    '/api/brain/overview', '/api/brain/growth', '/api/brain/day-changes', '/api/brain/growth-report',
    '/api/brain/recall-turns', '/api/brain/recall-report', '/api/brain/consolidation',
    '/api/brain/health', '/api/brain/health/export',
    '/api/instructions', '/api/budget/summary', '/api/mcp', '/api/mobile/nowhere',
    '/api/diagnostics/overview', '/api/diagnostics/links', '/api/diagnostics/issues',
    '/api/diagnostics/trace', '/api/diagnostics/report', '/api/diagnostics/memory-review',
}
PAGE_WRITES = {
    '/api/peter-page', '/api/instructions',
    '/api/memory/edit', '/api/memory/delete', '/api/memory/versions', '/api/memory/restore-version',
    '/api/memory/archive', '/api/memory/unarchive', '/api/memory/lock', '/api/memory/seen',
    '/api/memory/event/split', '/api/memory/event/move',
    '/api/brain/health/scan', '/api/brain/health/settings', '/api/brain/layer-toggle',
    '/api/brain/consolidation/settings', '/api/brain/consolidation/run',
    '/api/budget/category', '/api/models', '/api/experience-memory', '/api/work-checkpoint',
    '/api/activity', '/api/glance', '/api/quiet-hours', '/api/mcp',
    '/api/diagnostics/memory-review',
}
POST = PAGE_WRITES | {
    '/api/send', '/api/typing', '/api/composing', '/api/stop', '/api/media',
    '/api/models/use', '/api/message/action', '/api/chat/translate', '/api/request-reply',
    '/api/life', '/api/pending-approvals', '/api/approve', '/api/stickers', '/api/chat/together',
    '/api/stickers/upload', '/api/voice', '/api/voice/retry', '/api/voice-style',
}
PROFILE_ACTIONS = {
    'load', 'save_persona', 'save_background', 'save_user_persona', 'save_learned', 'save_ongoing',
    'save_relationship', 'lock_relationship', 'restore_relationship',
    'reverify_relationship', 'restore',
}
MCP_STATUS_FIELDS = {'id', 'builtin', 'adapter', 'managed', 'enabled', 'permission', 'direct_grant',
                     'status', 'tools', 'error_at'}
FILES = re.compile(r'^/(?:media|sticker)/[A-Za-z0-9_.-]{1,180}$')

MESSAGE_ID = re.compile(r'[A-Za-z0-9_-]{1,100}')
BODY_LIMITS = dict.fromkeys(PAGE_WRITES, 256 * 1024) | {'/api/life': 20_000, '/api/request-reply': 32,
               '/api/chat/translate': 40 * 1024, '/api/message/action': 128 * 1024,
               '/api/models/use': 2048, '/api/chat/together': 1024}
UPSTREAM_TIMEOUT = dict.fromkeys(PAGE_WRITES, 27) | {'/api/send': 27, '/api/request-reply': 27, '/api/life': 27,
                    '/api/brain/consolidation/run': 115, '/api/brain/health/scan': 115,
                    '/api/media': 27, '/api/voice': 13, '/api/voice/retry': 55,
                    '/api/stickers/upload': 55}


def valid_message_action(body):
    if not isinstance(body, dict):
        return False
    action = body.get('action')
    if action in ('memory', 'heart'):
        item = body.get('message_id')
        return (set(body) == {'action', 'message_id'} and isinstance(item, str)
                and MESSAGE_ID.fullmatch(item) is not None)
    if action in ('create_transfer', 'create_gift'):
        card = body.get('card')
        if set(body) != {'action', 'card'} or not isinstance(card, dict):
            return False
        fields = {'amount', 'note'} if action == 'create_transfer' else {'icon', 'content'}
        return (set(card) == fields | {'client_id'}
                and all(isinstance(card[field], str) for field in fields)
                and isinstance(card['client_id'], str)
                and re.fullmatch(r'[A-Za-z0-9_-]{8,64}', card['client_id']) is not None)
    if action not in ('read', 'react', 'voice_state', 'delete', 'edit', 'favorite', 'recall', 'regenerate',
                       'card_receive', 'card_accept', 'card_decline'):
        return False
    if action == 'read' or (action == 'delete' and 'message_ids' in body):
        ids = body['message_ids']
        return (set(body) == {'action', 'message_ids'} and isinstance(ids, list)
                and 1 <= len(ids) <= 100
                and all(isinstance(item, str) and MESSAGE_ID.fullmatch(item) for item in ids))
    item = body.get('message_id')
    if not isinstance(item, str) or not MESSAGE_ID.fullmatch(item):
        return False
    fields = {'action', 'message_id'}
    if action == 'react':
        emoji = body.get('emoji')
        return (set(body) == fields | {'emoji'} and isinstance(emoji, str) and len(emoji.strip()) <= 16)
    if action == 'voice_state':
        return (set(body) == fields | {'state'}
                and body.get('state') in ('transcript_viewed', 'played_partial', 'played_complete'))
    if action == 'edit':
        value = body.get('content')
        return (set(body) == fields | {'content'} and isinstance(value, str)
                and 0 < len(value) <= 12000 and bool(value.strip()))
    if action == 'favorite':
        return set(body) == fields | {'favorite'} and type(body.get('favorite')) is bool
    return set(body) == fields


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


class MobileGateway(MobileAssets, LocalRequestHandler):
    def _same_host(self):
        address, port = self.server.server_address
        host = f'{address}:{port}'
        return (self.headers.get('Host') == host
                and self.headers.get('Origin') in (None, f'{self.server.scheme}://{host}'))

    def _guard(self, supplied):
        if not hmac.compare_digest((supplied or '').encode(), self.server.phone_token.encode()):
            self._send(403, {'error': 'token'})
            return False
        return True

    def setup(self):
        self.request.settimeout(15)
        super().setup()

    def do_GET(self):
        self.route(False)

    def do_POST(self):
        self.route(True)

    def route(self, post):
        url = urlsplit(self.path)
        if (url.scheme or url.netloc or not self._same_host()
                or ipaddress.ip_address(self.client_address[0]) not in self.server.network):
            self._send(403, {'error':'phone link restricted to home network'})
            return
        query = parse_qs(url.query)
        path = url.path
        if not post and (path == '/mobile' or path.startswith('/mobile/')):
            item = path.removeprefix('/mobile').lstrip('/')
            if item not in ('', 'assets/pep.png', 'assets/notification-icon', 'ui-styles.json') and not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*\.(?:js|css)', item):
                self._send(404, {'error':'asset not available'})
                return
            self._get_mobile(url, query)
            return
        preview = not post and re.fullmatch(r'/mobile-preview/([0-9a-f]{32}\.html)', path)
        if preview:
            path = '/media/' + preview.group(1)
        file_request = not post and FILES.fullmatch(path) and '..' not in path
        allowed = (path in {'/api/mobile/background', '/api/mobile/push'}
                   or (post and path == '/api/mobile/notification-icon')
                   or path in (POST if post else GET) or file_request)
        if not allowed:
            self._send(404, {'error':'not available on the phone link'})
            return
        if not self._guard((query.get('t') or [''])[0] if file_request else self.headers.get('X-Token')):
            return
        if path == '/api/mobile/push':
            self._mobile_push(post)
            return
        if path == '/api/mobile/notification-icon':
            self._post_mobile_icon()
            return
        if path == '/api/mobile/background':
            if post:
                self._post_mobile_background()
            else:
                self._get_mobile_background()
            return
        try:
            memory_message = self._check_query(path, url, query)
            body = self._post_body(path, query) if post else None
        except ValueError as exc:
            self._send(400, {'error': str(exc)})
            return
        self._forward(path, query, body, file_request, preview, memory_message)

    @staticmethod
    def _check_query(path, url, query):
        if path == '/api/life' and url.query:
            raise ValueError('invalid life request')
        if path not in {'/api/request-snapshot', '/api/request-snapshots', '/api/memory/read'}:
            return None
        strict = parse_qs(url.query, keep_blank_values=True)
        if any(len(values) != 1 for values in strict.values()):
            raise ValueError('invalid message details request')
        fields = set(strict)
        if path == '/api/request-snapshots':
            if fields - {'limit'} or ('limit' in strict and not re.fullmatch(r'[1-9]|[1-3][0-9]|40', strict['limit'][0])):
                raise ValueError('invalid snapshot list request')
            return None
        if path == '/api/request-snapshot':
            if fields not in ({'id'}, {'message_id'}) or not MESSAGE_ID.fullmatch(next(iter(strict.values()))[0]):
                raise ValueError('invalid snapshot request')
            return None
        required = {'id'}
        if (not required <= fields <= required | {'offset', 'version', 'message_id'}
                or not all(MESSAGE_ID.fullmatch(strict[key][0]) for key in ('id', 'message_id') if key in strict)
                or not re.fullmatch(r'[0-9]{1,8}', strict.get('offset', ['0'])[0])
                or ('version' in strict and not re.fullmatch(r'[a-fA-F0-9]{64}', strict['version'][0]))):
            raise ValueError('invalid message details request')
        return query.pop('message_id', [None])[0]

    def _post_body(self, path, query):
        size = int(self.headers.get('Content-Length') or 0)
        bulk = path in {'/api/voice', '/api/stickers/upload'}
        limit = BODY_LIMITS.get(path, (21 if bulk else 8) * 1024 * 1024)
        if not 0 <= size <= limit or self.headers.get('Transfer-Encoding'):
            raise ValueError('invalid body')
        body = self.rfile.read(size)
        if path not in BODY_LIMITS:
            return body
        if query or len(body) != size:
            raise ValueError('invalid request')
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError):
            raise ValueError('invalid JSON request') from None
        if not isinstance(payload, dict):
            raise ValueError('invalid request')
        if path == '/api/peter-page':
            action = payload.get('action')
            if not isinstance(action, str) or action not in PROFILE_ACTIONS:
                raise ValueError('This profile action is desktop-only')
        elif path == '/api/models':
            limits = payload.get('limits')
            fallback = payload.get('fallback')
            budget_only = (set(payload) == {'limits'} and isinstance(limits, dict)
                           and limits and not set(limits) - {'daily_cny', 'monthly_cny'})
            backups_only = (set(payload) == {'fallback'} and isinstance(fallback, dict)
                            and set(fallback) == {'id', 'enabled'}
                            and isinstance(fallback['id'], str) and type(fallback['enabled']) is bool)
            if 'request_parameters' in payload:
                basic_request_update(payload)
            elif not (budget_only or backups_only):
                raise ValueError('请在电脑上管理模型接口；手机可切换已有模型、选备用和调整参数或预算')
        elif path == '/api/models/use':
            if (set(payload) != {'role', 'model'} or payload.get('role') not in ROLES
                    or not isinstance(payload.get('model'), str) or not payload['model'].strip()):
                raise ValueError('invalid model selection')
        elif path == '/api/request-reply' and payload:
            raise ValueError('invalid reply request')
        elif path == '/api/chat/translate':
            if (set(payload) != {'text'} or not isinstance(payload.get('text'), str)
                    or len(payload['text']) > 3000):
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
            if path == '/api/send' and endpoint.get('gateway_token'):
                headers['X-Veil-Gateway'] = endpoint['gateway_token']
            if path == '/api/events' and (view := self.headers.get('X-Veil-Phone-View')) and endpoint.get('gateway_token'):
                headers.update({'X-Veil-Gateway': endpoint['gateway_token'], 'X-Veil-Phone-View': view})
            query.pop('t', None)
            if file_request:
                query['t'] = [endpoint['token']]
            target = path + ('?' + urlencode(query, doseq=True) if query else '')
            if body is not None:
                headers['Content-Type'] = self.headers.get('Content-Type', 'application/json')
            conn = HTTPConnection('127.0.0.1', int(endpoint['port']), timeout=UPSTREAM_TIMEOUT.get(path, 12))
            if memory_message is not None:
                conn.request('POST', '/api/message/action',
                             json.dumps({'action':'memory', 'message_id':memory_message}),
                             {**headers, 'Content-Type':'application/json'})
                linked = conn.getresponse()
                refs = linked.read(16385)
                if linked.status != 200 or len(refs) > 16384:
                    self._send(404, {'error':'No linked memory for this message'})
                    return
                items = json.loads(refs).get('items')
                if not isinstance(items, list) or query['id'][0] not in items:
                    self._send(404, {'error':'No linked memory for this message'})
                    return
            if path == '/api/mobile/nowhere':
                if query:
                    self._send(400, {'error': 'invalid observer request'})
                else:
                    self._nowhere_observation(conn, headers)
                return
            if path == '/api/mcp' and body is not None:
                requested = json.loads(body)
                conn.request('GET', path, headers=headers)
                state = conn.getresponse()
                raw = state.read(512 * 1024 + 1)
                if state.status != 200 or len(raw) > 512 * 1024:
                    self._send(503, {'error': 'MCP configuration unavailable'})
                    return
                current = json.loads(raw)
                if requested.get('revision') != current['revision']:
                    self._send(409, {'error': 'MCP settings changed; refresh and retry'})
                    return
                try:
                    body = json.dumps(_mcp_config_for_phone(current, requested)).encode()
                except ValueError:
                    self._send(400, {'error': '请在电脑上安装、移除或编辑 MCP 程序；手机可以开关已安装的服务'})
                    return
            conn.request('POST' if body is not None else 'GET', target, body, headers)
            upstream = conn.getresponse()
            if 300 <= upstream.status < 400:
                self._send(502, {'error':'unexpected redirect from desktop'})
                return
            result = upstream.read(32 * 1024 * 1024 + 1)
            if len(result) > 32 * 1024 * 1024:
                self._send(502, {'error':'reply too large'})
                return
            if preview and upstream.status == 200:
                if upstream.getheader('Content-Type') != 'application/octet-stream':
                    self._send(415, {'error':'not an HTML attachment'})
                    return
                self._send(200, result, 'text/html; charset=utf-8', {
                    'Content-Security-Policy': "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; form-action 'none'",
                    'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
                })
                return
            if path == '/api/mcp' and upstream.status == 200:
                view = json.loads(result)
                result = json.dumps({
                    'enabled': view['enabled'], 'revision': view['revision'],
                    'error': 'MCP settings could not be loaded on the computer' if view.get('error') else None,
                    'services': [{**{key: row[key] for key in MCP_STATUS_FIELDS if key in row},
                                  'error': 'Check the computer for MCP error details' if row.get('error') else None}
                                 for row in view['services']],
                }).encode()
            if path in {'/api/events', '/api/models', '/api/models/use'} and upstream.status == 200:
                view = json.loads(result)
                models = view.get('models')
                if isinstance(models, dict):
                    for role, options in models.get('request_options', {}).items():
                        models['request_options'][role] = {
                            key: value for key, value in options.items() if key in BASIC_REQUEST_FIELDS
                        }
                    models.pop('presets', None)
                    result = json.dumps(view, ensure_ascii=False).encode()
            self._send(upstream.status, result, upstream.getheader('Content-Type', 'application/json'))
        except TimeoutError:
            self._send(504, {'error': '操作结果未确认，请刷新查看，不要重复提交'
                             if body is not None else '桌面读取超时'})
        except (OSError, ValueError, KeyError, TypeError, HTTPException):
            self._send(503, {'error':'Desktop service unavailable, please retry'})
        finally:
            if conn is not None:
                conn.close()


    def _nowhere_observation(self, desktop, headers):
        desktop.request('GET', '/api/mcp', headers=headers)
        reply = desktop.getresponse()
        raw = reply.read(512 * 1024 + 1)
        if reply.status != 200 or len(raw) > 512 * 1024:
            self._send(503, {'error': 'Unable to read the MCP status'})
            return
        services = json.loads(raw)['services']
        service = next((row for row in services if row.get('managed') == 'nowhere'
                        and row.get('status') == 'connected'), {})
        origin = service.get('observer_url') or ''
        # Only the desktop's registered observer may be queried. Never accept
        # a client destination, follow a redirect, or forward either token.
        match = re.fullmatch(r'http://127\.0\.0\.1:([0-9]{1,5})/?', origin)
        if not match or not 1 <= int(match[1]) <= 65535:
            self._send(503, {'error': 'Nowhere is not connected'})
            return
        observer = HTTPConnection('127.0.0.1', int(match[1]), timeout=5)
        try:
            result = {}
            for name in ('state', 'postcards'):
                observer.request('GET', '/' + name)
                reply = observer.getresponse()
                raw = reply.read(2 * 1024 * 1024 + 1)
                if reply.status != 200 or len(raw) > 2 * 1024 * 1024:
                    self._send(503, {'error': 'Nowhere sent an unavailable page'})
                    return
                result[name] = json.loads(raw)
            self._send(200, result)
        finally:
            observer.close()


class GatewayServer(ThreadingHTTPServer):
    def finish_request(self, request, client_address):
        if self.tls is None:
            return super().finish_request(request, client_address)
        request.settimeout(15)
        try:
            secured = self.tls.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            return
        with secured:
            super().finish_request(secured, client_address)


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
    server = GatewayServer((host, port), MobileGateway)
    server.tls = tls
    server.scheme = 'https' if tls else 'http'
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
