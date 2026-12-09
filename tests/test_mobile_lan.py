import json
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase

from veil.server.mobile_gateway import create_server


KEY = 'demo-' * 5
LOCAL_KEY = 'local-' * 5


@contextmanager
def serve(server):
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()


class FakeDesktop(BaseHTTPRequestHandler):
    def do_GET(self):
        self.reply()

    def do_POST(self):
        self.reply()

    def reply(self):
        raw = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        assert self.headers.get('X-Token') == LOCAL_KEY
        self.server.calls.append((self.command, self.path, json.loads(raw) if raw else None))
        if self.path.startswith('/media/'):
            content, mime = b'<p>Example attachment</p>', 'application/octet-stream'
        else:
            value = {'items': ['m1']} if self.path == '/api/message/action' else {'ok': True}
            content, mime = json.dumps(value).encode(), 'application/json'
        self.send_response(200)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_):
        pass


class MobileLanTest(TestCase):
    @contextmanager
    def phone(self, folder):
        desktop = ThreadingHTTPServer(('127.0.0.1', 0), FakeDesktop)
        desktop.calls = []
        with serve(desktop) as port:
            (Path(folder) / 'web_service.json').write_text(
                json.dumps({'port': port, 'token': LOCAL_KEY}), encoding='utf8')
            with serve(create_server('127.0.0.1', 0, '127.0.0.0/24', folder, KEY, 'fixture')) as phone:
                yield phone, desktop.calls

    def request(self, port, path, data=None, *, key=KEY):
        headers = {'X-Token': key} if key else {}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        connection = HTTPConnection('127.0.0.1', port, timeout=4)
        try:
            connection.request('POST' if data is not None else 'GET', path,
                               json.dumps(data) if data is not None else None, headers)
            with connection.getresponse() as response:
                return response.status, response.headers, response.read()
        finally:
            connection.close()

    def test_mobile_page_reuses_desktop_and_limits_access(self):
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            self.assertEqual(self.request(port, '/mobile/')[0], 403)
            status, _, body = self.request(port, f'/mobile/?t={KEY}')
            self.assertEqual(status, 200)
            self.assertIn(b'src="chat-bubbles.js"', body)
            self.assertIn(b'src="chat.js"', body)
            self.assertIn(b'src="mobile-bridge.js"', body)
            self.assertIn(b"connect-src 'self'", body)
            self.assertEqual(self.request(port, '/mobile/mobile.css')[0], 200)
            self.assertEqual(self.request(port, '/api/health', key=None)[0], 403)
            self.assertEqual(self.request(port, '/api/exit', {})[0], 404)
            self.assertEqual(self.request(port, '/api/health')[0], 200)
            self.assertEqual(calls, [('GET', '/api/health', None)])

    def test_shared_chat_actions_and_life_forward_without_a_second_backend(self):
        examples = {
            '/api/send': {'text': 'Fixture', 'request_id': 'one'},
            '/api/message/action': {'action': 'create_transfer', 'card': {
                'amount': '5', 'note': 'fixture', 'client_id': 'client-demo'}},
            '/api/models/use': {'role': 'autonomy', 'model': 'mock'},
            '/api/request-reply': {},
            '/api/life': {'action': 'fixture'},
            '/api/pending-approvals': {'id': 'fixture', 'decision': 'deny'},
            '/api/approve': {'id': 1, 'answer': 'n'},
            '/api/voice': {'mime': 'audio/ogg', 'data': 'test'},
            '/api/voice/retry': {'media_id': 'fixture'},
            '/api/transcribe': {'mime': 'audio/ogg', 'data': 'test'},
            '/api/stickers': {'action': 'fixture'},
            '/api/stickers/upload': {'pack': 'fixture', 'data': 'test'},
        }
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            for path, data in examples.items():
                with self.subTest(path=path):
                    self.assertEqual(self.request(port, path, data)[0], 200)
                    self.assertEqual(calls[-1], ('POST', path, data))
            self.assertEqual(self.request(port, '/api/life')[0], 200)

    def test_lan_requires_tls_and_snapshot_queries_are_scoped(self):
        with TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, 'HTTPS'):
                create_server('192.168.50.10', 0, '192.168.50.0/24', folder, KEY, 'fixture')
            with self.phone(folder) as (port, calls):
                for path in ('/api/request-snapshots?limit=12', '/api/request-snapshot?id=one',
                             '/api/request-snapshot?message_id=two', '/api/pending-approvals'):
                    self.assertEqual(self.request(port, path)[0], 200)
                    self.assertEqual(calls[-1], ('GET', path, None))
                self.assertEqual(self.request(port, '/api/request-snapshots?limit=100')[0], 400)

    def test_memory_is_limited_to_the_selected_message(self):
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            endpoint = '/api/memory/read?offset=0&message_id=one&id='
            self.assertEqual(self.request(port, endpoint + 'unlinked')[0], 404)
            self.assertEqual(self.request(port, endpoint + 'm1')[0], 200)
            self.assertEqual(calls[-1], ('GET', '/api/memory/read?offset=0&id=m1', None))

    def test_wallpaper_and_html_preview_stay_phone_local(self):
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            endpoint = '/api/mobile/background'
            self.assertEqual(self.request(port, endpoint, {'data': '/9j/AA=='})[0], 200)
            self.assertEqual(json.loads(self.request(port, endpoint)[2])['dataUrl'],
                             'data:image/jpeg;base64,/9j/AA==')
            self.assertEqual(self.request(port, endpoint, {'clear': True})[0], 200)
            self.assertEqual(calls, [])
            preview = '/mobile-preview/' + 'a' * 32 + '.html?t=' + KEY
            status, headers, body = self.request(port, preview)
            self.assertEqual(status, 200)
            self.assertIn('sandbox allow-scripts', headers['Content-Security-Policy'])
            self.assertEqual(body, b'<p>Example attachment</p>')
