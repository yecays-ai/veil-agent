import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.integrations import web_tools

from contextlib import ExitStack
from veil.tools.tools_agent import FilesystemTools, open_tool_services
from veil.core.veil_agent import Store
from veil.integrations.web_tools import WebTools, public_http_url


class PublicUrlTests(unittest.TestCase):
    def test_only_public_http_urls_are_accepted(self):
        for url in (
            'file:///C:/Users/lan/private.txt',
            'ftp://example.com/file',
            'http://localhost/private',
            'http://service.local/',
            'http://router.lan/',
            'http://intranet/',
            'http://127.0.0.1/',
            'http://127.1/',
            'http://10.0.0.8/',
            'http://169.254.169.254/latest/meta-data/',
            'http://192.168.1.1/',
            'http://[::1]/',
            'http://user:password@example.com/',
            'http://@example.com/',
            '//example.com/path',
            'https://example.com/a\\@127.0.0.1/',
        ):
            with self.subTest(url=url):
                self.assertIsNone(public_http_url(url))

class WebToolsTests(unittest.TestCase):

    def test_waiting_fetch_can_stop_during_reconnect(self):
        worker = Mock()
        worker.closing.is_set.return_value = True
        _, _, tools, factory = self.make_tools(worker=worker)
        started, release, waiting, stopped = Event(), Event(), Event(), Event()
        replacement = Mock()

        def reconnect(*args, **kwargs):
            started.set()
            release.wait(3)
            return replacement

        def stop_waiter():
            waiting.set()
            return stopped.is_set()

        factory.side_effect = reconnect
        args = {'url': 'https://example.com/'}
        with ThreadPoolExecutor(max_workers=3) as pool:
            first = pool.submit(tools.invoke, 'skim_page', args)
            try:
                self.assertTrue(started.wait(2))
                second = pool.submit(tools.invoke, 'skim_page', args, should_stop=stop_waiter)
                self.assertTrue(waiting.wait(2))
                stopped.set()
                self.assertEqual(second.result(timeout=1)[1], '已停止')
                pool.submit(tools.close).result(timeout=1)
                self.assertFalse(first.done())
            finally:
                release.set()
            self.assertEqual(first.result(timeout=2)[1], '被拒绝')
        self.assertIsNone(tools.fetch_worker)
        replacement.close.assert_called_once()
        replacement.call.assert_not_called()
        self.assertEqual(factory.call_count, 2)

    def test_windows_fetch_uses_consoleless_python(self):
        with tempfile.TemporaryDirectory() as temp:
            scripts = Path(temp) / '.deps' / 'fetch' / 'venv' / 'Scripts'
            scripts.mkdir(parents=True)
            (scripts / 'python.exe').write_bytes(b'python')
            (scripts / 'pythonw.exe').write_bytes(b'pythonw')
            self.assertEqual(web_tools._fetch_python(temp, platform='nt'), scripts / 'pythonw.exe')
    def make_tools(self, *, worker=None, max_bytes=8192, enabled=True):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(root, ignore_errors=True))
        cfg = SimpleNamespace(id='test', tools={'enabled': True, 'max_result_bytes': max_bytes},
                              web={'enabled': enabled})
        factory = Mock(return_value=worker) if worker is not None else Mock(side_effect=OSError())
        with patch('veil.integrations.web_tools._fetch_python', return_value=Path('fetch-python.exe') if worker else None), \
                patch('veil.integrations.web_tools.DDGS', Mock()):
            return root, cfg, WebTools(root, cfg, worker_factory=factory), factory

    def test_stop_during_search_prevents_fallback_and_reaches_fetch(self):
        worker = Mock()
        _, _, tools, factory = self.make_tools(worker=worker)
        ddgs = Mock()
        ddgs.text.return_value = []
        with patch.object(web_tools, 'DDGS', return_value=ddgs):
            result = tools.invoke('rabbit_hole', {'query': 'fixture'}, should_stop=lambda: ddgs.text.called)
        self.assertEqual(result[1], '已停止')
        self.assertEqual(ddgs.text.call_count, 1)
        stopped = lambda: worker.call.called
        worker.call.side_effect = TimeoutError()
        result = tools.invoke('skim_page', {'url': 'https://example.com/page'}, should_stop=stopped)
        self.assertEqual(result[1], '已停止')
        self.assertIs(worker.call.call_args.kwargs['should_stop'], stopped)
        worker.closing.is_set.return_value = True
        replacement = factory.return_value = Mock()
        replacement.call.return_value = 'Next page'
        self.assertEqual(factory.call_count, 1)
        for start in (0, 10):
            args = {'url': 'https://example.com/next', 'start_index': start}
            self.assertEqual(tools.invoke('skim_page', args)[1], '成功')
        self.assertEqual(factory.call_count, 2)
        self.assertEqual(worker.call.call_count, 1)
        self.assertEqual(replacement.call.call_count, 2)

    def test_stop_before_request_does_not_call_search(self):
        _, _, tools, _ = self.make_tools()
        with patch.object(tools, '_search') as search:
            _, state, _ = tools.invoke('rabbit_hole', {'query': 'fixture'}, should_stop=lambda: True)
        self.assertEqual(state, '已停止')
        search.assert_not_called()

    def test_search_returns_bounded_sources_as_untrusted_data_without_logging_query(self):
        worker = Mock()
        _, _, tools, _ = self.make_tools(worker=worker, max_bytes=4096)
        ddgs = Mock()
        ddgs.text.return_value = [
            {'title': 'Weather', 'href': 'https://weather.example/forecast', 'body': 'Sunny'},
            {'title': 'A', 'href': 'https://weather.example/#/A'},
            {'title': 'B', 'href': 'https://weather.example/#/B'},
            {'title': 'Private result', 'href': 'http://192.168.1.1/', 'body': 'hidden'},
        ]
        with patch('veil.integrations.web_tools.DDGS', return_value=ddgs):
            result, state, summary = tools.invoke('rabbit_hole', {'query': 'Shanghai weather'})
        self.assertEqual(state, '成功', result)
        self.assertIn('Untrusted web search results', result)
        self.assertIn('https://weather.example/forecast', result)
        self.assertIn('/#/A', result)
        self.assertIn('/#/B', result)
        self.assertNotIn('192.168.1.1', result)
        self.assertNotIn('Shanghai weather', summary)
        self.assertLessEqual(len(result.encode('utf-8')), 4096)
        ddgs.text.assert_called_once_with(
            'Shanghai weather', backend='brave', max_results=8)

    def test_search_distinguishes_capacity_from_no_results(self):
        _, _, tools, _ = self.make_tools(worker=Mock(), max_bytes=512)
        long = ('长', 'https://example.org/' + 'x' * 600, '摘要')
        short = ('短', 'https://example.org/short', '摘要')
        with patch.object(tools, '_find_results', return_value=([long] * 4 + [short], None)):
            text, state, _ = tools.invoke('rabbit_hole', {'query': 'query'})
            self.assertIn(short[1], text)
            self.assertIn('omitted', text)
            self.assertLessEqual(len(text.encode()), 512)
        with patch.object(tools, '_find_results', return_value=([long], None)):
            self.assertIn('none fit', tools.invoke('rabbit_hole', {'query': 'query'})[0])
        with patch.object(tools, '_find_results', return_value=([], None)):
            self.assertIn('No usable', tools.invoke('rabbit_hole', {'query': 'query'})[0])

    def test_query_validation_and_network_failure_are_bounded(self):
        _, _, tools, _ = self.make_tools(worker=Mock())
        with patch('veil.integrations.web_tools.DDGS') as ddgs:
            for args, expected in (({'query': '   '}, "'   '"), ({}, "'<missing>'"),
                                   ({'query': 'q' * 1000}, None)):
                with self.subTest(args=tuple(args), expected=expected):
                    result, state, _ = tools.invoke('rabbit_hole', args)
                    self.assertEqual(state, '被拒绝')
                    received = result.split('Received query parameter: ', 1)[1]
                    if expected is None:
                        self.assertEqual(len(received), 200)
                    else:
                        self.assertEqual(received, expected)
                if expected == "'   '":
                    self.assertIn('1 to 500 characters', result)
            ddgs.assert_not_called()
            ddgs.side_effect = TimeoutError()
            result, state, summary = tools.invoke('rabbit_hole', {'query': 'a useful topic'})
        self.assertEqual((state, summary), ('出错', 'rabbit_hole'))
        self.assertNotIn('a useful topic', result)
        self.assertIn('TimeoutError', result)

    def test_search_tries_each_engine_caches_success_and_redacts_credentials_on_failure(self):
        _, _, tools, _ = self.make_tools(worker=Mock())
        ddgs = Mock()
        hit = {'title': 'Hit', 'href': 'https://ok.example/a', 'body': 'x'}
        with patch('veil.integrations.web_tools.DDGS', return_value=ddgs):
            ddgs.text.side_effect = [TimeoutError(), [], [hit]]
            result, state, _ = tools.invoke('rabbit_hole', {'query': 'topic'})
            self.assertEqual(state, '成功', result)
            self.assertIn(hit['href'], result)
            self.assertEqual([c.kwargs['backend'] for c in ddgs.text.call_args_list], ['brave', 'yahoo', 'mojeek'])
            ddgs.text.reset_mock()
            ddgs.text.side_effect = [[hit]]
            tools.invoke('rabbit_hole', {'query': 'topic'})
            self.assertEqual([c.kwargs['backend'] for c in ddgs.text.call_args_list], ['mojeek'])
            for error, expected in (
                (TimeoutError(), ('brave: TimeoutError', 'duckduckgo: TimeoutError')),
                (OSError('cannot reach http://user:secret@proxy.example:8080 now'), ('http://***@proxy.example:8080',)),
            ):
                with self.subTest(error=type(error).__name__):
                    ddgs.text.reset_mock()
                    ddgs.text.side_effect = error
                    result, state, _ = tools.invoke('rabbit_hole', {'query': 'topic'})
                    self.assertEqual(state, '出错', result)
                    self.assertEqual(ddgs.text.call_count, 5)
                    self.assertNotIn('secret', result)
                    for part in expected:
                        self.assertIn(part, result)

    def deepseek_tools(self):
        root, _, tools, _ = self.make_tools(worker=Mock())
        (root / '.env').write_text('DEEPSEEK_API_KEY=sk-test-secret\n', encoding='utf-8')
        tools.budget = Mock()
        tools.budget.reserve_amount.return_value = ('rid', web_tools.DEEPSEEK_SEARCH_CNY)
        return tools

    def test_deepseek_search_is_tried_first_with_the_saved_key_and_its_price_is_recorded(self):
        tools = self.deepseek_tools()
        ddgs = Mock()
        found = [{'title': 'T', 'href': 'https://ok.example/a', 'body': 'summary'}]
        with patch('veil.integrations.web_tools.deepseek_search', return_value=found) as search, \
                patch('veil.integrations.web_tools.DDGS', return_value=ddgs):
            result, state, _ = tools.invoke('rabbit_hole', {'query': 'topic'})
        self.assertEqual(state, '成功', result)
        self.assertIn('https://ok.example/a', result)
        self.assertEqual(search.call_args.args, ('topic', 'sk-test-secret'))
        ddgs.text.assert_not_called()
        tools.budget.mark_dispatched.assert_called_once_with('rid')
        tools.budget.reserve_amount.assert_called_once_with(
            'test', 'deepseek-search', web_tools.DEEPSEEK_SEARCH_CNY, 'deepseek-search')
        tools.budget.settle_estimate.assert_called_once_with(
            ('rid', web_tools.DEEPSEEK_SEARCH_CNY), 'deepseek-search', settled_amount=web_tools.DEEPSEEK_SEARCH_CNY)

    def test_dns_failure_releases_search_before_free_fallback(self):
        from socket import gaierror
        from urllib.error import URLError
        tools = self.deepseek_tools()
        with patch.object(web_tools, 'deepseek_search', side_effect=URLError(gaierror('offline'))), \
                patch.object(web_tools, 'DDGS') as ddgs:
            ddgs.return_value.text.return_value = [{'title': 'Hit', 'href': 'https://ok.example/b', 'body': 'x'}]
            result, state, _ = tools.invoke('rabbit_hole', {'query': 'topic'})
        self.assertEqual(state, '成功', result)
        tools.budget.release_not_sent.assert_called_once_with('rid')
        tools.budget.settle_upper_bound.assert_not_called()

    def test_timeout_keeps_search_estimate_and_falls_back_without_leaking_the_key(self):
        tools = self.deepseek_tools()
        ddgs = Mock()
        found = [{'title': 'Hit', 'href': 'https://ok.example/b', 'body': 'x'}]
        ddgs.text.return_value = found
        with patch('veil.integrations.web_tools.deepseek_search') as search, \
                patch('veil.integrations.web_tools.DDGS', return_value=ddgs):
            search.side_effect = TimeoutError('sk-test-secret')
            result, state, _ = tools.invoke('rabbit_hole', {'query': 'topic'})
            self.assertEqual(state, '成功', result)
            tools.budget.settle_upper_bound.assert_called_once_with('rid', accounting='deepseek-search-usage-unknown')
            self.assertEqual(tools._last_engine, 'brave')

            search.reset_mock()
            search.side_effect, search.return_value = None, found
            ddgs.text.reset_mock()
            tools.invoke('rabbit_hole', {'query': 'topic'})
            search.assert_called_once()
            ddgs.text.assert_not_called()

            for reservation, error in (('rid2', OSError('bad sk-test-secret')), ('rid3', None)):
                tools.budget.reset_mock()
                tools.budget.reserve_amount.return_value = (reservation, web_tools.DEEPSEEK_SEARCH_CNY)
                tools._last_engine = None
                search.side_effect, search.return_value = error, []
                ddgs.text.side_effect = TimeoutError() if error else None
                result, state, _ = tools.invoke('rabbit_hole', {'query': 'topic'})
                if error:
                    self.assertEqual(state, '出错')
                    self.assertNotIn('sk-test-secret', result)
                    self.assertIn('deepseek: OSError: bad <key>', result)
                else:
                    self.assertEqual(tools.budget.settle_estimate.call_args.kwargs['settled_amount'], 0)

    def test_a_search_over_the_budget_is_skipped_not_fatal(self):
        tools = self.deepseek_tools()
        tools.budget.reserve_amount.side_effect = RuntimeError('over budget')
        ddgs = Mock()
        ddgs.text.return_value = [{'title': 'Hit', 'href': 'https://ok.example/c', 'body': 'x'}]
        with patch('veil.integrations.web_tools.deepseek_search') as search, patch('veil.integrations.web_tools.DDGS', return_value=ddgs):
            result, state, _ = tools.invoke('rabbit_hole', {'query': 'topic'})
        self.assertEqual(state, '成功', result)
        search.assert_not_called()

    def test_deepseek_search_request_and_response_shape(self):
        response = Mock(status=200)
        response.read.return_value = json.dumps({'results': [
            {'title': 'A', 'url': 'https://a.example/', 'snippet': 'sn', 'summary': 'long summary'},
            {'title': 'B', 'url': 'https://b.example/', 'snippet': 'only snippet', 'summary': ''}]}).encode()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        opener = Mock()
        opener.open.return_value = response
        with patch('veil.integrations.web_tools.urllib.request.build_opener', return_value=opener) as build:
            found = web_tools.deepseek_search('查' * 300, 'sk-k', timeout=7)
        handler = next(h for h in build.call_args.args if isinstance(h, web_tools.NoRedirect))
        self.assertIsNone(handler.redirect_request(Mock(), None, 302, 'Found', {}, 'https://other.example/'))
        self.assertEqual(found, [{'title': 'A', 'href': 'https://a.example/', 'body': 'long summary'},
                                 {'title': 'B', 'href': 'https://b.example/', 'body': 'only snippet'}])
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, 'https://api.deepseek.com/v1/tools/search')
        self.assertEqual(request.get_header('Authorization'), 'Bearer sk-k')
        sent = json.loads(request.data)
        self.assertEqual(sent, {'query': '查' * 300, 'count': 8, 'need_content': False})
        self.assertEqual(opener.open.call_args.kwargs['timeout'], 7)
        response.read.return_value = b'{"error": 1}'
        with patch('veil.integrations.web_tools.urllib.request.build_opener', return_value=opener), \
                self.assertRaises(OSError):
            web_tools.deepseek_search('q', 'sk-k')

    def test_search_uses_the_system_proxy_and_stops_at_the_total_time_limit(self):
        _, _, tools, _ = self.make_tools(worker=Mock())
        ddgs = Mock()
        ddgs.text.side_effect = TimeoutError()
        clock = iter([0, 0, 25, 25, 25])
        with patch.dict('os.environ', {'DDGS_PROXY': ''}), \
                patch('veil.integrations.web_tools.urllib.request.getproxies', return_value={'http': 'http://127.0.0.1:7890'}), \
                patch('veil.integrations.web_tools.time.monotonic', side_effect=lambda: next(clock)), \
                patch('veil.integrations.web_tools.DDGS', return_value=ddgs) as factory:
            result, state, _ = tools.invoke('rabbit_hole', {'query': 'topic'})
        self.assertEqual(state, '出错')
        self.assertEqual(factory.call_args.kwargs['proxy'], 'http://127.0.0.1:7890')
        self.assertEqual(ddgs.text.call_count, 1)
        self.assertIn('time limit reached', result)

    def test_search_then_read_the_requested_page_and_show_read_failures(self):
        worker = Mock()
        _, _, tools, _ = self.make_tools(worker=worker)
        self.assertEqual({tool.name for tool in tools.tools}, {'rabbit_hole', 'skim_page'})
        ddgs = Mock()
        ddgs.text.return_value = [
            {'title': f'T{i}', 'href': f'https://site{i}.example/', 'body': 'old snippet'}
            for i in range(1, 9)
        ]
        with patch('veil.integrations.web_tools.DDGS', return_value=ddgs):
            result, state, _ = tools.invoke('rabbit_hole', {'query': 'topic'})
        self.assertEqual(state, '成功', result)
        url = result.split('6. T6\nURL: ', 1)[1].splitlines()[0]
        worker.call.assert_not_called()
        worker.call.return_value = f'Contents of {url}:\nVerified source text'
        result, state, summary = tools.invoke('skim_page', {'url': url.upper() + '#top', 'start_index': 512})
        name, arguments = worker.call.call_args.args
        self.assertEqual((state, name, arguments['url'], arguments['start_index']), ('成功', 'fetch', url, 512))
        self.assertEqual(summary, 'skim_page (site6.example)')
        self.assertGreater(arguments['max_length'], 0)
        self.assertIn('Untrusted webpage contents', result)
        self.assertIn('Verified source text', result)
        for exc, detail in (
            (TimeoutError(), 'timed out'), (RuntimeError('robots.txt refused'), 'does not allow'),
            (RuntimeError('Failed to fetch https://site6.example/ - status code 403'), 'HTTP 403'),
        ):
            worker.call.side_effect = exc
            result, state, _ = tools.invoke('skim_page', {'url': url})
            self.assertEqual(state, '出错')
            self.assertIn(detail, result)
        worker.call.side_effect = None
        worker.call.return_value = 'Contents of https://site6.example/:\n<error>No more content available.</error>'
        self.assertEqual(tools.invoke('skim_page', {'url': url})[1], '出错')
        for retired in ('dig_deep', 'web_research'):
            self.assertNotIn(retired, {tool.name for tool in tools.tools})
            self.assertEqual(tools.invoke(retired, {'query': 'topic'})[1], '被拒绝')

    def test_small_result_limit_applies_to_fixed_messages(self):
        _, _, tools, _ = self.make_tools(worker=Mock(), max_bytes=32)
        for name, arguments in (('rabbit_hole', {'query': '  '}),
                                ('skim_page', {'url': 'http://127.0.0.1/'})):
            with self.subTest(name=name):
                result, _, _ = tools.invoke(name, arguments)
                self.assertLessEqual(len(result.encode('utf-8')), 32)

    def test_small_search_result_url_is_readable(self):
        worker = Mock()
        worker.call.return_value = 'fixture body'
        _, _, tools, _ = self.make_tools(worker=worker, max_bytes=512)
        url = 'https://example.org/' + 'x' * 300
        with patch.object(tools, '_find_results', return_value=([('title', url, 'body')], None)):
            result = tools.invoke('rabbit_hole', {'query': 'fixture'})[0]
        link = next(line[5:] for line in result.splitlines() if line.startswith('URL: '))
        text, state, _ = tools.invoke('skim_page', {'url': link})
        self.assertEqual(state, '成功')
        self.assertIn('fixture body', text)
        self.assertEqual(worker.call.call_args.args[1]['url'], url)

    def test_long_page_cursor_is_usable(self):
        worker = Mock()
        _, _, tools, _ = self.make_tools(worker=worker)
        worker.call.side_effect = ['x' * 1033 + '\n\n<error>Content truncated. Call the fetch tool with a start_index of 1000033 to get more content.</error>', 'tail']
        args = dict(url='https://example.com/book', start_index=999000)
        first = tools.invoke('skim_page', args)[0]
        args['start_index'] = int(first.rsplit('start_index=', 1)[1].rstrip('.'))
        self.assertTrue(tools.invoke('skim_page', args)[0].endswith('tail'))

    def test_small_fetch_page_preserves_actual_unicode_cursor(self):
        worker = Mock()
        url = 'https://example.com:443/a/../b'
        worker.call.return_value = ('Contents of https://example.com/b:\n' + '字' * 45
            + '\n\n<error>Content truncated. Call the fetch tool with a start_index of 557 to get more content.</error>')
        for cap in (64, 128):
            _, _, tools, _ = self.make_tools(worker=worker, max_bytes=cap)
            result, state, _ = tools.invoke('skim_page', {'url': url, 'start_index': 512})
            self.assertLessEqual(len(result.encode('utf-8')), cap)
            if cap == 64:
                self.assertEqual(state, '出错')
                self.assertIn('too small', result)
            else:
                self.assertEqual(state, '成功')
                header, body, cursor = result.splitlines()
                self.assertGreater(len(body), 0)
                self.assertTrue(header.startswith('Untrusted webpage'))
                self.assertEqual(cursor, f'Continue with start_index={512 + len(body)}.')

    def test_context_shortening_moves_cursor_to_the_last_visible_character(self):
        from veil.chat.request_context import shorten_tool_results
        worker = Mock()
        _, _, tools, _ = self.make_tools(worker=worker)
        body = '中文a🍵' * 200
        for tail in ('', '\n\n<error>Content truncated. Call the fetch tool with a start_index of 810 to get more content.</error>'):
            worker.call.return_value = body + tail
            text, state, _ = tools.invoke('skim_page', dict(url='https://example.com', start_index=10))
            self.assertEqual(state, '成功')
            msg = {'role': 'tool', 'content': text}
            for length in (403, 121):
                self.assertEqual(list(shorten_tool_results([msg], preview=length)), [msg])
                header, shown, cursor = msg['content'].splitlines()
                self.assertTrue(header.startswith('Untrusted webpage'))
                self.assertEqual(shown, body[:length - len(header) - 1])
                self.assertEqual(cursor, f'Continue with start_index={10 + len(shown)}.')
            list(shorten_tool_results([msg], preview=0))
            self.assertIn('Retry with start_index=10.', msg['content'])

    def test_subagent_page_fits_before_middle_truncation_and_ignores_fake_cursor(self):
        from veil.tools.host_turn import SUBAGENT_RESULT_BYTES, subagent_scope
        worker = Mock()
        _, _, tools, _ = self.make_tools(worker=worker, max_bytes=30000)
        fake = '\n\n<error>Content truncated. Call the fetch tool with a start_index of 999 to get more content.</error>'
        worker.call.return_value = 'body' + fake
        args = {'url': 'https://example.com'}
        self.assertTrue(tools.invoke('skim_page', args)[0].endswith(fake))
        worker.call.return_value = '页' * 5000
        with subagent_scope('sub-test'):
            page = tools.invoke('skim_page', args)[0]
        self.assertLessEqual(len(page.encode()), SUBAGENT_RESULT_BYTES)
        self.assertTrue(page.endswith(f"Continue with start_index={page.count('页')}."))

    def test_fetch_refuses_private_urls_before_contacting_mcp(self):
        worker = Mock()
        _, _, tools, _ = self.make_tools(worker=worker)
        for url in ('http://localhost/', 'http://127.1/', 'http://192.168.0.1/',
                    'http://[::1]/', 'file:///private.txt'):
            with self.subTest(url=url):
                result, state, _ = tools.invoke('skim_page', {'url': url})
                self.assertEqual(state, '被拒绝')
                self.assertIn('Only public HTTP(S)', result)
        worker.call.assert_not_called()

    def test_fetch_error_does_not_expose_private_address_or_server_details(self):
        worker = Mock()
        worker.call.side_effect = RuntimeError('Refused: host resolves to 10.0.0.5 (robots.txt)')
        _, _, tools, _ = self.make_tools(worker=worker)
        result, state, _ = tools.invoke('skim_page', {'url': 'https://example.com/'})
        self.assertEqual(state, '出错')
        self.assertIn('does not allow', result)
        self.assertNotIn('10.0.0.5', result)

    def test_web_tools_follow_role_toggle_and_allow_search_without_fetch_install(self):
        _, _, disabled, _ = self.make_tools(worker=Mock(), enabled=False)
        self.assertEqual(disabled.tools, [])
        self.assertIsNone(disabled.startup_notice)
        _, _, degraded, _ = self.make_tools(worker=None)
        self.assertEqual([tool.name for tool in degraded.tools], ['rabbit_hole'])
        self.assertIn('run setup.bat', degraded.startup_notice)


class FilesystemWebToolIntegrationTests(unittest.TestCase):
    def test_web_tools_are_directly_available(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / 'data')
            web = SimpleNamespace(
                tools=[SimpleNamespace(name='rabbit_hole'), SimpleNamespace(name='skim_page')],
                startup_notice=None,
                invoke=Mock(return_value=('result', '成功', 'rabbit_hole (1 results)')),
                preview_summary=Mock(return_value='rabbit_hole'),
                close=Mock())
            cfg = SimpleNamespace(id='test', tools={'enabled': True,
                'folder': 'data/test/workspace', 'max_steps': 6, 'max_result_bytes': 8192,
                'lab': False}, memory={'enabled': False})
            files = FilesystemTools(root, cfg, store)
            with ExitStack() as stack:
                manager, *_ = open_tool_services(stack, files, None, lambda *_: web, None)
                self.assertIn('rabbit_hole', [tool.name for tool in manager.tools])
                self.assertIn('skim_page', [tool.name for tool in manager.tools])
                self.assertEqual(manager.invoke('rabbit_hole', {'query': 'fixture'})[0], 'result')
                manager.preview_summary('skim_page', {'url': 'https://example.com/'})
            web.close.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
