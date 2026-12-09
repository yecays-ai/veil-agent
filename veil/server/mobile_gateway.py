"""Opt-in LAN transport for the shared desktop renderer; never expose the desktop server."""
import argparse
from http.client import HTTPConnection, HTTPException
from http.server import ThreadingHTTPServer
import hmac
import ipaddress
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlencode, urlsplit

from veil.server.local_http import LocalRequestHandler
from veil.server.mobile_assets import MobileAssets

GET = {'/api/health', '/api/events', '/api/stickers', '/api/config/overview', '/api/attachment-text', '/api/request-snapshot', '/api/memory/read', '/api/life'}
POST = {'/api/send', '/api/typing', '/api/composing', '/api/stop', '/api/media', '/api/models/use', '/api/message/action', '/api/chat/translate', '/api/request-reply', '/api/life'}
FILES = re.compile(r'^/(?:media|sticker)/[A-Za-z0-9_.-]{1,180}$')

MESSAGE_ID = re.compile(r'[A-Za-z0-9_-]{1,100}')


def valid_message_action(body):
    if not isinstance(body, dict):
        return False
    action = body.get('action')
    if action == 'memory':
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
    if action not in ('delete', 'edit', 'favorite', 'recall', 'regenerate',
                       'card_receive', 'card_accept', 'card_decline'):
        return False
    if action == 'delete' and 'message_ids' in body:
        ids = body['message_ids']
        return (set(body) == {'action', 'message_ids'} and isinstance(ids, list)
                and 1 <= len(ids) <= 100
                and all(isinstance(item, str) and MESSAGE_ID.fullmatch(item) for item in ids))
    item = body.get('message_id')
    if not isinstance(item, str) or not MESSAGE_ID.fullmatch(item):
        return False
    fields = {'action', 'message_id'}
    if action == 'edit':
        value = body.get('content')
        return (set(body) == fields | {'content'} and isinstance(value, str)
                and 0 < len(value) <= 12000 and bool(value.strip()))
    if action == 'favorite':
        return set(body) == fields | {'favorite'} and type(body.get('favorite')) is bool
    return set(body) == fields


class MobileGateway(MobileAssets, LocalRequestHandler):
    def _same_host(self):
        address, port = self.server.server_address
        host = f'{address}:{port}'
        return (self.headers.get('Host') == host
                and self.headers.get('Origin') in (None, f'http://{host}'))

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
            if item not in ('', 'assets/pep.png', 'ui-styles.json') and not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*\.(?:js|css)', item):
                self._send(404, {'error':'asset not available'})
                return
            self._get_mobile(url, query)
            return
        preview = not post and re.fullmatch(r'/mobile-preview/([0-9a-f]{32}\.html)', path)
        if preview:
            path = '/media/' + preview.group(1)
        file_request = not post and FILES.fullmatch(path) and '..' not in path
        allowed = path == '/api/mobile/background' or path in (POST if post else GET) or file_request
        if not allowed:
            self._send(404, {'error':'not available on the phone link'})
            return
        if not self._guard((query.get('t') or [''])[0] if file_request else self.headers.get('X-Token')):
            return
        if path == '/api/mobile/background':
            if post:
                self._post_mobile_background()
            else:
                self._get_mobile_background()
            return
        if path == '/api/life' and url.query:
            self._send(400, {'error':'invalid life request'})
            return
        memory_message = None
        if path in ('/api/request-snapshot', '/api/memory/read'):
            required = {'message_id'} if path == '/api/request-snapshot' else {'message_id', 'id', 'offset'}
            query = parse_qs(url.query, keep_blank_values=True)
            valid = (required <= query.keys() <= (required | ({'version'} if path == '/api/memory/read' else set()))
                     and all(len(values) == 1 for values in query.values())
                     and MESSAGE_ID.fullmatch(query['message_id'][0]))
            if valid and path == '/api/memory/read':
                valid = (MESSAGE_ID.fullmatch(query['id'][0])
                         and re.fullmatch(r'[0-9]{1,8}', query['offset'][0])
                         and ('version' not in query or re.fullmatch(r'[a-fA-F0-9]{64}', query['version'][0])))
            if not valid:
                self._send(400, {'error':'invalid message details request'})
                return
            if path == '/api/memory/read':
                memory_message = query.pop('message_id')[0]
        # Only the fixed loopback endpoint is trusted; never accept a target from a phone request.
        conn = None
        try:
            endpoint = json.loads((self.server.data_dir / 'web_service.json').read_text(encoding='utf-8'))
            headers = {'X-Token': endpoint['token']}
            query.pop('t', None)
            if file_request:
                query['t'] = [endpoint['token']]
            target = path + ('?' + urlencode(query, doseq=True) if query else '')
            body = None
            if post:
                size = int(self.headers.get('Content-Length') or 0)
                if not 0 <= size <= 8 * 1024 * 1024 or self.headers.get('Transfer-Encoding'):
                    self._send(400, {'error':'invalid body'})
                    return
                if path == '/api/life' and not 0 < size <= 20000:
                    self._send(400, {'error':'invalid life request'})
                    return
                if path == '/api/request-reply' and (query or size > 32):
                    self._send(400, {'error':'invalid reply request'})
                    return
                if path == '/api/chat/translate' and (query or size > 40 * 1024):
                    self._send(400, {'error':'invalid translation request'})
                    return
                if path == '/api/message/action' and size > 128 * 1024:
                    self._send(400, {'error':'invalid message action'})
                    return
                if path == '/api/models/use' and size > 2048:
                    self._send(400, {'error':'invalid model selection'})
                    return
                body = self.rfile.read(size)
                if path == '/api/models/use':
                    try:
                        choice = json.loads(body)
                    except ValueError:
                        choice = None
                    if (not isinstance(choice, dict) or set(choice) != {'role', 'model'}
                            or choice.get('role') != self.server.character or not isinstance(choice.get('model'), str)
                            or not choice['model'].strip() or query):
                        self._send(400, {'error':'invalid model selection'})
                        return
                if path == '/api/life':
                    try:
                        life = json.loads(body)
                    except ValueError:
                        life = None
                    if not isinstance(life, dict):
                        self._send(400, {'error':'invalid life request'})
                        return
                if path == '/api/request-reply' and body.strip() != b'{}':
                    self._send(400, {'error':'invalid reply request'})
                    return
                if path == '/api/chat/translate':
                    try:
                        translation = json.loads(body)
                    except ValueError:
                        translation = None
                    if (not isinstance(translation, dict) or set(translation) != {'text'}
                            or not isinstance(translation['text'], str) or len(translation['text']) > 3000):
                        self._send(400, {'error':'invalid translation request'})
                        return
                if path == '/api/message/action':
                    try:
                        action = json.loads(body)
                    except ValueError:
                        action = None
                    if query or not valid_message_action(action):
                        self._send(400, {'error':'invalid message action'})
                        return
                headers['Content-Type'] = self.headers.get('Content-Type', 'application/json')
            conn = HTTPConnection('127.0.0.1', int(endpoint['port']), timeout=12)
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
            conn.request('POST' if post else 'GET', target, body, headers)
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
            self._send(upstream.status, result, upstream.getheader('Content-Type', 'application/json'))
        except (OSError, ValueError, KeyError, TypeError, HTTPException):
            self._send(503, {'error':'Desktop service unavailable, please retry'})
        finally:
            if conn is not None:
                conn.close()


def create_server(host, port, network, data_dir, phone_token, character):
    address = ipaddress.IPv4Address(host)
    network = ipaddress.IPv4Network(network)
    if (address not in network or not address.is_private or address.is_unspecified
            or address.is_link_local or address.is_multicast or network.prefixlen < 24):
        raise ValueError('Use a local IPv4 address and its local subnet')
    if not re.fullmatch(r'[A-Za-z0-9_-]{20,128}', phone_token):
        raise ValueError('Invalid phone key; use a random key file')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', character):
        raise ValueError('Invalid character')
    server = ThreadingHTTPServer((host, port), MobileGateway)
    server.network, server.data_dir = network, Path(data_dir)
    server.phone_token, server.character = phone_token, character
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('host', 'network', 'data-dir', 'key-file', 'character'):
        parser.add_argument(f'--{option}', required=True)
    parser.add_argument('--port', required=True, type=int)
    args = parser.parse_args()
    try:
        key = Path(args.key_file).read_text(encoding='utf-8').strip()
        server = create_server(args.host, args.port, args.network, args.data_dir, key, args.character)
    except (ValueError, OSError) as exc:
        parser.error('Could not start mobile gateway: ' + type(exc).__name__)
    with server:
        server.serve_forever()


if __name__ == '__main__':
    main()
