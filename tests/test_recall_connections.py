"""The recall network connections between turns.

Two HTTPS calls are made before Peter answers: the query embedding and the judge's background-model
call. Both providers keep an idle connection open far longer than one chat turn, but httpx drops an
idle socket after five seconds by default, so a turn that followed the previous one by more than that
paid a fresh DNS/TCP/TLS handshake every time (measured on this machine: 1.3-1.8 s cold against
0.40 s warm for the embedding host, 1.0 s cold against 0.45 s warm for the judge host). These tests
prove the transport now keeps the socket and the keeper's timing; the loopback server stands in for
the provider, so nothing is sent to a real endpoint and no model is called.
"""
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from veil.brain.recall import recall_judge
from veil.brain.recall.recall_judge import DEFAULTS, JudgeFailed, RecallJudge
from veil.brain.recall.brain_retrieval import QueryEmbedder
from veil.core.veil_agent import Budget, Store, make_model


class LoopbackProvider:
    """An OpenAI-shaped server on 127.0.0.1 that records every request and its connection."""

    def __init__(self, embedding=(0.25, 0.75), *, get_status=200):
        self.requests = []
        self.connections = []
        self.embedding = list(embedding)
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *_args):
                pass

            def _track(self, method):
                owner.requests.append((method, self.path))
                if not owner.connections or owner.connections[-1] is not self.connection:
                    owner.connections.append(self.connection)

            def _reply(self, payload, status=200):
                body = json.dumps(payload).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._track('GET')
                self._reply({'object': 'list', 'data': []}, get_status)

            def do_POST(self):
                self._track('POST')
                self.rfile.read(int(self.headers.get('Content-Length') or 0))
                self._reply({'object': 'list',
                             'data': [{'object': 'embedding', 'index': 0,
                                       'embedding': owner.embedding}],
                             'usage': {'prompt_tokens': 3, 'total_tokens': 3}})

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = 'http://127.0.0.1:%d/v1' % self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class _CountingEmbedder:
    def __init__(self):
        self.pings = 0

    def embed(self, text):
        return [1.0]

    def ping(self):
        self.pings += 1


class _CountingModel:
    def __init__(self):
        self.warms = 0
        self.last_timeout = None

    def provider_client(self, _provider):
        model = self

        class _Client:
            models = SimpleNamespace(list=lambda **kwargs: model._warm_call(**kwargs))

        return _Client()

    def _warm_call(self, **kwargs):
        self.warms += 1
        self.last_timeout = kwargs.get('timeout')


class KeeperTests(unittest.TestCase):
    def make_judge(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        cfg = SimpleNamespace(id='fake', provider={'model': 'judge-model'})
        store = Store(Path(root.name))
        memory = SimpleNamespace(cfg=cfg, store=store, budget=Budget(store))
        judge = RecallJudge(memory, cfg, _CountingModel(), dict(DEFAULTS))
        self.addCleanup(judge.close)
        memory._embedder = _CountingEmbedder()
        memory.embedder = lambda: memory._embedder
        return judge

    def test_a_burst_of_turns_shares_one_model_warmup(self):
        judge = self.make_judge()
        warmed = threading.Event()
        with mock.patch.object(judge, '_warm_model', side_effect=warmed.set) as warm:
            for _ in range(5):
                judge.prepare('message', {})
                self.assertTrue(warmed.wait(2))
            warm.assert_called_once()

    def test_the_keeper_pings_both_sockets_only_while_the_conversation_is_active(self):
        judge = self.make_judge()
        embedder, model = judge.memory._embedder, judge.model
        with mock.patch.object(recall_judge, 'KEEPALIVE_PING_SECONDS', 0.02), \
                mock.patch.object(recall_judge, 'KEEPALIVE_WINDOW_SECONDS', 0.12):
            judge.prepare('a message', {})
            time.sleep(0.08)
            self.assertGreaterEqual(embedder.pings, 2, 'the embedding socket must stay open')
            self.assertGreaterEqual(model.warms, 2, 'the judge socket must stay open')
            time.sleep(0.2)
            self.assertTrue(judge._keeper is None or not judge._keeper.is_alive(),
                            'the keeper must stop itself once no turn came for a while')
            quiet = (embedder.pings, model.warms)
            time.sleep(0.1)
            self.assertEqual((embedder.pings, model.warms), quiet)
            judge._touch_connections()
            time.sleep(0.05)
            self.assertGreater(embedder.pings, quiet[0],
                               'the next turn must start the keeper again')
        judge.close()
        stopped = embedder.pings
        time.sleep(0.05)
        self.assertEqual(embedder.pings, stopped, 'a closed judge must not keep pinging')

    def test_start_up_warms_without_embedding_and_a_real_query_still_works(self):
        for get_status in (200, 401):
            with self.subTest(get_status=get_status):
                provider = LoopbackProvider(get_status=get_status)
                self.addCleanup(provider.close)
                judge = self.make_judge()
                judge.memory.cfg.memory = {'base_url': provider.base_url, 'model': 'loopback-embedding',
                                           'input_cny_per_million': '1'}
                keys = mock.patch.object(QueryEmbedder, '_key', return_value='test-key')
                keys.start()
                self.addCleanup(keys.stop)
                judge.memory._embedder = QueryEmbedder(judge.memory.cfg, judge.memory.budget)
                self.addCleanup(judge.memory._embedder.close)
                ping_finished = threading.Event()
                ping = judge.memory._embedder.ping

                def tracked_ping():
                    try:
                        ping()
                    finally:
                        ping_finished.set()

                with mock.patch.object(judge.memory._embedder, 'ping', side_effect=tracked_ping):
                    judge.warm()
                    self.assertTrue(ping_finished.wait(2))
                self.assertEqual(provider.requests, [('GET', '/v1/models')])
                costs = judge.memory.store.root / 'costs.jsonl'
                self.assertFalse(costs.exists())
                self.assertEqual(tuple(judge.prepare('real query', {})), (0.25, 0.75))
                self.assertEqual(provider.requests, [('GET', '/v1/models'), ('POST', '/v1/embeddings')])
                events = [json.loads(line) for line in costs.read_text(encoding='utf-8').splitlines()]
                self.assertEqual(sum(event['type'] == 'reserve' for event in events), 1)
                judge._ping_connections()
                self.assertEqual(tuple(judge.prepare('next query', {})), (0.25, 0.75))
                self.assertEqual([method for method, _ in provider.requests], ['GET', 'POST', 'GET', 'POST'])
                self.assertEqual(len(provider.connections), 1)
                self.assertGreaterEqual(judge.memory._embedder.keepalive_seconds, 60)
                deadline = time.monotonic() + 2
                while judge.model.last_timeout is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(judge.model.last_timeout, recall_judge.CONNECTION_WARM_TIMEOUT_SECONDS)

    def test_prepare_after_close_reports_closed(self):
        judge = self.make_judge()
        judge.close()
        with self.assertRaises(JudgeFailed) as error:
            judge.prepare('after close', {})
        self.assertEqual(error.exception.reason, 'closed')
        self.assertEqual(judge.last['kind'], 'failed')


class MakeModelWarmTests(unittest.TestCase):
    def test_the_background_prewarm_opens_the_connection_without_a_chat_request(self):
        provider = LoopbackProvider()
        self.addCleanup(provider.close)
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        Path(root.name, '.env').write_text('TEST_KEY=test-key\n', encoding='utf-8')
        background = {'model': 'judge', 'base_url': provider.base_url, 'api_key_env': 'TEST_KEY'}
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
