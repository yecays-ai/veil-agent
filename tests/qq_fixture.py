"""An isolated OneBot HTTP/WS process, real Hub/chat storage and an offline model."""

import asyncio
import base64
import json
import queue
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from tests.file_tool_fixture import file_tool_options
from tests.test_free_reply import TOML
from veil.core.budget import ActivityState
from veil.core.veil_agent import Budget, Chat, Store, load_character
from veil.server.web_agent import Hub, serve_chat


PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLttAAAAABJRU5ErkJggg=='
)


def eventually(fn, seconds=8):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        result = fn()
        if result:
            return result
        time.sleep(0.025)
    raise AssertionError('condition did not become true')


class QQEndpoint:
    def __init__(self):
        self.ready, self.done, self.events = threading.Event(), threading.Event(), queue.Queue()
        self.connected = threading.Event()
        self.connection_number = 0
        self.calls = []
        self.responses = {}
        self.account, self.delivery = 1001, 'ok'
        self.thread = threading.Thread(target=lambda: asyncio.run(self.serve()), daemon=True)
        self.thread.start()
        self.ready.wait(6)

    async def serve(self):
        async def api(req):
            if req.headers.get('Authorization') != 'Bearer http-test':
                return web.Response(status=401)
            op, params = req.match_info['op'], await req.json()
            self.calls.append((op, params))
            if op in self.responses:
                result = self.responses[op](params)
                if isinstance(result, web.Response):
                    return result
                data = result
            elif op == 'get_login_info':
                data = {'user_id': self.account, 'nickname': 'Fictional'}
            elif op == 'send_private_msg':
                uncertain = self.delivery(params) if callable(self.delivery) else self.delivery == 'unknown'
                if uncertain:
                    return web.json_response({'status': 'async', 'retcode': 1})
                data = {'message_id': str(len(self.calls))}
            elif op == 'get_friend_list':
                data = [{'user_id': 2002, 'nickname': 'Fictional Friend'}]
            elif op == 'get_qzone_msg_list':
                data = {
                    'msglist': [
                        {
                            'tid': 'post1',
                            'uin': 2002,
                            'time': 11,
                            'content': 'photo',
                            'images': [{'url': 'https://example.invalid/fixture.png'}],
                        }
                    ]
                }
            elif op == 'get_qzone_msg_detail':
                data = {'tid': 'post1', 'comments': [{'comment_id': 'c1', 'uin': '2002', 'content': 'hello'}]}
            elif op in (
                'comment_qzone',
                'like_qzone',
                'unlike_qzone',
                'send_qzone_msg',
                'set_friend_add_request',
                'set_self_longnick',
                'set_qq_profile',
                'set_qq_avatar',
            ):
                data = {}
            else:
                return web.json_response({'status': 'failed', 'retcode': 1404})
            return web.json_response({'status': 'ok', 'retcode': 0, 'data': data})

        async def events(req):
            if req.headers.get('Authorization') != 'Bearer ws-test':
                return web.Response(status=401)
            ws = web.WebSocketResponse()
            await ws.prepare(req)
            self.connection_number += 1
            number = self.connection_number
            self.connected.set()
            try:
                while (
                    not self.done.is_set()
                    and not ws.closed
                    and number == self.connection_number
                    and req.transport is not None
                    and not req.transport.is_closing()
                ):
                    try:
                        event = self.events.get_nowait()
                    except queue.Empty:
                        await asyncio.sleep(0.025)
                    else:
                        await ws.send_json(event)
            finally:
                await ws.close()
            return ws

        app = web.Application()
        app.router.add_get('/', events)
        app.router.add_post('/{op}', api)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        self.port = runner.addresses[0][1]
        self.ready.set()
        while not self.done.is_set():
            await asyncio.sleep(0.025)
        await runner.cleanup()

    def emit(self, peer, mid, content, *, extra=(), account=1001, nickname='Fictional'):
        self.events.put(
            {
                'post_type': 'message',
                'message_type': 'private',
                'time': 1711000000 + mid,
                'self_id': account,
                'user_id': peer,
                'message_id': mid,
                'sender': {'nickname': nickname},
                'message': [{'type': 'text', 'data': {'text': content}}, *extra],
            }
        )

    def close(self):
        self.done.set()
        self.thread.join(6)


class QQFixture(unittest.TestCase):
    use_brain = False

    @property
    def qq(self):
        return self.chat.mcp_services.channel('qq')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        char = self.root / 'characters/test'
        char.mkdir(parents=True)
        (self.root / 'persona').mkdir()
        (self.root / 'persona/test.md').write_text('Synthetic companion.', encoding='utf-8')
        (char / 'character.toml').write_text(
            TOML.replace(
                'max_input_tokens = 6000', 'max_input_tokens = 70000\ninput_modalities = ["text","image"]'
            ),
            encoding='utf-8',
        )
        cfg = replace(
            load_character(self.root, 'test'),
            tools={'enabled': True, 'max_steps': 20, 'lab': False,
                   'tool_groups': ['other', 'memory_admin'] if self.use_brain else ['other']},
        )
        self.store = Store(self.root / 'data')
        role = self.store.root / 'test'
        role.mkdir(exist_ok=True)
        if self.use_brain:
            from veil.brain.storage.brain_authority import prepare_brain_database as prepare

            prepare(self.store, cfg.id)
        self.endpoint = QQEndpoint()
        self.addCleanup(self.endpoint.close)
        port = self.endpoint.port
        (role / 'qq-account.json').write_text(
            json.dumps(
                {
                    'owner': '1200',
                    'account': '1001',
                    'ws': f'ws://127.0.0.1:{port}',
                    'http': f'http://127.0.0.1:{port}',
                    'ws_token': 'ws-test',
                    'http_token': 'http-test',
                    'audience': 'friends',
                }
            ),
            encoding='utf-8',
        )
        self.requests = []
        self.script = None

        def model(messages, *args, **kwargs):
            if 'Decide whether' in str(messages[0].get('content', ''))[:100]:
                return SimpleNamespace(content='{"action":"none"}', tool_calls=[]), 8, 2, 0
            self.requests.append((messages, args, kwargs))
            if self.script:
                return self.script(messages, kwargs.get('tools') or []), 25, 4, 0
            return SimpleNamespace(content='An ordinary reply.', tool_calls=[]), 25, 4, 0

        self.offline_model = model
        self.hub = Hub(
            'Test', ActivityState(role / 'state.json'), media_root=role / 'media', data_root=self.store.root
        )
        self.chat = self.make_chat(cfg)
        self.chat.life_records.set_auto_record_enabled(False)
        self.chat.mcp_services.save(
            {'enabled': True, 'services': [{'id': 'qq', 'builtin': True, 'enabled': True}]}
        )
        self.addCleanup(self.chat.mcp_services.close)
        self.worker = threading.Thread(target=serve_chat, args=(self.chat, self.hub, True), daemon=True)
        self.worker.start()

        def stop():
            self.hub.request_stop()
            self.worker.join(10)

        self.addCleanup(stop)
        self.assertTrue(self.endpoint.connected.wait(6))

    def make_chat(self, cfg):
        budget = Budget(self.store)
        memory, options = None, {}
        if self.use_brain:
            from veil.brain.memory_agent import Memory
            from veil.brain.memory_native import NativeMemoryTools
            from veil.tools.tools_agent import FilesystemTools

            memory = self.enterContext(Memory(cfg, self.store, budget, self.offline_model))
            files = FilesystemTools(self.root, cfg, self.store)
            options = file_tool_options(files, NativeMemoryTools(memory, model=self.offline_model))
        return Chat(cfg, self.store, budget, self.offline_model, memory, output=self.hub.output, **options)

    def restart_product(self):
        cfg = self.chat.cfg
        self.hub.request_stop()
        self.worker.join(10)
        self.assertFalse(self.worker.is_alive())
        self.store = Store(self.store.root)
        role = self.store.root / cfg.id
        self.hub = Hub(
            'Test', ActivityState(role / 'state.json'), media_root=role / 'media', data_root=self.store.root
        )
        self.chat = self.make_chat(cfg)
        self.chat.life_records.set_auto_record_enabled(False)
        self.addCleanup(self.chat.mcp_services.close)
        previous = self.endpoint.connection_number
        self.worker = threading.Thread(target=serve_chat, args=(self.chat, self.hub, True), daemon=True)
        self.worker.start()
        eventually(lambda: self.endpoint.connection_number > previous)
