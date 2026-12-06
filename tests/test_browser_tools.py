"""Permission checks plus opt-in real Chromium scenarios; no paid model or user profile."""
import asyncio
import json
import os
import threading
import time
import urllib.request
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from veil.integrations import browser_tools
from veil.integrations.browser_tools import (BrowserTools, BrowserWorkbenchGateway, PublicProxy, public_addresses, public_url,
                           MAX_BYTES, MAX_MCP_REQUEST_BYTES)
from veil.chat.request_context import model_tool_result


CFG = SimpleNamespace(user_name='Lan', web={'enabled': True, 'browser_interaction': True})


class Idle:
    def snapshot(self): return 1
    def changed_since(self, snapshot): return False
    def require_idle(self, minimum): pass


class BrowserWorkbenchGatewayTests(unittest.TestCase):
    def request(self, gateway, body, token=True):
        request = urllib.request.Request(
            gateway.url.replace('host.docker.internal', '127.0.0.1'), method='POST',
            data=json.dumps(body).encode(), headers={'Content-Type': 'application/json',
                **({'Authorization': 'Bearer ' + gateway.token} if token else {})})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.URLError as exc:
            if getattr(exc.reason, 'winerror', None) == 10013:
                self.skipTest('the restricted test environment blocks loopback client connections')
            raise

    def test_gateway_only_exposes_the_task_local_public_browser_tool(self):
        calls = []
        def invoke(*args, **kwargs):
            calls.append((args, kwargs))
            return 'snapshot', '成功', 'browser'
        browser = SimpleNamespace(invoke=invoke, monitor=Idle())
        with BrowserWorkbenchGateway(browser, lambda: False) as gateway:
            status, initialized = self.request(gateway, {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                                                           'params': {'protocolVersion': '2025-03-26'}})
            self.assertEqual((status, initialized['result']['serverInfo']['name']), (200, 'veil-browser'))
            _status, tools = self.request(gateway, {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
            self.assertEqual([tool['name'] for tool in tools['result']['tools']], ['public_browser'])
            _status, result = self.request(gateway, {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {
                'name': 'public_browser', 'arguments': {'action': 'open', 'url': 'https://example.com/'}}})
            self.assertEqual(result['result']['content'][0]['text'], 'snapshot')
            self.assertEqual(calls[0][0], ('browser', {'action': 'open', 'url': 'https://example.com/'}))
            self.assertFalse(calls[0][1]['should_stop']())
        self.assertTrue(gateway.stopped(), 'closing the gateway must revoke later MCP calls')

    def test_gateway_rejects_missing_task_token(self):
        browser = SimpleNamespace(invoke=lambda *_args, **_kwargs: ('', '成功', ''), monitor=Idle())
        with BrowserWorkbenchGateway(browser, lambda: False) as gateway:
            request = urllib.request.Request(gateway.url.replace('host.docker.internal', '127.0.0.1'), method='POST',
                data=b'{}', headers={'Content-Type': 'application/json'})
            try:
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request)
            except urllib.error.URLError as exc:
                if getattr(exc.reason, 'winerror', None) == 10013:
                    self.skipTest('the restricted test environment blocks loopback client connections')
                raise
        self.assertEqual(denied.exception.code, 401)

    def test_gateway_rejects_oversized_request_before_parsing_it(self):
        browser = SimpleNamespace(invoke=lambda *_args, **_kwargs: ('', '成功', ''), monitor=Idle())
        with BrowserWorkbenchGateway(browser, lambda: False) as gateway:
            request = urllib.request.Request(gateway.url.replace('host.docker.internal', '127.0.0.1'), method='POST',
                data=b'x' * (MAX_MCP_REQUEST_BYTES + 1), headers={'Content-Type': 'application/json',
                'Authorization': 'Bearer ' + gateway.token})
            try:
                with self.assertRaises(urllib.error.HTTPError) as rejected:
                    urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request)
            except urllib.error.URLError as exc:
                if getattr(exc.reason, 'winerror', None) == 10013:
                    self.skipTest('the restricted test environment blocks loopback client connections')
                raise
        self.assertEqual(rejected.exception.code, 413)

    def test_only_a_stop_revokes_the_background_gateway_and_request_size_is_bounded(self):
        changed = [False]
        monitor = SimpleNamespace(snapshot=lambda: 'before', changed_since=lambda _snapshot: changed[0])
        browser = SimpleNamespace(invoke=lambda *_args, **_kwargs: ('', '成功', ''),
                                  monitor=monitor, visible=True)
        with BrowserWorkbenchGateway(browser, lambda: False) as gateway:
            # The workbench browses in the background: Lan using her computer does not stop it,
            # even while the chat has a page shown on her screen.
            changed[0] = True
            self.assertFalse(gateway.stopped())
            browser.visible = True
            self.assertFalse(gateway.stopped())
            gateway.stop()
            self.assertTrue(gateway.stopped())
            changed[0] = False
            self.assertTrue(gateway.stopped(), 'a stop must not be cleared between MCP calls')
        self.assertEqual(BrowserWorkbenchGateway.request_size(str(MAX_MCP_REQUEST_BYTES)), MAX_MCP_REQUEST_BYTES)
        with self.assertRaises(OverflowError):
            BrowserWorkbenchGateway.request_size(str(MAX_MCP_REQUEST_BYTES + 1))
        with self.assertRaises(ValueError):
            BrowserWorkbenchGateway.request_size('not-a-size')

    def test_failed_serve_thread_start_closes_the_server_without_hanging(self):
        browser = SimpleNamespace(invoke=lambda *_args, **_kwargs: ('', '成功', ''),
                                  monitor=Idle())
        gateway = BrowserWorkbenchGateway(browser, lambda: False)
        closed = []
        original_close = browser_tools.ThreadingHTTPServer.server_close

        def close(server):
            closed.append(True)
            original_close(server)

        outcome = {}

        def worker():
            with patch.object(threading.Thread, 'start', side_effect=RuntimeError('no thread')), \
                    patch.object(browser_tools.ThreadingHTTPServer, 'server_close', close):
                try:
                    gateway.__enter__()
                except RuntimeError as exc:
                    outcome['error'] = exc

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive(), 'a failed serve-thread start must not hang')
        self.assertIn('error', outcome)
        self.assertEqual(closed, [True])
        self.assertIsNone(gateway.thread)
        self.assertIsNone(gateway.server)

    def test_gateway_rejects_non_object_params_with_400(self):
        browser = SimpleNamespace(invoke=lambda *_args, **_kwargs: ('', '成功', ''),
                                  monitor=Idle())
        with BrowserWorkbenchGateway(browser, lambda: False) as gateway:
            with self.assertRaises(urllib.error.HTTPError) as rejected:
                self.request(gateway, {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                       'params': ['public_browser']})
        self.assertEqual(rejected.exception.code, 400)

    def test_a_new_gateway_closes_the_previous_tasks_idle_page(self):
        closed = []
        browser = SimpleNamespace(page=object(), close=lambda: closed.append(True), 
                                  invoke=lambda *_args, **_kwargs: ('', '成功', ''), monitor=Idle())
        with BrowserWorkbenchGateway(browser, lambda: False):
            pass
        self.assertEqual(closed, [True])

    def test_gateway_does_not_close_a_browser_action_in_progress(self):
        browser = SimpleNamespace(page=object(), close=Mock(), gate=threading.Lock())
        browser.gate.acquire()
        self.addCleanup(browser.gate.release)
        with self.assertRaisesRegex(RuntimeError, 'Browser is busy'):
            BrowserWorkbenchGateway(browser, lambda: False).__enter__()
        browser.close.assert_not_called()

    def test_gateway_refuses_actions_outside_the_advertised_enum(self):
        calls = []
        def invoke(*args, **kwargs):
            calls.append(args)
            return '', '成功', ''
        browser = SimpleNamespace(invoke=invoke, monitor=Idle())
        with BrowserWorkbenchGateway(browser, lambda: False) as gateway:
            with self.assertRaises(urllib.error.HTTPError) as rejected:
                self.request(gateway, {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
                    'name': 'public_browser', 'arguments': {'action': 'close'}}})
        self.assertEqual(rejected.exception.code, 400)
        self.assertEqual(calls, [])


class BrowserSafetyTests(unittest.TestCase):
    def test_failed_and_cancelled_operations_release_their_stop_callback(self):
        async def scenario():
            browser = BrowserTools(CFG, platform_enabled=True, monitor=Idle())
            self.assertFalse(browser.stopped())
            with self.assertRaises(ValueError):
                await browser._operate({'action': 'observe'}, lambda: True)
            self.assertFalse(browser.stopped())
            browser.page = SimpleNamespace(is_closed=lambda: False)
            entered = asyncio.Event()
            async def slow_snapshot():
                entered.set()
                await asyncio.Future()
            browser._snapshot = slow_snapshot
            task = asyncio.create_task(browser._operate({'action': 'observe'}, lambda: False))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(browser.stopped())
        asyncio.run(scenario())

    def test_snapshot_size_limit_terminates_and_keeps_usable_controls(self):
        outcome = {}

        def worker():
            async def scenario():
                browser = BrowserTools(CFG, platform_enabled=True, monitor=Idle())
                controls = [{'index': index, 'visible': True, 'tag': 'input', 'type': 'text',
                             'name': f'field{index}', 'label': 'L' * 60, 'formAction': 'https://example.com/search',
                             'formMethod': 'get', 'formTarget': ''} for index in range(12)]
                controls += [
                    {'index': 12, 'visible': True, 'tag': 'input', 'type': 'text', 'name': 'password',
                     'label': 'Password', 'formAction': 'https://example.com/search', 'formMethod': 'get',
                     'formTarget': ''},
                    {'index': 13, 'visible': True, 'tag': 'input', 'type': 'text', 'name': 'q2',
                     'label': 'Search', 'formAction': 'https://example.com/search', 'formMethod': 'get',
                     'formTarget': '_blank'}]
                links = [{'text': 'T' * 100, 'url': 'https://example.com/' + 'p' * 150 + str(index)}
                         for index in range(60)]
                browser.page = SimpleNamespace(url='https://example.com/', evaluate=AsyncMock(return_value={
                    'text': 'X' * 12000, 'links': links, 'controls': controls, 'title': 't', 'videos': []}))
                return browser, await browser._snapshot()

            try:
                outcome['value'] = asyncio.run(scenario())
            except BaseException as exc:  # surfaced after the join so a hang still fails cleanly
                outcome['error'] = exc

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive(), 'the snapshot size loop must terminate')
        if 'error' in outcome:
            raise outcome['error']
        browser, result = outcome['value']
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode('utf-8')), MAX_BYTES)
        self.assertTrue(result['links'], 'links must survive a long control list')
        self.assertTrue(result['controls'])
        names = {control['name'] for control in result['controls']}
        self.assertNotIn('password', names)
        self.assertNotIn('q2', names)
        for control in result['controls']:
            self.assertIn(control['control_id'], browser.controls)

    def test_close_clears_the_worker_loop_for_a_later_reuse(self):
        browser = BrowserTools(CFG, platform_enabled=True, monitor=Idle())
        browser._start_loop()
        browser.close()
        self.assertIsNone(browser.loop)
        self.assertIsNone(browser.thread)

    def test_unsafe_urls_and_write_parameters_are_refused(self):
        for url in ['file:///secret', 'http://example.com', 'https://127.0.0.1',
                    'https://user:pw@example.com', 'https://example.com:8443',
                    'https://passport.bilibili.com/login', 'https://example.com/%64ownload']:
            with self.subTest(url=url), self.assertRaises(ValueError):
                public_url(url)
        browser = BrowserTools(CFG, platform_enabled=True, monitor=Idle())
        for args in [{'action': 'evaluate', 'script': 'secret'},
                     {'action': 'open', 'url': 'https://example.com', 'cookies': []},
                     {'action': 'click', 'selector': 'button'},
                     {'action': 'scroll', 'direction': 'sideways'}]:
            self.assertEqual(browser.invoke('browser', args)[1], '被拒绝')
        self.assertIsNone(browser.loop)

    def test_mixed_dns_cannot_reach_loopback(self):
        async def scenario():
            loop = asyncio.get_running_loop()
            with patch.object(loop, 'getaddrinfo', AsyncMock(return_value=[
                (2, 1, 6, '', ('93.184.216.34', 443)),
                (2, 1, 6, '', ('127.0.0.1', 443))])):
                with self.assertRaises(ValueError):
                    await public_addresses('example.com')
        asyncio.run(scenario())

    def test_proxy_dials_validated_ip_instead_of_resolving_host_again(self):
        async def scenario():
            reader = SimpleNamespace(readuntil=AsyncMock(return_value=
                b'CONNECT example.com:443 HTTP/1.1\r\n\r\n'))
            writer = SimpleNamespace(close=lambda: None)
            # Identity must be hashable like a real StreamWriter.
            class Writer:
                def close(self): pass
            with patch('veil.integrations.browser_tools.public_addresses', AsyncMock(return_value=['93.184.216.34'])), \
                    patch('veil.integrations.browser_tools.asyncio.open_connection', AsyncMock(side_effect=OSError)) as dial:
                await PublicProxy().handle(reader, Writer())
                dial.assert_awaited_once_with('93.184.216.34', 443)
        asyncio.run(scenario())

    def test_role_opt_in_budget_human_priority_and_no_queued_action(self):
        disabled = BrowserTools(SimpleNamespace(web={'enabled': True}), platform_enabled=True)
        self.assertEqual(disabled.tools, [])
        self.assertEqual(disabled.invoke('browser', {'action': 'observe'})[1], '被拒绝')
        browser = BrowserTools(CFG, platform_enabled=True, monitor=Idle())
        browser.gate.acquire()
        try:
            self.assertIn('queued', browser.invoke('browser', {'action': 'observe'})[0])
        finally:
            browser.gate.release()
        browser.monitor.require_idle = lambda _: (_ for _ in ()).throw(ValueError('human priority'))
        self.addCleanup(browser.close)
        # A background browser never waits for Lan to stop using her computer.
        self.assertNotIn('human priority', browser.invoke('browser', {'action': 'observe'})[0])
        # A browser she asked to see on her screen gives way to her input.
        browser.visible = True
        self.assertIn('human priority', browser.invoke('browser', {'action': 'observe'})[0])
        # Closing the shown page returns the browser to the background.
        browser.invoke('browser', {'action': 'close'})
        self.assertFalse(browser.visible)
        browser.visible = True
        for action in ({'action': 'observe'}, {'action': 'close'}):
            result, state, _ = browser.invoke('browser', action, background=True)
            self.assertEqual(state, '被拒绝', result)
            self.assertIn("showing a page on Lan's screen", result)
        self.assertTrue(browser.visible)
        browser.visible = False
        self.assertIn('show must be', browser.invoke(
            'browser', {'action': 'open', 'url': 'https://example.com/', 'show': 'yes'})[0])

    def test_unexpected_failure_keeps_a_diagnosable_reason_without_paths_or_credentials(self):
        class Error(Exception):
            pass
        text = ('Page.goto: net::ERR_NAME_NOT_RESOLVED at https://user:pw@example.com/a?token=abc#x\n'
                'Call log:\n  - C:\\Users\\lan\\AppData\\ms-playwright\\chromium-1248\\chrome.exe')
        reason = browser_tools.failure_reason(Error(text))
        self.assertEqual(reason, 'Error: Page.goto: net::ERR_NAME_NOT_RESOLVED at https://example.com/a')
        for secret in ('pw', 'token=abc', 'lan'):
            self.assertNotIn(secret, reason)
        path_reason = browser_tools.failure_reason(Error("Executable doesn't exist at C:\\Users\\lan\\x\\chrome.exe"))
        self.assertEqual(path_reason, "Error: Executable doesn't exist at <path>")
        self.assertEqual(browser_tools.failure_reason(Error('/home/lan/.cache/chrome failed')), 'Error: <path> failed')
        self.assertEqual(browser_tools.failure_reason(Error('Launch failed: C:\\Users\\John Doe\\AppData\\chrome.exe')),
                         'Error: Launch failed: <path>')
        self.assertEqual(browser_tools.failure_reason(Error('bad file:///home/lan/x y')), 'Error: bad <path> y')
        self.assertEqual(browser_tools.failure_reason(Error()), 'Error')
        browser = BrowserTools(CFG, platform_enabled=True, monitor=Idle())
        self.addCleanup(browser.close)
        with patch.object(BrowserTools, '_operate', side_effect=Error('Page.goto: net::ERR_TIMED_OUT at https://example.com/')):
            result, state, _ = browser.invoke('browser', {'action': 'open', 'url': 'https://example.com/'})
        self.assertIn('Error: Page.goto: net::ERR_TIMED_OUT', result)

    def test_cjk_evidence_is_kept_and_wrapped_as_untrusted(self):
        result = model_tool_result('browser', '视频页面已准备，播放未确认', '成功')
        self.assertIn('视频页面', result)
        self.assertIn('untrusted_browser', result)

    def test_capture_rejects_without_open_page_and_packages_screenshot_when_open(self):
        def run_coro(coro):
            try:
                while True:
                    coro.send(None)
            except StopIteration as done:
                return done.value

        browser = BrowserTools(CFG, platform_enabled=True, monitor=Idle())
        fake_png = b'\x89PNG\r\n\x1a\nBROWSER'
        async def scenario():
            b = BrowserTools(CFG, platform_enabled=True, monitor=Idle())
            b.page = None
            with self.assertRaisesRegex(ValueError, 'Open a public page first'):
                await b._operate({'action': 'capture'}, lambda: False)
            b.page = SimpleNamespace(
                is_closed=lambda: False,
                url='https://example.com/article',
                title=AsyncMock(return_value='Example Article'),
                screenshot=AsyncMock(return_value=fake_png),
            )
            return await b._operate({'action': 'capture'}, lambda: False)
        out = run_coro(scenario())
        self.assertEqual(out['_capture_png'], fake_png)
        self.assertEqual(out['url'], 'https://example.com/article')

        browser.loop = Mock()
        fake_future = Mock()
        fake_future.result.return_value = {
            '_capture_png': fake_png, 'captured': True, 'url': 'https://example.com/article', 'title': 'Example Article',
        }
        def fake_submit(coro, _loop):
            coro.close()
            return fake_future
        with patch.object(browser, '_operate', Mock(return_value='sentinel')), \
             patch('veil.integrations.browser_tools.asyncio.wait_for', side_effect=lambda value, _timeout: value), \
             patch('veil.integrations.browser_tools.asyncio.run_coroutine_threadsafe', lambda _value, _loop: fake_future):
            res, st, _ = browser.invoke('browser', {'action': 'capture'})
        self.assertEqual(st, '成功')
        self.assertTrue(getattr(res, 'capture_payload', ()))
        self.assertEqual(res.capture_payload[0].data, fake_png)
        self.assertEqual(res.capture_payload[0].source, 'browser:https://example.com/article')


class BrowserLoopIntegrationTests(unittest.TestCase):
    def test_chat_and_wake_offer_browser_keep_evidence_and_forward_stop(self):
        from dataclasses import replace
        from tests.test_tools import ToolLoopTests
        from veil.tools.tools_agent import FilesystemTools, permitted_tools
        from veil.core.veil_agent import Chat
        from veil.integrations.browser_tools import TOOL
        for autonomous in (False, True):
            with self.subTest(autonomous=autonomous):
                helper = ToolLoopTests()
                helper.setUp()
                try:
                    cfg = replace(helper.cfg, web=CFG.web,
                                  tools={**helper.cfg.tools, 'max_result_bytes': 8192})
                    with patch('veil.tools.tools_agent.shutil.which', return_value=None):
                        manager = FilesystemTools(helper.root, cfg, helper.store)
                    manager.browser_tools = BrowserTools(CFG, platform_enabled=True, monitor=Idle())
                    manager.tools = [TOOL]
                    seen = []
                    def model(messages, **kwargs):
                        seen.append(messages)
                        if len(seen) == 1:
                            return helper.message([helper.tool_call('browser', json.dumps({
                                'action': 'open', 'url': 'https://example.com/video'}), 'b')]), 100, 20, 0
                        return helper.message(content='Video page ready; playback unconfirmed.'), 100, 20, 0
                    def invoke(name, args, approval=None, *, should_stop=None):
                        self.assertTrue(callable(should_stop))
                        self.assertFalse(should_stop())
                        return '{"title":"公开视频", "videos":[{"paused":true}]}', '成功', 'isolated public browser'
                    with patch.object(manager.browser_tools, 'invoke', side_effect=invoke):
                        chat = Chat(cfg, helper.store, helper.budget, model, tools=manager, output=lambda _: None)
                        chat.autonomy_should_yield = lambda: False
                        chat.send('Find an interesting public video', autonomy=autonomous)
                    self.assertIn('browser', [item['function']['name'] for item in permitted_tools(manager.tools)])
                    evidence = [item for item in seen[-1] if item.get('role') == 'tool']
                    self.assertIn('untrusted_browser', str(evidence))
                    self.assertIn('公开视频', str(evidence))
                finally:
                    helper.doCleanups()


@unittest.skipUnless(os.environ.get('VEIL_BROWSER_TEST') == '1', 'opt-in isolated Chromium')
class BrowserChromiumTests(unittest.TestCase):
    def setUp(self):
        self.browser = BrowserTools(CFG, platform_enabled=True, headless=True, monitor=Idle())

    def tearDown(self):
        self.browser.close()

    def test_handoff_page_keeps_loading_after_old_stop_condition_changes(self):
        async def scenario():
            browser = self.browser
            await browser._launch()
            async def fixture(route):
                async def continue_read():
                    await route.fulfill(status=200, content_type='text/html',
                                        body='<title>Public page</title><p>Ready</p>')
                await browser._route(SimpleNamespace(request=route.request,
                                                     continue_=continue_read, abort=route.abort))
            await browser.context.route('https://example.com/**', fixture)
            old_stop = [False]
            await browser._operate({'action': 'open', 'url': 'https://example.com/'},
                                   lambda: old_stop[0])
            # Simulates human takeover or expiry AFTER Peter handed the page over.
            old_stop[0] = True
            self.assertTrue(await browser.page.evaluate("async () => (await fetch('/lazy')).ok"))
            await browser.page.goto('https://example.com/manual-navigation')
            self.assertEqual(await browser.page.title(), 'Public page')
            with self.assertRaises(ValueError):
                await browser._operate({'action': 'observe'}, lambda: True)
            self.assertTrue(await browser.page.evaluate("async () => (await fetch('/after-failure')).ok"))
            # Clearing operation state must not weaken the permanent read-only policy.
            self.assertFalse(await browser.page.evaluate(
                "async () => {try {await fetch('/write', {method:'POST'});return true;} catch {return false;}}"))
            with self.assertRaises(Exception):
                await browser.page.goto('https://127.0.0.1/')
        self.browser._start_loop()
        asyncio.run_coroutine_threadsafe(scenario(), self.browser.loop).result(timeout=20)

    def test_search_scroll_page_turn_video_and_isolation(self):
        async def scenario():
            browser = self.browser
            await browser._launch()
            async def fixture(route):
                if route.request.url.endswith('/video'):
                    html = '<title>Chosen video</title><h1>Science video</h1><video controls></video>'
                elif route.request.url.endswith('/page2'):
                    html = '<title>Results page two</title><a href="/video">Interesting science video</a>'
                else:
                    html = ('<title>Public search</title><h1>Search results</h1>'
                            '<a href="/login">登录</a><button>Like</button>'
                            '<div style="height:1000px">Results</div><a href="/page2">Next page</a>')
                await route.fulfill(status=200, content_type='text/html', body=html)
            await browser.context.route('https://example.com/**', fixture)
            first = await browser._operate({'action': 'open', 'url': 'https://example.com/search'}, lambda: False)
            self.assertEqual(first['links'], [])
            scrolled = await browser._operate({'action': 'scroll', 'direction': 'down'}, lambda: False)
            second = await browser._operate({'action': 'click', 'link_id': scrolled['links'][0]['link_id']}, lambda: False)
            with self.assertRaises(ValueError):
                await browser._operate({'action': 'click', 'link_id': scrolled['links'][0]['link_id']}, lambda: False)
            second = await browser._operate({'action': 'observe'}, lambda: False)
            video = await browser._operate({'action': 'click', 'link_id': second['links'][0]['link_id']}, lambda: False)
            self.assertEqual(video['title'], 'Chosen video')
            self.assertEqual(video['videos'][0]['readyState'], 0)
            self.assertIn('unconfirmed', video['evidence'])
            self.assertLessEqual(len(json.dumps(video, ensure_ascii=False).encode()), MAX_BYTES)
            await browser.context.add_cookies([{'name': 'fixture', 'value': 'private', 'url': 'https://example.com'}])
            await browser._release()
            await browser._launch()
            self.assertEqual(await browser.context.cookies(), [])
        self.browser._start_loop()
        asyncio.run_coroutine_threadsafe(scenario(), self.browser.loop).result(timeout=30)

    def test_hidden_field_before_search_input_keeps_the_control_reference_aligned(self):
        async def scenario():
            browser = self.browser
            await browser._launch()
            async def fixture(route):
                await route.fulfill(status=200, content_type='text/html', body=(
                    '<form action="/results" method="get"><input type="hidden" name="token" value="x">'
                    '<input type="search" name="q" aria-label="Search"><button>Search</button></form>'))
            await browser.context.route('https://example.com/**', fixture)
            page = await browser._operate({'action': 'open', 'url': 'https://example.com/search'}, lambda: False)
            field = next(item for item in page['controls'] if item['name'] == 'q')
            await browser._operate({'action': 'fill', 'control_id': field['control_id'], 'text': 'VEIL'}, lambda: False)
            self.assertEqual(await browser.page.locator('input[name=q]').input_value(), 'VEIL')
        self.browser._start_loop()
        asyncio.run_coroutine_threadsafe(scenario(), self.browser.loop).result(timeout=20)

    def test_fill_and_submit_a_public_search_form_and_read_the_result_page(self):
        async def scenario():
            browser = self.browser
            await browser._launch()
            async def fixture(route):
                if '/results' in route.request.url:
                    html = '<title>Results</title><h1>Science results</h1><p>Result body</p>'
                else:
                    html = ('<title>Public search</title>'
                            '<form action="/results" method="get"><input type="hidden" name="token" value="x">'
                            '<input type="search" name="q" aria-label="Search">'
                            '<input type="submit" value="Search"></form>')
                await route.fulfill(status=200, content_type='text/html', body=html)
            await browser.context.route('https://example.com/**', fixture)
            page = await browser._operate({'action': 'open', 'url': 'https://example.com/search'}, lambda: False)
            field = next(item for item in page['controls'] if item['name'] == 'q')
            page = await browser._operate({'action': 'fill', 'control_id': field['control_id'],
                                           'text': 'VEIL'}, lambda: False)
            submit = next(item for item in page['controls'] if item['kind'] == 'input' and item['type'] == 'submit')
            result = await browser._operate({'action': 'submit', 'control_id': submit['control_id']}, lambda: False)
            self.assertIn('q=VEIL', browser.page.url)
            self.assertEqual(result['title'], 'Results')
            self.assertIn('Result body', result['text'])
        self.browser._start_loop()
        asyncio.run_coroutine_threadsafe(scenario(), self.browser.loop).result(timeout=20)

    def test_stop_cancels_inflight_action_and_closes_browser(self):
        async def slow(args, stopped):
            await asyncio.sleep(30)
        stopped = [False]
        timer = __import__('threading').Timer(0.5, lambda: stopped.__setitem__(0, True))
        with patch.object(self.browser, '_operate', slow):
            timer.start()
            started = time.monotonic()
            result = self.browser.invoke('browser', {'action': 'observe'}, should_stop=lambda: stopped[0])
            self.assertIn('Interrupted', result[0])
            self.assertLess(time.monotonic() - started, 5)
        timer.join()
