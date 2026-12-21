"""Offline account, transport and safety scenarios; no real cookies or paid API."""
from tests.file_tool_fixture import file_tool_options
from veil.chat import tool_schemas as chat_tools
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.tools.tools_agent import FilesystemTools
from veil.tools.tool_access import permitted_tools, tool_policy
from veil.integrations import xiaohongshu_tools
from veil.windows.windows_observer import observation_image_message
from veil.integrations.xiaohongshu_tools import (MAX_DAILY, PageFailure, Cooldown, Sidecar, TOOL, Transient, XiaohongshuTools,
                              account_lock, companion_env, private_folder, stop_process_tree)


class XiaohongshuTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.cfg = SimpleNamespace(id='peter', web={'enabled': True, 'xiaohongshu_readonly': True}, tools={})
        self.folder = private_folder(self.root, 'peter')
        (self.folder / 'account.json').write_text('{"user_id":"dedicated"}', encoding='utf-8')
        self.sidecar = Mock()
        self.sidecar.request.return_value = {'is_logged_in': True, 'user_id': 'dedicated', 'username': 'Peter'}
        self.now = 2_000_000_000
        self.tools = XiaohongshuTools(self.root, self.cfg, sidecar=self.sidecar, clock=lambda: self.now)

    def invoke(self, **args):
        return self.tools.invoke('xiaohongshu', args)

    def test_setup_passes_selected_role_to_private_account_binding(self):
        from veil.integrations import xiaohongshu_setup as setup

        with patch('veil.paths.PROJECT_ROOT', self.root), patch('sys.argv', ['setup', '--character', 'ghost']), (
                patch('veil.core.character_config.load_character', return_value=SimpleNamespace(
                    id='ghost', name='Ghost'))) as load, patch('builtins.input', return_value='LOGIN'), (
                patch.object(setup, 'install')), patch('sys.stdout', new_callable=io.StringIO), (
                patch.object(setup, 'login_and_bind')) as bind:
            if os.name != 'nt':
                self.skipTest('the setup entry point is Windows-only')
            setup.main()
            load.assert_called_once_with(self.root, 'ghost')
            self.assertEqual(bind.call_args.args[1], private_folder(self.root, 'ghost'))
            self.assertEqual(bind.call_args.args[2].id, 'ghost')

    def test_wrong_or_missing_account_never_reaches_feed(self):
        for status in [{'is_logged_in': False}, {'is_logged_in': True, 'user_id': 'personal'},
                       {'is_logged_in': True}]:
            self.tools.blocked = False
            self.now += 20
            self.sidecar.request.reset_mock()
            self.sidecar.request.return_value = status
            self.assertEqual(self.invoke(action='feed')[1], '出错')
            self.sidecar.request.assert_called_once_with('GET', '/api/v1/login/status', None)
            self.assertTrue(self.tools.blocked)
        self.tools.blocked = False
        self.now += 20
        (self.folder / 'account.json').unlink()
        self.sidecar.request.reset_mock()
        self.assertEqual(self.invoke(action='feed')[1], '出错')
        self.sidecar.request.assert_not_called()

    def test_schema_and_runtime_refuse_all_writes_and_custom_endpoints(self):
        self.assertEqual(tool_policy('xiaohongshu'), 'deny')
        self.assertEqual(permitted_tools([TOOL]), [])
        for args in [{'action': action} for action in ['publish', 'comment', 'message', 'follow', 'like', 'login']]+[
            {'action': 'feed', 'url': 'http://127.0.0.1/publish'},
            {'action': 'search', 'query': 'x', 'cookies': 'secret'},
            {'action': 'detail', 'note_ref': 'invented'},
        ]:
            self.assertEqual(self.invoke(**args)[1], '被拒绝')
        self.sidecar.start.assert_not_called()
        real = Sidecar(self.root, 'peter')
        for method, path in [('POST', '/api/v1/publish'), ('GET', '/mcp'), ('POST', '/api/v1/feeds/comment')]:
            with self.assertRaises(ValueError):
                real.request(method, path)

    def test_budget_persists_and_failed_calls_consume_quota(self):
        self.assertEqual(self.invoke(action='status')[1], '成功')
        self.tools = XiaohongshuTools(self.root, self.cfg, sidecar=self.sidecar, clock=lambda: self.now)
        with self.assertRaises(Cooldown):
            self.tools._reserve()
        self.assertEqual(self.sidecar.request.call_count, 1)
        self.now += 11
        (self.folder / 'read-budget.json').write_text(json.dumps({
            'day': __import__('datetime').datetime.fromtimestamp(self.now).strftime('%Y-%m-%d'),
            'count': MAX_DAILY, 'last': self.now - 20}), encoding='utf-8')
        self.assertEqual(self.invoke(action='status')[1], '被拒绝')
        self.assertEqual(self.sidecar.request.call_count, 1)

    def test_corrupted_budget_fails_closed(self):
        (self.folder / 'read-budget.json').write_text('broken', encoding='utf-8')
        self.assertEqual(self.invoke(action='status')[1], '出错')
        self.sidecar.request.assert_not_called()

    def test_sequential_reads_wait_for_cooldown_without_model_retry(self):
        tools = self.tools
        class Cancelled:
            def is_set(self): return False
            def wait(self, seconds):
                self_outer.now += seconds
                return False
        self_outer = self
        tools._read('GET', '/api/v1/login/status', None, Cancelled())
        tools._read('GET', '/api/v1/login/status', None, Cancelled())
        self.assertEqual(self.sidecar.request.call_count, 2)
        self.assertGreaterEqual(json.loads((self.folder / 'read-budget.json').read_text())['last'], 2_000_000_010)

    def test_search_to_detail_preserves_private_token_limits_comments_and_captures_cdn_images(self):
        import base64

        good = ['https://sns-webpic-qc.xhscdn.com/a!nd_dft', 'http://ci.xiaohongshu.com/b',
                'https://sns-webpic-qc.xhscdn.com/c', 'https://sns-webpic-qc.xhscdn.com/d']
        blocked = ['https://evil.example/x.jpg', 'https://xhscdn.com.evil.io/y', 'https://u@sns.xhscdn.com/z']
        token = 'PRIVATE_XSEC'
        login = {'is_logged_in': True, 'user_id': 'dedicated'}
        note = {'id': 'a' * 24, 'xsecToken': token, 'title': 'Trail notes', 'desc': 'Body',
                'noteCard': {'displayTitle': 'Trail notes', 'user': {'nickname': 'Explorer'}},
                'imageList': [{'urlDefault': url} for url in blocked + good]}
        png = b'\x89PNG\r\n\x1a\nXHS'
        uri = 'data:image/png;base64,' + base64.b64encode(png).decode('ascii')
        self.sidecar.request.side_effect = [
            login, {'feeds': [note] * 12}, login,
            {'data': {'note': note, 'comments': {'list': [{'content': 'A comment', 'userInfo': {},
                                                          'subComments': []}] * 30}}},
        ]
        with patch('veil.integrations.xiaohongshu_tools.MIN_INTERVAL', 0), \
                patch('veil.integrations.xiaohongshu_tools.fetch_images', return_value=[uri, uri]) as fetch:
            search, state, _ = self.invoke(action='search', query='trails')
            self.assertEqual(state, '成功', search)
            notes = json.loads(search.split('\n', 1)[1])['notes']
            self.assertEqual(len(notes), 6)
            ref = notes[0]['note_ref']
            result, state, _ = self.invoke(action='detail', note_ref=ref, capture=True)
        self.assertEqual(state, '成功', result)
        self.assertNotIn(token, search)
        self.assertNotIn(token, result)
        body = self.sidecar.request.call_args.args[2]
        self.assertIn(token, str(body))
        self.assertFalse(body['load_all_comments'])
        self.assertFalse(body['comment_config']['click_more_replies'])
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[0], good[:3])
        data = json.loads(result.split('\n', 1)[1])
        self.assertEqual(len(data['comments']), 10)
        self.assertNotIn('_image_urls', data)
        self.assertEqual((data['image_total'], data['images_shown']), (7, 2))
        self.assertEqual(result.image_data_uris, [uri, uri])
        self.assertEqual(result.capture_payload[0].data, png)
        self.assertEqual(result.capture_payload[0].source, f'xiaohongshu:{ref}')

    def test_image_download_accepts_only_real_images_from_cdn_hosts(self):
        class Opener:
            def __init__(self, raw): self.raw = raw
            def open(self, request, timeout=0):
                from io import BytesIO
                return BytesIO(self.raw)
        jpeg = b'\xff\xd8\xff' + b'0' * 20
        with patch('veil.integrations.xiaohongshu_tools.urllib.request.build_opener', return_value=Opener(jpeg)):
            uri = xiaohongshu_tools._download_image('https://sns.xhscdn.com/a', threading.Event())
        self.assertTrue(uri.startswith('data:image/jpeg;base64,'))
        with patch('veil.integrations.xiaohongshu_tools.urllib.request.build_opener', return_value=Opener(b'<html>')):
            self.assertIsNone(xiaohongshu_tools._download_image('https://sns.xhscdn.com/a', threading.Event()))
        self.assertIsNone(xiaohongshu_tools._download_image('https://evil.example/a', threading.Event()))
        self.assertIsNone(xiaohongshu_tools._NoRedirect().redirect_request(None, None, 302, '', {}, 'https://evil.example/'))
        self.assertFalse(xiaohongshu_tools._image_url_ok('https://sns.xhscdn.com:abc/x'))
        import http.client
        class Bad:
            def open(self, request, timeout=0): raise http.client.BadStatusLine('x')
        with patch('veil.integrations.xiaohongshu_tools.urllib.request.build_opener', return_value=Bad()):
            self.assertEqual(xiaohongshu_tools.fetch_images(['https://sns.xhscdn.com/a'], threading.Event()), [])

    def test_failed_picture_ends_the_list_so_order_stays_true(self):
        with patch('veil.integrations.xiaohongshu_tools._download_image', side_effect=['u1', None, 'u3']):
            self.assertEqual(xiaohongshu_tools.fetch_images(['a', 'b', 'c'], threading.Event()), ['u1'])

    def test_multiple_note_pictures_become_one_transient_image_message(self):
        import base64
        uri = 'data:image/jpeg;base64,' + base64.b64encode(b'\xff\xd8\xff0000').decode()
        message = observation_image_message(xiaohongshu_tools.XhsImageResult('t', [uri, uri]))
        self.assertEqual([p['type'] for p in message['content']], ['text', 'image_url', 'image_url'])
        self.assertIsNone(observation_image_message(xiaohongshu_tools.XhsImageResult('t', ['data:text/html;base64,AAAA'])))

    def test_status_and_content_fit_byte_budget(self):
        text, state, _ = self.invoke(action='status')
        self.assertEqual(state, '成功')
        self.assertIn('disabled', text)
        self.assertNotIn('dedicated"', text)
        self.assertLessEqual(len(text.encode()), 8192)
        self.cfg.tools = {'max_result_bytes': 64}
        bounded = XiaohongshuTools(self.root, self.cfg, sidecar=self.sidecar, clock=lambda: self.now)
        self.now += 20
        text, state, _ = bounded.invoke('xiaohongshu', {'action': 'status'})
        self.assertEqual(state, '成功')
        self.assertLessEqual(len(text.encode()), 64)

    def test_four_operations_per_turn_and_disabled_role(self):
        for _ in range(4):
            self.now += 20
            self.assertEqual(self.invoke(action='status')[1], '成功')
        self.now += 20
        self.assertEqual(self.invoke(action='status')[1], '被拒绝')
        self.tools.begin_request()
        self.assertEqual(self.invoke(action='status')[1], '成功')
        cfg = SimpleNamespace(id='ghost', web={}, tools={})
        ghost = XiaohongshuTools(self.root, cfg, sidecar=self.sidecar)
        self.assertFalse(ghost.tools)
        self.assertEqual(ghost.invoke('xiaohongshu', {'action': 'status'})[1], '被拒绝')

    def test_stop_cancels_inflight_read_and_blocks_retry(self):
        entered = threading.Event()
        stop = threading.Event()
        def slow(*args):
            entered.set()
            stop.wait(2)
            time.sleep(.2)
            return {'is_logged_in': True, 'user_id': 'dedicated'}
        self.sidecar.request.side_effect = slow
        def request_stop():
            entered.wait(2)
            stop.set()
        helper = threading.Thread(target=request_stop)
        helper.start()
        result = self.tools.invoke('xiaohongshu', {'action': 'status'}, should_stop=stop.is_set)
        helper.join()
        self.assertEqual(result[1], '出错')
        self.sidecar.close.assert_called()
        self.assertFalse(self.tools.blocked)
        self.assertEqual(self.sidecar.request.call_count, 1)

    def test_slow_or_unreachable_read_does_not_pause_later_reads(self):
        # Ticket 158: a timeout on Lan's PC is not a login or risk-control problem.
        self.sidecar.request.side_effect = Transient('The Xiaohongshu companion did not answer in time.')
        text, state, _ = self.invoke(action='status')
        self.assertEqual(state, '出错')
        self.assertIn('not a login or risk-control problem', text)
        self.assertFalse(self.tools.blocked)
        self.sidecar.request.side_effect = None
        self.sidecar.request.return_value = {'is_logged_in': True, 'user_id': 'dedicated', 'username': 'Peter'}
        self.now += 20
        self.assertEqual(self.invoke(action='status')[1], '成功')
        rows = [json.loads(line) for line in (self.folder / 'errors.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual([row['kind'] for row in rows], ['transient'])

    def test_whole_operation_deadline_stops_the_read_without_pausing(self):
        release = threading.Event()
        def slow(*args):
            release.wait(2)
            raise Transient('closed')
        self.sidecar.request.side_effect = slow
        self.sidecar.close.side_effect = release.set
        with patch('veil.integrations.xiaohongshu_tools.OPERATION_TIMEOUT', 0.2):
            text, state, _ = self.invoke(action='status')
        self.assertEqual(state, '出错')
        self.assertIn('too slow', text)
        self.assertFalse(self.tools.blocked)

    def test_repeated_page_failures_pause_to_protect_the_account(self):
        # Ticket 159: one slow page is fine, three in a row may be risk control.
        self.sidecar.request.side_effect = PageFailure('Xiaohongshu page did not load (SEARCH_FEEDS_FAILED).')
        for _ in range(2):
            text, _, _ = self.invoke(action='status')
            self.assertIn('not a login or risk-control problem', text)
            self.assertFalse(self.tools.blocked)
            self.now += 20
        text, _, _ = self.invoke(action='status')
        self.assertIn('cooling down', text)
        self.assertTrue(self.tools.blocked)
        self.now += 130
        self.assertFalse(self.tools.blocked)
        self.sidecar.request.side_effect = None
        self.sidecar.request.return_value = {'is_logged_in': True, 'user_id': 'dedicated', 'username': 'Peter'}
        self.assertEqual(self.invoke(action='status')[1], '成功')

    def test_local_transients_do_not_count_toward_the_pause(self):
        self.sidecar.request.side_effect = Transient('The dedicated account is busy in another login/read session.')
        for _ in range(4):
            self.invoke(action='status')
            self.now += 20
        self.assertEqual(self.tools.transient_streak, 0)
        self.assertFalse(self.tools.blocked)

    def test_success_resets_the_page_failure_count(self):
        for _ in range(2):
            self.sidecar.request.side_effect = PageFailure('slow')
            self.invoke(action='status')
            self.now += 20
            self.sidecar.request.side_effect = None
            self.sidecar.request.return_value = {'is_logged_in': True, 'user_id': 'dedicated', 'username': 'Peter'}
            self.assertEqual(self.invoke(action='status')[1], '成功')
            self.now += 20
        self.assertEqual(self.tools.transient_streak, 0)
        self.assertFalse(self.tools.blocked)

    def test_upstream_page_failure_codes_are_transient_and_others_are_labelled(self):
        import http.server
        replies = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                status, body = replies.pop(0)
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            def log_message(self, *args):
                pass
        server = self.enterContext(http.server.HTTPServer(('127.0.0.1', 0), Handler))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        real = Sidecar(self.root, 'peter')
        real.port, real.token = server.server_address[1], 'test-token'
        for code in ('STATUS_CHECK_FAILED', 'LIST_FEEDS_FAILED', 'SEARCH_FEEDS_FAILED', 'GET_FEED_DETAIL_FAILED'):
            replies.append((500, {'error': 'x', 'code': code, 'details': 'C:/Users/secret token'}))
            with self.assertRaises(PageFailure) as caught:
                real.request('GET', '/api/v1/login/status')
            self.assertIn(code, str(caught.exception))
            self.assertNotIn('secret', str(caught.exception))
        replies.append((500, {'error': 'x', 'code': ['STATUS_CHECK_FAILED']}))
        with self.assertRaises(ValueError) as caught:
            real.request('GET', '/api/v1/login/status')
        self.assertNotIsInstance(caught.exception, Transient)
        replies.append((401, {'error': 'x', 'code': 'UNAUTHORIZED', 'details': 'secret'}))
        with self.assertRaises(ValueError) as caught:
            real.request('GET', '/api/v1/login/status')
        self.assertNotIsInstance(caught.exception, Transient)
        self.assertIn('HTTP 401 UNAUTHORIZED', str(caught.exception))
        self.assertNotIn('secret', str(caught.exception))

    def local_login(self, *answers):
        from veil.integrations import xiaohongshu_setup as setup

        for dependency, replacement in (
            ('binary_path', Mock(return_value=self.root / 'fake.exe')),
            ('Sidecar', Mock(return_value=self.sidecar)),
            ('stop_process_tree', Mock()),
        ):
            self.enterContext(patch.object(setup, dependency, replacement))
        self.enterContext(patch('builtins.input', side_effect=answers))
        printed = self.enterContext(patch('builtins.print'))
        process = self.enterContext(patch.object(setup.subprocess, 'Popen'))
        process.return_value.wait.return_value = 0
        return lambda: setup.login_and_bind(self.root, self.folder, self.cfg), process, printed, setup.stop_process_tree

    def test_login_check_page_failure_keeps_only_a_valid_existing_binding(self):
        login, _, printed, _ = self.local_login('', '')
        account = self.folder / 'account.json'
        self.sidecar.request.side_effect = PageFailure('Xiaohongshu page did not load (STATUS_CHECK_FAILED).')
        login()
        self.assertIn('不是登录问题', ' '.join(str(c) for c in printed.call_args_list))
        self.assertEqual(json.loads(account.read_text())['user_id'], 'dedicated')
        account.write_text('{"user_id": ""}', encoding='utf-8')
        with self.assertRaises(ValueError):
            login()

    def test_logged_out_account_pauses_reads_with_a_clear_reason(self):
        self.sidecar.request.return_value = {'is_logged_in': False}
        text, state, _ = self.invoke(action='status')
        self.assertIn('logged out', text)
        self.assertTrue(self.tools.blocked)
        self.now += 20
        text, _, _ = self.invoke(action='status')
        self.assertIn('cooldown', text)
        self.now += 130
        self.assertFalse(self.tools.blocked)

    def test_expired_note_ref_is_rejected_without_pausing(self):
        self.tools.refs['old'] = ('a' * 24, 'token', self.now - 4000)
        text, state, _ = self.invoke(action='detail', note_ref='old')
        self.assertEqual(state, '被拒绝')
        self.assertIn('expired', text)
        self.assertFalse(self.tools.blocked)

    def test_worker_that_never_stops_pauses_and_says_so(self):
        hold = threading.Event()
        self.addCleanup(hold.set)
        self.sidecar.request.side_effect = lambda *args: hold.wait(10)
        with patch('veil.integrations.xiaohongshu_tools.OPERATION_TIMEOUT', 0.2):
            text, state, _ = self.invoke(action='status')
        self.assertEqual(state, '出错')
        self.assertIn('cooling down', text)
        self.assertTrue(self.tools.blocked)
        self.now += 130
        self.assertFalse(self.tools.blocked)

    def test_account_lock_excludes_parallel_login_and_read(self):
        with account_lock(self.folder):
            with self.assertRaises(ValueError):
                with account_lock(self.folder):
                    self.fail('second session entered')

    def test_human_relogin_keeps_account_binding_and_daily_budget(self):
        cookies, quota = self.folder / 'cookies.json', self.folder / 'read-budget.json'
        cookies.write_text('fictional cookies', encoding='utf-8')
        quota.write_text('{"count":60}', encoding='utf-8')
        login, process, _, _ = self.local_login('RELOGIN', 'dedicated')
        login()
        self.assertFalse(cookies.exists())
        self.assertEqual(json.loads((self.folder / 'account.json').read_text())['user_id'], 'dedicated')
        self.assertEqual(json.loads(quota.read_text())['count'], 60)
        process.assert_called_once()

    def test_login_timeout_uses_process_tree_cleanup(self):
        login, process, _, cleanup = self.local_login()
        process.return_value.wait.side_effect = subprocess.TimeoutExpired('fake-login', 600)
        with self.assertRaises(subprocess.TimeoutExpired):
            login()
        cleanup.assert_called_once_with(process.return_value)
        self.assertEqual(json.loads((self.folder / 'account.json').read_text())['user_id'], 'dedicated')

    def test_sidecar_closes_before_account_lock_is_released_on_success_or_error(self):
        def closing():
            with self.assertRaises(ValueError):
                with account_lock(self.folder):
                    self.fail('account lock was released before sidecar close')
        self.sidecar.close.side_effect = closing
        self.tools._operation({'action': 'status'}, threading.Event())
        self.now += 20
        self.sidecar.request.side_effect = ValueError('failed read')
        with self.assertRaises(ValueError):
            self.tools._operation({'action': 'status'}, threading.Event())
        self.assertEqual(self.sidecar.close.call_count, 2)
        with account_lock(self.folder):
            pass

    @unittest.skipUnless(os.name == 'nt', 'Windows process-tree cleanup')
    def test_real_windows_cleanup_stops_owned_child_too(self):
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        pid_file = self.root / 'owned-child.txt'
        code = ("import subprocess,sys,time; from pathlib import Path; "
                "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],"
                "creationflags=subprocess.CREATE_NO_WINDOW); "
                "Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(60)")
        parent = subprocess.Popen([sys.executable, '-c', code, str(pid_file)],
                                  creationflags=subprocess.CREATE_NO_WINDOW)
        handle = None
        try:
            deadline = time.monotonic() + 5
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue(pid_file.exists(), 'owned child did not start')
            handle = kernel.OpenProcess(0x100001, False, int(pid_file.read_text()))
            self.assertTrue(handle)
            stop_process_tree(parent)
            self.assertIsNotNone(parent.poll())
            self.assertEqual(kernel.WaitForSingleObject(handle, 5000), 0)
        finally:
            stop_process_tree(parent)
            if handle:
                if kernel.WaitForSingleObject(handle, 0) == 258:
                    kernel.TerminateProcess(handle, 1)
                kernel.CloseHandle(handle)

    def test_companion_never_inherits_model_keys_or_browser_overrides(self):
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'secret', 'GITHUB_TOKEN': 'secret',
                                    'ROD': 'url=http://personal-browser', 'HTTP_PROXY': 'secret',
                                    'AUTH_TOKEN': 'old', 'COOKIES_PATH': 'personal-cookies'}):
            env = companion_env(self.folder)
        for key in ['OPENAI_API_KEY', 'GITHUB_TOKEN', 'ROD', 'HTTP_PROXY', 'AUTH_TOKEN']:
            self.assertNotIn(key, env)
        self.assertEqual(env['COOKIES_PATH'], str(self.folder / 'cookies.json'))

    def test_private_cookie_folder_cannot_be_exposed_as_file_workspace(self):
        from veil.core.agent_types import UserError
        cfg = SimpleNamespace(id='peter', web=self.cfg.web,
                              tools={'folder': 'data/peter'}, screen_pop=None,
                              windows_interaction=None,
                              windows_observation=None)
        store = SimpleNamespace(root=self.root / 'data')
        with self.assertRaises(UserError):
            FilesystemTools(self.root, cfg, store)

    def test_unexpected_shape_and_service_error_do_not_report_success(self):
        with self.assertRaises(ValueError):
            self.tools._normalize({'data': {}}, 'detail')
        empty = {'data': {'note': {'desc': 'No comments yet'}, 'comments': {'list': None}}}
        self.assertEqual(self.tools._normalize(empty, 'detail')['comments'], [])
        empty['data']['comments']['list'] = [{'content': 'No replies', 'userInfo': {}, 'subComments': None}]
        self.assertEqual(self.tools._normalize(empty, 'detail')['comments'][0]['replies'], [])
        self.sidecar.request.side_effect = ValueError('sensitive upstream error /secret/path?token=secret')
        text, state, _ = self.invoke(action='status')
        self.assertEqual(state, '出错')
        self.assertNotIn('secret', text)
        self.assertTrue(self.tools.blocked)
        self.now += 20
        self.invoke(action='status')
        self.assertEqual(self.sidecar.request.call_count, 1)

    def test_autonomous_wake_reads_then_saves_local_draft_without_publishing(self):
        from veil.core.veil_agent import ActivityState, Budget, Character, Chat, Store
        from veil.autonomy.autonomy import AutonomyController
        from veil.server.web_agent import Hub
        store = Store(self.root / 'data')
        cfg = Character('peter', 'Test', 'Fictional persona', 20, 100,
                        {'model': 'fake', 'max_input_tokens': 30000,
                         'input_cny_per_million': Decimal('0'), 'cached_input_cny_per_million': Decimal('0'),
                         'output_cny_per_million': Decimal('0')}, 'fake',
                        tools={'enabled': True, 'max_steps': 8, 'max_result_bytes': 8192,
                               'folder': 'data/peter/workspace'}, web=self.cfg.web,
                        autonomy={'interval_minutes': 90, 'daily_max_runs': 12,
                                  'daily_budget_cny': Decimal('3'), 'min_alarm_gap_minutes': 15})
        manager = FilesystemTools(self.root, cfg, store)
        self.assertNotIn('xiaohongshu', [tool.name for tool in manager.tools])
        self.sidecar.request.side_effect = [
            {'is_logged_in': True, 'user_id': 'dedicated'},
            {'feeds': [{'id': 'a'*24, 'xsecToken': 'PRIVATE_XSEC', 'noteCard': {'displayTitle': 'Trails'}}]},
        ]
        draft = '# Local draft\nTitle: A trail idea\nBody: Original text\nImage plan: My own drawing\nNot published.'
        requests = [('mcp__xiaohongshu__xiaohongshu', {'action': 'search', 'query': 'trails'}),
                    ('write_file', {'path': 'lab/xiaohongshu-draft.md', 'content': draft}),
                    ('mcp__xiaohongshu__xiaohongshu', {'action': 'publish'})]
        seen = []
        def model(messages, **kwargs):
            index = len(seen)
            seen.append(messages)
            if index < len(requests):
                name, args = requests[index]
                call = SimpleNamespace(id=f'call-{index}', function=SimpleNamespace(
                    name=name, arguments=json.dumps(args)))
                reply = SimpleNamespace(tool_calls=[call], content=None,
                    model_dump=lambda **_: {'role': 'assistant', 'tool_calls': []})
            else:
                reply = SimpleNamespace(tool_calls=[], content='Local draft saved. Publishing is disabled.')
            return reply, 100, 20, 0
        activity = ActivityState(store.root / 'peter' / 'resident-state.json')
        activity.set(True)
        hub = Hub('Test', activity)
        chat = Chat(cfg, store, Budget(store), model, **file_tool_options(manager), output=hub.output,
                    tool_adapters={'xiaohongshu': self.tools})
        self.assertIn('mcp__xiaohongshu__xiaohongshu',
                      {row['function']['name'] for row in chat_tools.tool_schemas(chat)})
        self.assertIn('callable tools', chat_tools.current_capability_snapshot(chat))
        with patch('veil.integrations.xiaohongshu_tools.MIN_INTERVAL', 0):
            AutonomyController(chat, hub).run()
        self.assertEqual((manager.lab / 'xiaohongshu-draft.md').read_text(encoding='utf-8'), draft)
        rows = [r for r in store.read('peter/tools.jsonl') if r.get('state') != '进行中']
        self.assertEqual([r['state'] for r in rows], ['成功', '成功', '被拒绝'])
        self.assertEqual(self.sidecar.request.call_count, 2)
        self.assertNotIn('PRIVATE_XSEC', json.dumps(seen))

if __name__ == '__main__':
    unittest.main()
