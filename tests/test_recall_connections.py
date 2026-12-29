import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from veil.core.veil_agent import make_model


class LoopbackProvider:
    """An OpenAI-shaped server on 127.0.0.1 that records every request and its connection."""

    def __init__(self):
        self.requests = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *_args):
                pass

            def do_GET(self):
                owner.requests.append(('GET', self.path))
                payload = {'object': 'list', 'data': []}
                body = json.dumps(payload).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = 'http://127.0.0.1:%d/v1' % self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ProviderConnectionTests(unittest.TestCase):
    def test_the_background_prewarm_opens_the_connection_without_a_chat_request(self):
        provider = LoopbackProvider()
        self.addCleanup(provider.close)
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        Path(root.name, '.env').write_text('TEST_KEY=test-key\n', encoding='utf-8')
        background = {'model': 'background', 'base_url': provider.base_url, 'api_key_env': 'TEST_KEY'}
        cfg = SimpleNamespace(models=None, provider_name='test', max_output_tokens=1024,
                              provider={'model': 'chat', 'base_url': provider.base_url,
                                        'api_key_env': 'TEST_KEY'},
                              background_provider=background)
        clients, call = make_model(root.name, cfg, provider=background)
        with clients:
            call.provider_client(dict(background)).models.list()
        self.assertEqual([method for method, _path in provider.requests], ['GET'])
        self.assertTrue(provider.requests[0][1].endswith('/models'))


if __name__ == '__main__':
    unittest.main()
