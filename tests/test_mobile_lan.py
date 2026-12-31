import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase, skipUnless
from unittest.mock import patch

from veil.phone_activity import query_history
from veil.server.mobile_gateway import create_server


KEY = 'demo-' * 5
LOCAL_KEY = 'local-' * 5
GATEWAY_KEY = 'gateway-' * 5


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
    model_status = 200
    def do_GET(self):
        self.reply()

    def do_POST(self):
        self.reply()

    def reply(self):
        raw = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        assert self.headers.get('X-Token') == LOCAL_KEY
        assert self.headers.get('X-Veil-Gateway') == (
            GATEWAY_KEY if self.path in ('/api/send', '/api/composing') else None)
        self.server.calls.append((self.command, self.path, json.loads(raw) if raw else None))
        if self.path.startswith('/media/'):
            content, mime = b'<p>Example attachment</p>', 'application/octet-stream'
        else:
            value = {'items': ['m1']} if self.path == '/api/message/action' else {'ok': True}
            if self.path.startswith('/api/events?'):
                value = {'events': [], 'started_at': 1, 'ready': True, 'busy': False}
            if self.path == '/api/peter-page':
                if raw:
                    self.server.persona = json.loads(raw)['text']
                value = {'persona': {'text': self.server.persona}}
            elif self.path == '/api/events' or self.path in ('/api/models', '/api/models/use'):
                value = {'models': {
                    'request_options': {'peter': {'temperature': 0.7,
                        'extra_body': {'seed': 7}, 'extra_headers': {'X-Private': 'local'}}},
                    'presets': {'desktop': {'extra_body': {'seed': 9}}},
                }}
            elif self.path == '/api/health':
                value = {'role_id': 'fixture', 'character_name': 'Fixture', 'ready': True}
            elif self.path == '/api/mcp':
                value = {'enabled': True, 'revision': 7, 'services': [
                    {'id': 'fixture', 'enabled': True, 'permission': 'ask',
                     'status': 'connected', 'tools': ['fixture_tool'], 'trusted_reads': {'fixture_tool': 'a' * 40},
                     'command': 'fixture_program', 'args': ['private_fixture'], 'cwd': None}
                ]}
                if self.server.observer:
                    value['services'].append({'managed': 'nowhere', 'status': 'connected',
                                              'observer_url': self.server.observer})
            content, mime = json.dumps(value).encode(), 'application/json'
        self.send_response(self.model_status if self.path in ('/api/models', '/api/models/use') else 200)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_):
        pass


class MobileLanTest(TestCase):
    @contextmanager
    def phone(self, folder, observer=None, *, https_request=False, **options):
        desktop = ThreadingHTTPServer(('127.0.0.1', 0), FakeDesktop)
        desktop.calls = []
        desktop.observer = observer
        desktop.persona = "Existing desktop persona"
        with serve(desktop) as port:
            (Path(folder) / 'web_service.json').write_text(
                json.dumps({'port': port, 'token': LOCAL_KEY, 'gateway_token': GATEWAY_KEY, 'role_id': 'fixture'}), encoding='utf8')
            gateway = create_server('127.0.0.1', 0, '127.0.0.0/24', folder, KEY, 'fixture', **options)
            if https_request:
                gateway.scheme = 'https'  # Exercise HTTPS-only routing; this fixture uses loopback HTTP.
            with serve(gateway) as phone:
                yield phone, desktop.calls

    def request(self, port, path, data=None, *, key=KEY):
        headers = {'X-Token': key} if key else {}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        connection = HTTPConnection('127.0.0.1', port, timeout=4)
        try:
            connection.request('POST' if data is not None else 'GET', path,
                               data if isinstance(data, bytes) else json.dumps(data) if data is not None else None, headers)
            with connection.getresponse() as response:
                return response.status, response.headers, response.read()
        finally:
            connection.close()

    def test_current_phone_pairing_does_not_follow_a_different_desktop_character(self):
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            endpoint_path = Path(folder) / 'web_service.json'
            endpoint = json.loads(endpoint_path.read_text(encoding='utf-8'))
            admin = '/api/mobile/activity'
            key = json.loads(self.request(port, admin, {'action': 'pair'})[2])['key']
            self.assertEqual(self.request(port, '/api/mobile/report', {'event': '记录 天气 虚构样本'}, key=key)[0], 200)
            self.assertIn('虚构样本', query_history(Path(folder) / 'fixture', {'topic': '天气'})[0])
            self.assertEqual(self.request(port, '/api/health')[0], 200)
            calls.clear()
            endpoint_path.write_text(json.dumps({**endpoint, 'role_id': 'other'}), encoding='utf-8')
            for route in ('/api/health', '/api/life', '/api/events'):
                status, _, raw = self.request(port, route)
                self.assertEqual(status, 409)
                self.assertIn('重启正确角色', json.loads(raw)['error'])
            self.assertEqual(calls, [])
            self.assertIn('虚构样本', query_history(Path(folder) / 'fixture', {'topic': '天气'})[0])
            self.assertEqual(query_history(Path(folder) / 'other', {'topic': '天气'})[1], '被拒绝')
            # A page bound to the previous role cannot mutate the current role even if the same URL is reused.
            endpoint_path.write_text(json.dumps(endpoint), encoding='utf-8')
            conn = HTTPConnection('127.0.0.1', port, timeout=4)
            try:
                conn.request('POST', '/api/life', json.dumps({'kind': 'note', 'title': 'stale fixture note'}),
                             {'X-Token': KEY, 'X-Veil-Role': 'other', 'Content-Type': 'application/json'})
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 409)
                    response.read()
            finally:
                conn.close()
            self.assertEqual(calls, [])
            self.assertEqual(self.request(port, '/media/fixture.png?t=' + KEY + '&role=other')[0], 409)
            # A pre-upgrade browser must refresh rather than send unbound requests.
            for method, route, body in [('GET', '/api/life', None), ('POST', '/api/life', '{}'),
                                        ('GET', '/media/fixture.png?t=' + KEY, None)]:
                conn = HTTPConnection('127.0.0.1', port, timeout=4)
                try:
                    conn.request(method, route, body, {'X-Token': KEY, 'Sec-Fetch-Mode': 'cors'})
                    with conn.getresponse() as response:
                        self.assertEqual(response.status, 409)
                        response.read()
                finally:
                    conn.close()
            self.assertEqual(calls, [])
            # Same-role restart keeps the existing paired data and restores forwarding.
            endpoint_path.write_text(json.dumps(endpoint), encoding='utf-8')
            self.assertEqual(self.request(port, '/api/life')[0], 200)
            # An index from an old service has no role and must wait for a restart.
            endpoint.pop('role_id')
            endpoint_path.write_text(json.dumps(endpoint), encoding='utf-8')
            calls.clear()
            self.assertEqual(self.request(port, '/api/life')[0], 503)
            self.assertEqual(calls, [])

    def test_invalid_health_json_does_not_blame_the_activity_limit_or_echo_values(self):
        with TemporaryDirectory() as folder, self.phone(folder) as (port, _):
            key = json.loads(self.request(port, '/api/mobile/activity', {'action': 'pair'})[2])['key']
            malformed = b'{"metrics":{"metric":"heart","value":{"min":,"max":113}}}'
            status, _, body = self.request(port, '/api/mobile/report', malformed, key=key)
            self.assertEqual(status, 400)
            error = json.loads(body)['error']
            self.assertIn('JSON', error)
            self.assertNotIn('113', error)
            self.assertNotIn('128', error)

    def test_shortcuts_observations_are_scoped_and_revocable(self):
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            admin, report = '/api/mobile/activity', '/api/mobile/report'
            root = Path(folder) / 'fixture'
            key = json.loads(self.request(port, admin, {'action': 'pair'})[2])['key']
            for supplied, reason in [(None, '没有收到'), (key[:20], '43'), ('x' * 43, '不匹配')]:
                code, _, response = self.request(port, report, {'event': '已锁定'}, key=supplied)
                self.assertEqual(code, 403)
                self.assertIn(reason, json.loads(response)['error'])
            with patch('veil.phone_activity.atomic_write_bytes', side_effect=PermissionError):
                self.assertEqual(self.request(port, report, {'event': '已锁定'}, key=key)[0], 500)
            self.assertEqual(self.request(port, admin, key=key)[0], 403)
            self.assertEqual(self.request(port, '/api/send', {'text': 'test'}, key=key)[0], 403)
            now = datetime.now(timezone.utc)
            lines = [f'{(now - timedelta(seconds=90)).isoformat()}|打开 相册', f'{now.isoformat()}|离开 相册']
            for event in ['电量 101', '位置 92,12', '不支持', '打开 相册\n电量 -1',
                          '打开 相册\n电量 35 true unknown',
                          f'{(now - timedelta(days=2)).isoformat()}|前台 相册']:
                self.assertEqual(self.request(port, report, {'event': event}, key=key)[0], 400)
            self.assertFalse(json.loads(self.request(port, admin)[2])['rows'])
            for _ in range(2):
                status, _, body = self.request(port, report, {'event': '\n'.join(lines)}, key=key)
                self.assertEqual((status, json.loads(body)), (200, {'ok': True}))
            self.assertIn('90 秒', query_history(root, {})[0])
            self.assertEqual(query_history(root.parent / 'other', {})[1], '被拒绝')
            refreshed = json.loads(self.request(port, admin)[2])
            self.assertEqual(refreshed['key'], key)
            self.assertEqual(len(refreshed['rows']), 1)  # One interval, even after replaying the batch.
            events = '前台 相册\n专注开启 工作\n电量 33\n已锁定\n开始充电\n蓝牙连接 耳机\n到达 家\n连上WiFi 家\n位置 31.2,121.3'
            self.assertEqual(self.request(port, report, {'event': events}, key=key)[0], 200)
            self.assertIn('31.200000', query_history(root, {})[0])
            self.assertNotIn("90 秒", query_history(root, {})[0])
            yesterday = (now - timedelta(days=1)).isoformat()
            self.assertEqual(self.request(port, report, {'event': yesterday + '|记录 灵感 青色小船'}, key=key)[0], 200)
            recent = query_history(root, {'topic': '灵感'})[0]
            self.assertIn('青色小船', recent)
            self.assertNotIn('最近7个自然日', recent)
            custom = '记录 天气 晴 18°C | 微风\n记录 睡眠 7小时'
            self.assertEqual(self.request(port, report, {'event': custom}, key=key)[0], 200)
            result = query_history(root, {'topic': '天气'})[0]
            self.assertIn('晴 18°C', result)
            self.assertNotIn('7小时', result)
            self.assertEqual(query_history(root, {'topic': '天气', 'view': 'stats'})[1], '被拒绝')
            self.assertEqual(self.request(port, report, {'event': '记录 天气'}, key=key)[0], 400)
            self.assertEqual(self.request(port, report, {'event': '记录 天气 ' + 'x'*241}, key=key)[0], 400)
            self.assertTrue(any(row['title'] == '天气' and row['detail'] == '晴 18°C | 微风'
                                for row in json.loads(self.request(port, admin)[2])['rows']))
            self.assertEqual(self.request(port, admin, {'action': 'clear'})[0], 200)
            self.assertFalse(json.loads(self.request(port, admin)[2])['rows'])
            self.assertEqual(self.request(port, admin, {'action': 'disable'})[0], 200)
            self.assertEqual(self.request(port, report, {'event': '已锁定'}, key=key)[0], 403)
            self.assertEqual(calls, [])

    def test_daily_phone_rankings_and_completed_pwa_intervals(self):
        now = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls), patch(
                'veil.phone_activity.time', **{'time.return_value': now.timestamp()}):
            root = Path(folder) / 'fixture'
            admin, report = '/api/mobile/activity', '/api/mobile/report'
            def post(body, key=KEY):
                status, _, raw = self.request(port, admin, body, key=key)
                return status, json.loads(raw)
            self.assertIsNone(post({'action': 'stats'})[1]['stats'])
            key = post({'action': 'pair'})[1]['key']
            def at(seconds):
                return (now - timedelta(seconds=seconds)).timestamp()
            def send(*events):
                text = '\n'.join(f'{(now-timedelta(seconds=seconds)).isoformat()}|{item}' for seconds, item in events)
                self.assertEqual(self.request(port, report, {'event': text}, key=key)[0], 200)
            send((900, '打开 地图'), (600, '离开 地图'), (500, '打开 邮件'), (490, '离开 邮件'),
                 (480, '打开 邮件'), (460, '离开 邮件'), (450, '打开 未结束'))
            def view(seconds, mode, session='sample-session'):
                return {'action': 'pwa_view', 'view': mode, 'session': session, 'at': at(seconds)}
            self.assertEqual(post(view(400, 'app'), key=key)[0], 403)
            for body in (view(200, 'hidden'), view(380, 'app'), view(320, 'chat'), view(20, 'chat', 'new-session')):
                self.assertEqual(post(body)[0], 200)
            stats = post({'action': 'stats'})[1]['stats']
            self.assertEqual(stats['longest'], {'name': '地图', 'opens': 1, 'seconds': 300})
            self.assertEqual(stats['most_opened'], {'name': 'VEIL', 'opens': 2, 'seconds': 180})
            self.assertEqual((stats['veil_seconds'], stats['chat_seconds']), (180, 120))
            self.assertIsNone(next(row['seconds'] for row in stats['apps'] if row['name'] == '未结束'))
            self.assertIn('"chat_seconds": 120', query_history(root, {'view':'stats'})[0])
            send((580, '打开 VEIL'), (550, '离开 VEIL'), (350, '打开 VEIL'), (320, '离开 VEIL'))
            stats = post({'action': 'stats'})[1]['stats']
            self.assertEqual(next(row for row in stats['apps'] if row['name'] == 'VEIL'),
                             {'name': 'VEIL', 'opens': 2, 'seconds': 210})
            refreshed_key = post({'action': 'pair'})[1]['key']
            self.assertNotEqual(refreshed_key, key)
            self.assertEqual(post({'action': 'stats'})[1]['stats'], stats)
            self.assertEqual(self.request(port, report, {'event': '已锁定'}, key=key)[0], 403)
            self.assertEqual(calls, [])
            self.assertEqual(post({'action':'clear'})[0], 200)
            self.assertEqual(post({'action':'stats'})[1]['stats']['veil_seconds'], 0)
            self.assertEqual(post({'action':'disable'})[0], 200)
            self.assertFalse(post(view(1, 'hidden'))[1]['ok'])
            self.assertIsNone(post({'action':'stats'})[1]['stats'])

    def test_phone_reports_refresh_independent_view_without_chat_activity(self):
        import test_web as web

        f = web.WebTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        chat = f.hub.chat = web.Chat(f.cfg, f.store, web.Budget(f.store), f.model)
        f.hub.ready = True
        fixture = create_server('127.0.0.1', 0, '127.0.0.0/24', f.store.root, KEY, chat.cfg.id)
        with serve(fixture) as port:
            admin, report = '/api/mobile/activity', '/api/mobile/report'
            key = json.loads(self.request(port, admin, {'action': 'pair'})[2])['key']
            before = f.call('/api/events?compact=1')[1]
            for event in ('打开 邮件\n电量 30 true true', '打开 地图\n电量 80 false true',
                          '打开 浏览器\n电量 81 false false', '打开 备忘录\n电量 82'):
                self.assertEqual(self.request(port, report, {'event': event}, key=key)[0], 200)
            after = f.call('/api/events?compact=1')[1]
            self.assertNotEqual(before['footprint_revision'], after['footprint_revision'])
            self.assertEqual(before['events'], after['events'])
            rows = json.loads(self.request(port, admin)[2])['rows']
            self.assertEqual(len(rows), 4)
            self.assertIn('🔋 30% ⚡ 正在充电', next(row['detail'] for row in rows if row['title'] == '邮件'))
            self.assertIn('🔋 80% 🔌 已接入电源', next(row['detail'] for row in rows if row['title'] == '地图'))
            self.assertEqual(next(row['detail'] for row in rows if row['title'] == '浏览器'), '🔋 81% · 未收到离开记录')
            self.assertEqual(next(row['detail'] for row in rows if row['title'] == '备忘录'), '🔋 82% · 未收到离开记录')
            history = query_history(chat.store.root / chat.cfg.id, {})[0]
            self.assertIn('🔋 82%', history)
            self.assertNotIn('邮件', history)
            self.assertIn('下一页 offset=3', history)
            self.assertEqual(chat.user_notices.claim_wake(), ('', ()))
            f.model.assert_not_called()
            self.assertEqual(self.request(port, admin, {'action': 'clear'})[0], 200)
            cleared = f.call('/api/events?compact=1')[1]
            self.assertNotEqual(after['footprint_revision'], cleared['footprint_revision'])
            self.assertEqual(before['events'], cleared['events'])
            self.assertFalse(json.loads(self.request(port, admin)[2])['rows'])

    def test_wifi_lock_switch_reconnect_and_revocation(self):
        import time
        from contextlib import asynccontextmanager

        states = [False, False, True, True, TimeoutError(), False, True, False]
        device_id = 'fixture-iphone'
        class Phone:
            paired = True
            udid = device_id

            async def get_value(self, *, key):
                if key != 'PasswordProtected':
                    raise AssertionError(key)
                state = states.pop(0) if states else False
                if isinstance(state, Exception):
                    raise state
                return state

        @asynccontextmanager
        async def opened():
            yield Phone()

        connections = []
        async def connect(*, host=None, target=None):
            connections.append((host, target))
            return opened()

        with TemporaryDirectory() as folder, patch('veil.server.iphone_lock.connect', connect), \
                patch('veil.server.iphone_lock.POLL_SECONDS', .03), patch('veil.server.iphone_lock.RETRY_SECONDS', .05):
            admin = '/api/mobile/activity'
            root = Path(folder) / 'fixture'
            with self.phone(folder) as (port, calls):
                def settings(action, **options):
                    status, _, body = self.request(port, admin, {'action':action, **options})
                    self.assertEqual(status, 200)
                    self.assertNotIn(device_id, body.decode())
                    return json.loads(body)

                key = settings('pair')['key']
                self.assertFalse(connections)
                self.assertEqual(self.request(port, admin, {'action':'wifi_on'}, key=key)[0], 403)
                self.assertTrue(settings('wifi_on')['wifi'])
                deadline = time.monotonic() + 4
                while len(settings('list')['rows']) < 5 and time.monotonic() < deadline:
                    time.sleep(.03)
                self.assertEqual([i['title'] for i in reversed(settings('list')['rows'])], [
                    '手机未锁定', '手机已锁定', '手机未锁定', '手机已锁定', '手机已解锁'])
                self.assertEqual(connections, [('127.0.0.1', None), (None, device_id), (None, device_id)])
                self.assertFalse(calls)
            with self.phone(folder) as (port, _):
                self.assertTrue(settings('list')['wifi'])
                self.assertEqual(len(connections), 4)
                settings('metrics_settings', paused=True)
                states.extend([True] * 10)
                time.sleep(.12)
                self.assertEqual(len(states), 10)
                settings('metrics_settings', paused=False)
                deadline = time.monotonic() + 3
                while settings('list')['rows'][0]['title'] != '手机已锁定' and time.monotonic() < deadline:
                    time.sleep(.03)
                self.assertEqual(settings('list')['rows'][0]['title'], '手机已锁定')
                self.assertFalse(settings('wifi_off')['wifi'])
                status, _, body = self.request(port, admin, {'action':'wifi_status'})
                self.assertEqual((status, json.loads(body)), (200, '已关闭'))
                self.assertEqual(settings('list')['wifi_status'], '已关闭')
                self.assertEqual(settings('list')['key'], key)
                self.assertEqual(self.request(port, '/api/mobile/report', {'event':'打开 相册'}, key=key)[0], 200)
                self.assertEqual(settings('list')['rows'][0]['title'], '相册')
                settings('disable')
                self.assertFalse(settings('list')['rows'])

    def test_multiline_health_snapshot_is_one_private_queryable_record(self):
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            root = Path(folder) / 'fixture'
            admin, report = '/api/mobile/activity', '/api/mobile/report'
            key = json.loads(self.request(port, admin, {'action': 'pair'})[2])['key']
            samples = '\n'.join(f'fictional interval {i}: Core' for i in range(29))
            snapshot = '快照 睡眠\n' + samples
            self.assertEqual(self.request(port, report, {'event': snapshot}, key='wrong')[0], 403)
            self.assertEqual(self.request(port, report, {'event': snapshot}, key=key)[0], 200)
            self.assertEqual(self.request(port, report, {'event': snapshot}, key=key)[0], 200)
            self.assertEqual(self.request(port, report, {'event': '快照 步数 100'}, key=key)[0], 200)
            rows = json.loads(self.request(port, admin)[2])['rows']
            self.assertEqual(len(rows), 2)
            self.assertNotIn('fictional interval', str(rows))
            self.assertNotIn('fictional interval', query_history(root, {})[0])
            index = query_history(root, {'topic': '睡眠'})[0]
            self.assertIn('按日期展开详情', index)
            self.assertNotIn('fictional interval', index)
            details = query_history(root, {'topic': '睡眠', 'day': 'today'})[0]
            self.assertIn('fictional interval 0: Core', details)
            self.assertIn('fictional interval 28: Core', details)
            self.assertNotIn('步数', details)
            self.assertIn('100', query_history(root, {'topic': '步数', 'day': 'today'})[0])
            self.assertEqual(self.request(port, report, {'event': '快照 睡眠 ' + 'x'*4097}, key=key)[0], 400)
            self.assertEqual(self.request(port, report, {'event': '快照 睡眠 updated'}, key=key)[0], 200)
            self.assertIn('updated', query_history(root, {'topic': '睡眠', 'day': 'today'})[0])
            self.assertNotIn('fictional interval', query_history(root, {'topic': '睡眠', 'day': 'today'})[0])
            self.assertEqual(len(json.loads(self.request(port, admin)[2])['rows']), 2)
            self.assertEqual(calls, [])
            self.assertEqual(self.request(port, admin, {'action': 'clear'})[0], 200)
            self.assertNotIn('updated', query_history(root, {'topic': '睡眠', 'day': 'today'})[0])

    def test_health_snapshot_date_index_only_expands_selected_day(self):
        now = datetime(2026, 6, 12, 12)
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            root = Path(folder) / 'fixture'
            admin, report = '/api/mobile/activity', '/api/mobile/report'
            with patch('veil.phone_activity.time', **{'time.return_value': now.timestamp()}):
                key = json.loads(self.request(port, admin, {'action': 'pair'})[2])['key']
            for days in range(8, -1, -1):
                when = now - timedelta(days=days)
                with patch('veil.phone_activity.time', **{'time.return_value': when.timestamp()}):
                    result = self.request(port, report, {'event': '快照 健康\n'
                        f'今日步数：{days + 100}\n'
                        '虚构测试阶段\n2026年6月1日 01:00→2026年6月1日 02:00 Core\n'
                        '2026年6月1日 02:00→2026年6月1日 02:15 Awake'}, key=key)
                    self.assertEqual(result[0], 200)
                    self.assertEqual(self.request(port, report, {'event': '前台 测试'}, key=key)[0], 200)
            with patch('veil.phone_activity.time', **{'time.return_value': now.timestamp()}):
                index = query_history(root, {'topic': '健康'})[0]
                self.assertIn('2026-06-06', index)
                self.assertIn('2026-06-12', index)
                self.assertNotIn('2026-06-05', index)
                self.assertIn('已记录睡眠 1 小时', index)
                self.assertNotIn('虚构测试阶段', index)
                self.assertNotIn('01:00→', index)
                detail = query_history(root, {'topic': '健康', 'day': '2026-06-08'})[0]
                self.assertIn('虚构测试阶段', detail)
                self.assertIn('104', detail)
                self.assertNotIn('100', detail)
                self.assertNotIn('虚构测试阶段', query_history(root, {})[0])
                rows = json.loads(self.request(port, admin)[2])
                self.assertEqual(len(rows['yesterday']), 2)
                self.assertEqual(len(rows['rows']), 2)
                self.assertEqual(calls, [])

    def test_health_batch_keeps_each_topic_independently_queryable(self):
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            root = Path(folder) / 'fixture'
            admin, report = '/api/mobile/activity', '/api/mobile/report'
            key = json.loads(self.request(port, admin, {'action': 'pair'})[2])['key']
            payload = ('快照 睡眠\n睡眠心率：57–88 次/分\n虚构睡眠段\n'
                       '快照 心率\n最近心率：72 次/分，测量时间 08:15\n'
                       '快照 步数\n今日步数：1234')
            self.assertEqual(self.request(port, report, {'event': payload}, key=key)[0], 200)
            self.assertEqual(len(json.loads(self.request(port, admin)[2])['rows']), 3)
            sleep = query_history(root, {'topic': '睡眠'})[0]
            self.assertIn('睡眠心率：57–88', sleep)
            self.assertNotIn('虚构睡眠段', sleep)
            self.assertNotIn('1234', sleep)
            self.assertIn('虚构睡眠段', query_history(root, {'topic': '睡眠', 'day': 'today'})[0])
            heart = query_history(root, {'topic': '心率'})[0]
            self.assertIn('最近心率：72', heart)
            self.assertNotIn('57–88', heart)
            self.assertIn('1234', query_history(root, {'topic': '步数'})[0])
            self.assertNotIn('1234', query_history(root, {})[0])
            self.assertEqual(calls, [])

    def test_sleep_heart_range_excludes_awake_and_discards_raw_samples(self):
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            root = Path(folder) / 'fixture'
            admin, report = '/api/mobile/activity', '/api/mobile/report'
            key = json.loads(self.request(port, admin, {'action': 'pair'})[2])['key']
            stages = ('快照 睡眠\n2026年6月1日 01:00→2026年6月1日 02:00 Core\n'
                      '2026年6月1日 02:00→2026年6月1日 02:15 Awake\n'
                      '2026年6月1日 02:15→2026年6月1日 03:00 Deep\n睡眠心率样本\n')
            samples = ('2026年6月1日 01:10|61\n2026年6月1日 02:05|123\n'
                       '2026年6月1日 02:23|79\n2026年6月1日 03:10|150')
            self.assertEqual(self.request(port, report, {'event': stages + samples}, key=key)[0], 200)
            index = query_history(root, {'topic': '睡眠'})[0]
            self.assertIn('睡眠心率：61–79 次/分', index)
            raw = (root / 'phone-activity.json').read_text(encoding='utf-8')
            self.assertNotIn('|123', raw)
            self.assertNotIn('|61', raw)
            self.assertNotIn('睡眠心率样本', raw)
            self.assertEqual(self.request(port, report, {'event': stages}, key=key)[0], 200)
            self.assertIn('暂无可匹配的样本', query_history(root, {'topic': '睡眠'})[0])
            self.assertNotIn('61–79', query_history(root, {'topic': '睡眠'})[0])
            self.assertEqual(calls, [])

    def test_shortcuts_lock_samples_are_not_app_exits(self):
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            root = Path(folder) / 'fixture'
            key = json.loads(self.request(port, '/api/mobile/activity', {'action': 'pair'})[2])['key']

            def send(event, **extra):
                return self.request(port, '/api/mobile/report', dict(event=event, **extra), key=key)[0]

            self.assertEqual(send('打开 相册', locked=False), 200)
            self.assertEqual(send('离开 前台'), 200)
            self.assertEqual(send('锁屏 否'), 200)
            self.assertNotIn('已解锁', query_history(root, {'limit': 20})[0])
            self.assertEqual(send('锁屏 True'), 200)
            self.assertEqual(send(True), 200)
            self.assertEqual(send('锁屏 未知'), 400)
            self.assertEqual(send('打开 地图', locked='0'), 200)
            self.assertEqual(send('锁屏 false'), 200)
            rows = json.loads(self.request(port, '/api/mobile/activity')[2])['rows']
            self.assertEqual([row['title'] for row in reversed(rows) if row['kind'] == '锁屏采样'],
                             ['手机未锁定', '手机已锁定', '手机已解锁'])
            self.assertIn('打开 地图', query_history(root, {'limit': 20})[0])
            self.assertIn('手机已解锁', query_history(root, {})[0])
            self.assertEqual(calls, [])

    def test_foreground_exit_before_and_after_a_new_launch(self):
        from veil.phone_activity import activity

        with TemporaryDirectory() as folder:
            root = Path(folder)
            key = activity(root, 'pair', device='fixture')['key']
            now = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
            with patch('veil.phone_activity.time', **{'time.return_value':now.timestamp()}):
                events = [(60, '打开 相册'), (40, '打开 地图'), (39.99, '离开 前台'),
                          (20, '离开 前台'), (19.99, '打开 邮件'), (6, '离开 前台'), (1, '离开 前台')]
                report = '\n'.join(f'{(now-timedelta(seconds=sec)).isoformat()}|{item}' for sec, item in events)
                activity(root, 'report', device='fixture', key=key, report=report)
                for name, duration in (('相册', '20 秒'), ('地图', '20 秒'), ('邮件', '13 秒')):
                    self.assertIn('按前台切换估算 ' + duration, query_history(root, {'app': name})[0])
                self.assertIn('离开 前台', query_history(root, {'limit': 20})[0])
                self.assertIn('按前台切换估算 20 秒', query_history(root, {'app':'地图'})[0])

    def test_phone_days_switches_backfill_and_recovery(self):
        now = datetime(2026, 12, 27, 12)
        admin, report = '/api/mobile/activity', '/api/mobile/report'
        with TemporaryDirectory() as folder, self.phone(folder) as (port, _), patch(
                'veil.phone_activity.time', **{'time.return_value': now.timestamp()}):
            root = Path(folder) / 'fixture'

            def manage(action):
                status, _, raw = self.request(port, admin, {'action': action})
                self.assertEqual(status, 200)
                return json.loads(raw)

            def event(seconds, text):
                return (now - timedelta(seconds=seconds)).astimezone().isoformat() + '|' + text

            def send(*rows):
                self.assertEqual(self.request(port, report, {'event': '\n'.join(rows)}, key=key)[0], 200)

            key = manage('pair')['key']
            send(event(50000, '打开 昨天专属'), event(46800, '打开 相册'))
            self.assertIn('昨日 23:00:00 打开 相册（未收到离开记录）', query_history(root, {})[0])
            self.assertEqual([row['title'] for row in manage('list')['rows']], ['相册'])
            self.assertNotIn('相册', query_history(root, {'app': '地图'})[0])
            send(event(32401, '打开 地图'), event(32400, '离开 相册'), event(32341, '离开 地图'))
            today = query_history(root, {})[0]
            self.assertNotIn('昨天专属', today)
            self.assertIn('昨日 23:00:00–03:00:00', today)
            self.assertIn('4 小时', today)
            self.assertEqual([row['title'] for row in manage('list')['rows']], ['地图', '相册'])
            self.assertIn('60 秒', today)
            self.assertIn('次日 03:00:00 离开', query_history(root, {'day':'yesterday', 'app':'相册'})[0])
            send(*(event(200-i, f'前台 应用{i}') for i in range(128)))
            send(event(300, '打开 补传相册'))
            self.assertIn('补传相册', query_history(root, {'app': '补传相册'})[0])
            self.assertIn('下一页 offset=3', query_history(root, {})[0])
            self.assertIn('应用121', query_history(root, {'offset': 6, 'limit': 1})[0])
            self.assertNotIn('补传相册', query_history(root, {})[0])
            self.assertEqual(len(manage('list')['rows']), 131)
            self.assertNotEqual(manage('pair')['key'], key)
            self.assertEqual(self.request(port, report, {'event':'开始充电'}, key=key)[0], 403)
            path = root / 'phone-activity.json'
            path.write_text('{', encoding='utf8')
            self.assertTrue(manage('list')['damaged'])
            self.assertFalse(manage('list')['rows'])
            self.assertEqual(manage('clear')['rows'], [])
            self.assertFalse(path.exists())
            key = manage('pair')['key']
            send('打开 邮件', '离开 邮件', '打开 邮件')
            self.assertIn('未收到离开记录', query_history(root, {})[0])
            path.write_text('{', encoding='utf8')
            manage('disable')
            self.assertEqual(manage('clear')['rows'], [])
            self.assertFalse(path.exists())

    @skipUnless(os.environ.get('VEIL_REQUIRE_CHAT_UI') == '1', 'requires a local browser')
    def test_phone_pairing_survives_page_reload(self):
        from playwright.sync_api import sync_playwright
        with TemporaryDirectory() as folder, self.phone(folder) as (port, _), sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None)
            page = browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
            page.goto(f'http://127.0.0.1:{port}/mobile/?t={KEY}')
            page.get_by_role('button', name='切换到第 2 页').click()
            page.locator('[data-app-id="footprints"]').first.click()
            with page.expect_response(lambda response: response.url.endswith('/api/mobile/activity')
                    and (response.request.post_data_json or {}).get('view') == 'app') as paired_view:
                page.get_by_text('配对快捷指令', exact=True).click()
            self.assertTrue(paired_view.value.json()['ok'])
            page.get_by_text('复制配对码', exact=True).wait_for()
            page.reload()
            page.get_by_text('连接', exact=True).click()
            page.get_by_text('复制配对码', exact=True).wait_for()
            page.get_by_text('配对与清除记录', exact=True).click()
            page.once('dialog', lambda dialog: dialog.accept())
            with page.expect_response(lambda response: response.url.endswith('/api/mobile/activity')
                    and (response.request.post_data_json or {}).get('action') == 'clear') as cleared:
                page.get_by_text('清空记录', exact=True).click()
            self.assertEqual(cleared.value.status, 200)
            page.get_by_text('复制配对码', exact=True).wait_for()
            page.get_by_role('button', name='测试连接（上报当前页）').click()
            page.get_by_text('已收到前台记录', exact=True).wait_for()
            page.get_by_text('时间线', exact=True).click()
            page.get_by_text('前台', exact=True).wait_for()
            browser.close()

    @skipUnless(os.environ.get('VEIL_REQUIRE_CHAT_UI') == '1', 'requires a local browser')
    def test_daily_duo_widget_uses_real_phone_stats_and_existing_picker(self):
        import re

        from playwright.sync_api import expect, sync_playwright
        with TemporaryDirectory() as folder, self.phone(folder) as (port, _), sync_playwright() as pw:
            admin, report = '/api/mobile/activity', '/api/mobile/report'
            key = json.loads(self.request(port, admin, {'action':'pair'})[2])['key']
            now = datetime.now().astimezone()
            event = f'{(now-timedelta(minutes=3)).isoformat()}|打开 地图\n{now.isoformat()}|离开 地图'
            self.assertEqual(self.request(port, report, {'event':event}, key=key)[0], 200)
            browser = pw.chromium.launch(executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None)
            page = browser.new_page(viewport={'width':430, 'height':932}, is_mobile=True, has_touch=True)
            page.set_default_timeout(6000)
            page.route('**/api/events?*', lambda route: route.fulfill(json={
                'events': [], 'started_at': 1, 'ready': True, 'busy': False,
                'activity_stats': {'runs': 4, 'calls': 7, 'most': {'name':'peek_screen','count':3},
                                   'least': {'name':'my_log','count':1}},
                'footprint_revision': 'fixture'}))
            page.goto(f'http://127.0.0.1:{port}/mobile/?t={KEY}')
            tile = page.locator('[data-app-id="activity"]').first
            box = tile.bounding_box()
            self.assertIsNotNone(box)
            page.mouse.move(box['x'] + box['width']/2, box['y'] + box['height']/2)
            page.mouse.down()
            page.wait_for_timeout(450)
            page.mouse.up()
            page.get_by_role('button', name='小组件与风格').click()
            page.get_by_role('button', name=re.compile('双人今日统计')).click()
            page.get_by_role('button', name='完成', exact=True).click()
            expect(page.get_by_text('今日双人足迹')).to_be_in_viewport(ratio=1)
            expect(page.get_by_text(re.compile('最久 · 地图'))).to_be_visible()
            expect(page.get_by_text('最常用 · peek_screen 3次')).to_be_visible()
            expect(page.get_by_text('最少用 · my_log 1次')).to_be_visible()
            page.set_viewport_size({'width': 375, 'height': 667})
            card = page.get_by_text('今日双人足迹').locator('xpath=../..')
            last = card.get_by_text(re.compile('^聊天 '))
            bounds, item = card.bounding_box(), last.bounding_box()
            self.assertLessEqual(item['y'] + item['height'], bounds['y'] + bounds['height'])
            page.set_viewport_size({'width': 430, 'height': 932})
            capture = os.environ.get('VEIL_DUO_WIDGET_CAPTURE')
            if capture:
                page.screenshot(path=capture)
            # Frontend lifecycle records PWA foreground through the real paired route.
            with page.expect_response(lambda response: response.url.endswith('/api/mobile/activity')
                    and (response.request.post_data_json or {}).get('view') == 'chat') as observed:
                page.goto(f'http://127.0.0.1:{port}/mobile/?view=chat&t={KEY}')
            self.assertEqual(observed.value.status, 200)
            data = json.loads((Path(folder)/'fixture'/'phone-activity.json').read_text(encoding='utf-8'))
            self.assertIn('app', [row[1] for row in data['pwa']])
            self.assertIn('chat', [row[1] for row in data['pwa']])
            browser.close()

    def test_phone_background_migration_is_read_only_and_role_bound(self):
        from base64 import b64encode
        from io import BytesIO
        from PIL import Image

        with TemporaryDirectory() as folder, self.phone(folder) as (port, _):
            route = '/api/mobile/background'
            self.assertEqual(self.request(port, route, key=None)[0], 403)
            conn = HTTPConnection('127.0.0.1', port, timeout=4)
            try:
                conn.request('GET', route, headers={'X-Token': KEY, 'X-Veil-Role': 'other'})
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 409)
                    response.read()
            finally:
                conn.close()
            self.assertEqual(json.loads(self.request(port, route)[2]), {'dataUrl': None})
            raw = BytesIO()
            Image.new('RGB', (8, 8), 'blue').save(raw, 'JPEG')
            path = Path(folder) / 'fixture' / 'mobile-chat-background.jpg'
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(raw.getvalue())
            self.assertEqual(json.loads(self.request(port, route)[2]),
                             {'dataUrl': 'data:image/jpeg;base64,' + b64encode(raw.getvalue()).decode()})
            self.assertEqual(self.request(port, route, {'clear': True})[0], 404)
            self.assertEqual(path.read_bytes(), raw.getvalue())

    def test_phone_install_and_push_share_notification_icon_without_changing_chat_avatar(self):
        with (TemporaryDirectory() as folder,
              patch('veil.server.mobile_assets.UI_DIST', Path(folder) / 'dist'),
              self.phone(folder) as (port, _)):
            dist = Path(folder) / 'dist'
            dist.mkdir()
            (dist / 'phone.html').write_text('<head><link rel="apple-touch-icon" href="../../assets/pep.png"></head>',
                                           encoding='utf-8')
            status, _, page = self.request(port, '/mobile/?t=' + KEY)
            self.assertEqual(status, 200)
            asset = '/mobile/assets/notification-icon'
            self.assertIn(('rel="apple-touch-icon" href="' + asset + '"').encode(), page)
            status, _, worker = self.request(port, '/mobile/mobile-push-sw.js')
            self.assertEqual(status, 200)
            self.assertIn(("icon: '" + asset + "'").encode(), worker)
            status, headers, default = self.request(port, asset, key=None)
            self.assertEqual((status, headers['Content-Type']), (200, 'image/png'))
            self.assertNotEqual(self.request(port, '/mobile/assets/pep.png')[2], default)
            with serve(create_server('127.0.0.1', 0, '127.0.0.0/24', folder, KEY, 'peter')) as legacy:
                self.assertEqual(self.request(legacy, asset, key=None)[2], self.request(port, '/mobile/assets/pep.png')[2])
            from base64 import b64encode
            from io import BytesIO
            import re
            from PIL import Image

            upload = '/api/mobile/notification-icon'
            version = None
            for color in ['red', 'blue']:
                jpeg = BytesIO()
                Image.new('RGB', (8, 8), color).save(jpeg, 'JPEG')
                data = {'data': b64encode(jpeg.getvalue()).decode()}
                self.assertEqual(self.request(port, upload, data, key=None)[0], 403)
                self.assertEqual(self.request(port, upload, data)[0], 200)
                status, _, updated = self.request(port, '/mobile/?t=' + KEY)
                self.assertEqual(status, 200)
                link = re.search(rb'rel="apple-touch-icon" href="([^"]+)"', updated)[1].decode()
                self.assertTrue(link.startswith(asset + '?v='))
                self.assertNotEqual(link, version)
                version = link
                status, headers, icon = self.request(port, link, key=None)
                self.assertEqual((status, headers['Content-Type'], icon),
                                 (200, 'image/jpeg', jpeg.getvalue()))
            garbage = {'data': b64encode(bytes.fromhex('ffd8ffe0ffd9')).decode()}
            self.assertEqual(self.request(port, upload, garbage)[0], 400)
            self.assertEqual(self.request(port, asset, key=None)[2], jpeg.getvalue())
            self.assertNotEqual(self.request(port, '/mobile/assets/pep.png')[2], default)

    def test_phone_accepts_video_sized_media_body(self):
        body = {'mime': 'video/mp4', 'name': 'clip.mp4', 'data': 'A' * (9 * 1024 * 1024)}
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            status, _, _ = self.request(port, '/api/media', body)
            self.assertEqual(status, 200)
            self.assertEqual(calls[-1][1], '/api/media')
            self.assertGreater(len(calls[-1][2]['data']), 8 * 1024 * 1024)

    def test_web_push_uses_paired_gateway_and_existing_notification_events(self):
        import base64
        from types import SimpleNamespace

        from veil.autonomy import phone_push
        from veil.core.agent_types import SavedBubble
        from veil.core.veil_agent import ActivityState
        from veil.server.web_agent import Hub

        def b64(raw):
            return base64.urlsafe_b64encode(raw).decode().rstrip('=')

        subscription = {'endpoint': 'https://web.push.apple.com/fixture',
                        'keys': {'p256dh': b64(b'\x04' + b'a' * 64), 'auth': b64(b'b' * 16)}}
        with TemporaryDirectory() as folder, self.phone(folder, https_request=True) as (port, calls):
            endpoint = '/api/mobile/push'
            self.assertEqual(self.request(port, endpoint, key=None)[0], 403)
            self.assertEqual(self.request(port, '/mobile/mobile-push-sw.js', key=None)[0], 200)
            code, _, data = self.request(port, endpoint)
            self.assertEqual(code, 200)
            self.assertFalse(json.loads(data)['subscribed'])
            self.assertNotIn(b'PRIVATE KEY', data)
            self.assertEqual(self.request(port, endpoint, {'subscription': {**subscription,
                'endpoint': 'https://example.test/fixture'}})[0], 400)
            self.assertEqual(self.request(port, endpoint, {'subscription': subscription})[0], 200)
            with patch.object(phone_push, '_send_web', return_value=201) as send:
                cfg = SimpleNamespace(id='fixture', name='Companion', root=folder)
                store = SimpleNamespace(root=Path(folder))
                hub = Hub('Companion', ActivityState(store.root / 'fixture/activity.json'))
                hub.chat = SimpleNamespace(cfg=cfg, store=store)
                with patch.object(phone_push, 'Thread') as worker:
                    def thread(**args):
                        return SimpleNamespace(start=lambda: args['target'](*args['args'], **args.get('kwargs', {})))
                    worker.side_effect = thread
                    hub.output(SavedBubble('Companion', {'content': 'private first bubble', 'message_id': 'one'}))
                    hub.output(SavedBubble('Companion', {'content': 'private second bubble', 'message_id': 'two'}))
                    phone_push.notify(cfg, 'approval', store=store, approval='a' * 12)
                    phone_push.notify(cfg, 'danmaku', store=store)
                self.assertEqual([c.args[1] for c in send.call_args_list],
                                 ['chat', 'chat', 'approval', 'danmaku'])
                self.assertEqual(send.call_args_list[2].args[3], 'a' * 12)
                self.assertEqual([e['kind'] for e in hub.events], ['assistant', 'assistant'])
                self.assertFalse(calls)
            self.assertEqual(self.request(port, endpoint, {'subscription': None})[0], 200)
            self.assertEqual(self.request(port, endpoint, {'test': True})[0], 400)

    def test_mobile_requires_built_shared_ui_and_rejects_old_assets(self):
        with (TemporaryDirectory() as folder,
              patch('veil.server.mobile_assets.UI_DIST', Path(folder) / 'unbuilt'),
              self.phone(folder) as (port, calls)):
            self.assertEqual(self.request(port, '/mobile/', key=None)[0], 403)
            status, _, body = self.request(port, f'/mobile/?t={KEY}')
            self.assertEqual(status, 503)
            self.assertIn(b'setup-desktop.bat', body)
            for name in ('chat.html', 'chat-composer.js', 'mobile-bridge.js', 'mobile.css', 'main.cjs'):
                self.assertEqual(self.request(port, '/mobile/' + name, key=None)[0], 404)
            self.assertEqual(self.request(port, '/mobile/mobile-push-sw.js', key=None)[0], 200)
            self.assertEqual(calls, [])

    def test_new_mobile_ui_uses_authenticated_shared_build(self):
        with TemporaryDirectory() as folder:
            dist = Path(folder) / 'dist'
            assets = dist / 'assets'
            assets.mkdir(parents=True)
            (dist / 'phone.html').write_text(
                '<head><link rel="apple-touch-icon" href="../../assets/pep.png">'
                '<meta http-equiv="Content-Security-Policy" content="connect-src \'none\'">'
                '<link rel="preconnect" href="https://fonts.gstatic.com">'
                '<script type="module" src="./assets/index-12345678.js"></script>'
                '<link rel="stylesheet" href="./assets/index-12345678.css"></head><div id="root"></div>',
                encoding='utf-8')
            (assets / 'index-12345678.js').write_text('export const value=1;', encoding='utf-8')
            (assets / 'index-12345678.css').write_text('body{color:black}', encoding='utf-8')
            (assets / 'index-12345678.js.map').write_text('private source map', encoding='utf-8')
            (assets / 'private.json').write_text('private config', encoding='utf-8')
            with patch('veil.server.mobile_assets.UI_DIST', dist), self.phone(folder) as (port, calls):
                for entry in ('/mobile', '/mobile/'):
                    self.assertEqual(self.request(port, entry, key=None)[0], 403)
                    self.assertEqual(self.request(port, entry + '?t=wrong')[0], 403)
                    status, headers, body = self.request(port, entry + '?t=' + KEY)
                    self.assertEqual(status, 200)
                    self.assertIn(b'id="root"', body)
                    self.assertIn(b'src="/mobile/ui/dist/assets/index-12345678.js"', body)
                    self.assertIn(b'href="/mobile/ui/dist/assets/index-12345678.css"', body)
                    self.assertIn(b'href="/mobile/assets/notification-icon"', body)
                    self.assertNotIn(b'fonts.gstatic.com', body)
                    self.assertNotIn(b"connect-src 'none'", body)
                    self.assertIn("connect-src 'self'", headers['Content-Security-Policy'])
                    self.assertIn("script-src 'self'", headers['Content-Security-Policy'])
                    self.assertEqual(headers['Referrer-Policy'], 'no-referrer')
                    self.assertEqual(headers['Cache-Control'], 'no-store')
                # The workstation MIME registry must not decide browser module types (nosniff).
                with patch('starlette.responses.guess_type', return_value=('application/octet-stream', None)):
                    for ext, mime in [('js', 'text/javascript'), ('css', 'text/css')]:
                        status, headers, _ = self.request(port, '/mobile/ui/dist/assets/index-12345678.' + ext, key=None)
                        self.assertEqual(status, 200)
                        self.assertTrue(headers['Content-Type'].startswith(mime))
                        self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
                    bookroot = Path(folder) / 'repo' / 'desktop' / 'bookkeeping' / 'dist'
                    (bookroot / 'assets').mkdir(parents=True)
                    with patch('veil.server.mobile_assets.ROOT', Path(folder) / 'repo'):
                        for name, mime in [('index.html', 'text/html'), ('assets/chunk.js', 'text/javascript'), ('assets/style.css', 'text/css'), ('assets/card.jpg', 'image/jpeg')]:
                            (bookroot / name).write_bytes(b'fixture')
                            status, headers, _ = self.request(port, '/mobile/bookkeeping/dist/' + name, key=None)
                            self.assertEqual(status, 200)
                            self.assertTrue(headers['Content-Type'].startswith(mime))
                            self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
                        (bookroot / 'assets' / 'private.json').write_text('{}')
                        self.assertEqual(self.request(port, '/mobile/bookkeeping/dist/assets/private.json', key=None)[0], 404)
                for path in ('/mobile/ui/dist/index.html', '/mobile/ui/dist/assets/index-12345678.js.map',
                             '/mobile/ui/dist/assets/private.json', '/mobile/ui/dist/assets/../index.html',
                             '/mobile/ui/dist/assets/%2e%2e/index.html', '/mobile/ui/src/App.tsx',
                             '/mobile/ui/dist/assets/missing.js'):
                    self.assertEqual(self.request(port, path, key=None)[0], 404)
                self.assertEqual(self.request(port, '/api/health', key=None)[0], 403)
                self.assertEqual(self.request(port, '/api/exit', {})[0], 404)
                self.assertEqual(self.request(port, '/api/health')[0], 200)
                self.assertEqual(calls, [('GET', '/api/health', None)])

    def test_shared_chat_actions_and_life_forward_without_a_second_backend(self):
        examples = {
            '/api/send': {'text': 'Fixture', 'request_id': 'one'},
            '/api/composing': {'composing': True, 'activity': True, 'client_id': 'phone', 'seq': 1},
            '/api/message/action': {'action': 'create_transfer', 'card': {
                'amount': '5', 'note': 'fixture', 'client_id': 'client-demo'}},
            '/api/models/use': {'role': 'autonomy', 'model': 'mock'},
            '/api/request-reply': {},
            '/api/life': {'action': 'fixture'},
            '/api/pending-approvals': {'id': 'fixture', 'decision': 'deny'},
            '/api/approve': {'id': 1, 'answer': 'n'},
            '/api/voice': {'mime': 'audio/ogg', 'data': 'test'},
            '/api/voice/retry': {'media_id': 'fixture'},
            '/api/stickers': {'action': 'fixture'},
            '/api/stickers/upload': {'pack': 'fixture', 'data': 'test'},
        }
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            for path, data in examples.items():
                with self.subTest(path=path):
                    self.assertEqual(self.request(port, path, data)[0], 200)
                    self.assertEqual(calls[-1], ('POST', path, data))
            for model in ('mock', ''):
                selection = {'role': 'translation', 'model': model}
                self.assertEqual(self.request(port, '/api/models/use', selection)[0], 200)
                self.assertEqual(calls[-1], ('POST', '/api/models/use', selection))
            translation = {'text': 'Good morning.', 'revision': 'a' * 64}
            self.assertEqual(self.request(port, '/api/chat/translate', translation)[0], 200)
            self.assertEqual(calls[-1], ('POST', '/api/chat/translate', translation))
            self.assertEqual(self.request(port, '/api/life')[0], 200)
            window = '/api/life?month=2026-12&selected=2026-11-03'
            self.assertEqual(self.request(port, window)[0], 200)
            self.assertEqual(calls[-1][1], window)
            self.assertEqual(self.request(port, '/api/life?month=2026-13')[0], 400)
            self.assertEqual(self.request(port, '/api/life?month=2026-01&extra=x')[0], 400)

    def test_phone_pages_work_with_same_persona_and_no_host_control(self):
        reads = ('/api/peter-page?view=cognition', '/api/instructions', '/api/diagnostics/overview',
                 '/api/brain/overview', '/api/brain/recall-turns?page=1',
                 '/api/brain/health', '/api/budget/summary',
                 '/api/memory/library?q=fixture', '/api/memory/events', '/api/memory/event?id=one',
                 '/api/memory/read?id=m1&offset=0')
        writes = {
            '/api/instructions': {'id': 'fixture', 'text': 'edited'},
            '/api/memory/lock': {'id': 'm1', 'locked': True},
            '/api/activity': {'enabled': True}, '/api/glance': {'enabled': False},
            '/api/quiet-hours': {'enabled': True}, '/api/brain/health/scan': {},
            '/api/models': {'limits': {'daily_cny': '2', 'monthly_cny': '20'}},
        }
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            for path in reads:
                with self.subTest(path=path):
                    self.assertEqual(self.request(port, path)[0], 200)
                    self.assertEqual(calls[-1], ('GET', path, None))
            for path, body in writes.items():
                with self.subTest(path=path):
                    self.assertEqual(self.request(port, path, body)[0], 200)
                    self.assertEqual(calls[-1], ('POST', path, body))
            advanced = {'request_parameters': {'role': 'peter', 'values': {'temperature': 0.4}}}
            status, _, body = self.request(port, '/api/models', advanced)
            self.assertEqual(status, 200)
            self.assertEqual(calls[-1], ('POST', '/api/models', advanced))
            self.assertEqual(json.loads(body)['models'], {
                'request_options': {'peter': {'temperature': 0.7, 'extra_body': {'seed': 7}, 'extra_headers': {'X-Private': 'local'}}},
                'presets': {'desktop': {'extra_body': {'seed': 9}}},
            })
            _, _, events = self.request(port, '/api/events')
            self.assertEqual(json.loads(events)['models'], json.loads(body)['models'])
            with patch.object(FakeDesktop, 'model_status', 409):
                selection = {'role': 'autonomy', 'model': 'mock'}
                for path, payload in (('/api/models', advanced), ('/api/models/use', selection)):
                    with self.subTest(conflict=path):
                        status, _, conflict = self.request(port, path, payload)
                        self.assertEqual(status, 409)
                        self.assertEqual(json.loads(conflict)['models'], json.loads(body)['models'])
            backups = {'fallback': {'id': 'builtin:backup', 'enabled': True}}
            self.assertEqual(self.request(port, '/api/models', backups)[0], 200)
            self.assertEqual(calls[-1], ('POST', '/api/models', backups))
            self.assertEqual(self.request(port, '/api/models', backups, key=None)[0], 403)
            # Phone can also manage endpoints, models, and fetch model lists from relay endpoints
            self.assertEqual(self.request(port, '/api/models', {'endpoints': []})[0], 200)
            self.assertEqual(calls[-1], ('POST', '/api/models', {'endpoints': []}))
            self.assertEqual(self.request(port, '/api/models/fetch', {'endpoint_id': 'e1'})[0], 200)
            self.assertEqual(calls[-1], ('POST', '/api/models/fetch', {'endpoint_id': 'e1'}))
            path = '/api/peter-page'
            self.assertEqual(self.request(port, path, key=None)[0], 403)
            self.assertEqual(json.loads(self.request(port, path)[2])['persona']['text'],
                             'Existing desktop persona')
            self.assertEqual(self.request(port, path, {'action': 'save_persona', 'text': 'Phone edit'})[0], 200)
            self.assertEqual(json.loads(self.request(port, path)[2])['persona']['text'], 'Phone edit')
            count = len(calls)
            self.assertEqual(self.request(port, path, {'action': 'migrate_learned', 'apply': True})[0], 400)
            for path in ('/api/exit', '/api/windows-apps', '/api/diagnostics/handoff', '/api/diagnostics/verify-tool'):
                self.assertEqual(self.request(port, path, {})[0], 404)
            self.assertEqual(len(calls), count)

    def test_phone_can_switch_installed_mcp_without_reading_or_sending_commands(self):
        path = '/api/mcp'
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            status, _, raw = self.request(port, path)
            self.assertEqual(status, 200)
            row = json.loads(raw)['services'][0]
            self.assertEqual(row['tools'], ['fixture_tool'])
            self.assertNotIn(b'private_fixture', raw)
            self.assertNotIn('command', row)
            self.assertNotIn('trusted_reads', row)
            switch = {'id': 'fixture', 'enabled': False, 'permission': 'ask'}
            payload = {'enabled': True, 'revision': 7, 'services': [switch]}
            self.assertEqual(self.request(port, path, payload)[0], 200)
            forwarded = calls[-1][2]['services'][0]
            self.assertEqual(forwarded['args'], ['private_fixture'])
            self.assertEqual(forwarded['trusted_reads'], {'fixture_tool': 'a' * 40})
            self.assertFalse(forwarded['enabled'])
            self.assertEqual(self.request(port, path, {**payload, 'revision': 6})[0], 409)
            for row in ({**switch, 'command': 'not_an_installed_program'},
                        {**switch, 'permission': 'direct'}, {**switch, 'direct_grant': True},
                        {**switch, 'trusted_reads': {'fixture_tool': 'b' * 40}},
                        {**switch, 'id': 'new'}):
                self.assertEqual(self.request(port, path, {**payload, 'services': [row]})[0], 400)
                self.assertEqual(calls[-1][0], 'GET')

    def test_phone_nowhere_reads_existing_observer_without_forwarding_credentials(self):
        calls = []

        class Observer(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append((self.path, self.headers.get('X-Token')))
                result = {'pos': [35, 139]} if self.path == '/state' else [{'text': 'Hello'}]
                body = json.dumps(result).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        with TemporaryDirectory() as folder, serve(ThreadingHTTPServer(('127.0.0.1', 0), Observer)) as observer:
            with self.phone(folder, f'http://127.0.0.1:{observer}') as (port, _):
                path = '/api/mobile/nowhere'
                self.assertEqual(self.request(port, path, key=None)[0], 403)
                self.assertEqual(self.request(port, path + '?path=/message')[0], 400)
                self.assertEqual(self.request(port, path, {})[0], 404)
                self.assertEqual(calls, [])
                status, _, raw = self.request(port, path)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(raw), {'state': {'pos': [35, 139]}, 'postcards': [{'text': 'Hello'}]})
                self.assertEqual(calls, [('/state', None), ('/postcards', None)])

    def test_paired_phone_routes_over_real_tls(self):
        import ssl
        from datetime import datetime, timedelta, timezone
        from http.client import HTTPSConnection

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        private = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                .public_key(private.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(minutes=5))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName('localhost')]), critical=False)
                .sign(private, hashes.SHA256()))
        with TemporaryDirectory() as folder:
            certificate, key = Path(folder) / 'cert.pem', Path(folder) / 'key.pem'
            certificate.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
            key.write_bytes(private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()))
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(certificate, key)
            # Keep the gateway's host check intact, while trusting only this fixture certificate.
            peer = ssl.create_default_context(cafile=str(certificate))
            with self.phone(folder, tls=tls) as (port, calls):
                conn = HTTPSConnection('localhost', port, context=peer, timeout=5)
                self.addCleanup(conn.close)
                for headers, status in (({}, 403), ({'X-Token': KEY}, 200)):
                    conn.request('GET', '/api/health', headers={'Host': f'127.0.0.1:{port}', **headers})
                    response = conn.getresponse()
                    self.assertEqual(status, response.status)
                    response.read()
                conn.request('OPTIONS', '/api/health', headers={'Host': f'127.0.0.1:{port}'})
                response = conn.getresponse()
                self.assertEqual(501, response.status)
                response.read()
                conn.close()

    def test_lan_requires_tls_and_snapshot_queries_are_scoped(self):
        with TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, 'HTTPS'):
                create_server('192.168.50.10', 0, '192.168.50.0/24', folder, KEY, 'fixture')
            with self.phone(folder) as (port, calls):
                for path in ('/api/request-snapshots?limit=12', '/api/request-snapshot?id=one',
                             '/api/request-snapshot?message_id=two', '/api/pending-approvals'):
                    self.assertEqual(self.request(port, path)[0], 200)
                    self.assertEqual(calls[-1], ('GET', path, None))
                forwarded = len(calls)
                for path in ('/api/request-snapshots?limit=100', '/api/request-snapshots?limit=',
                             '/api/request-snapshot?id=one&id=', '/api/request-snapshot?message_id=',
                             '/api/memory/read?id=m1&offset=', '/api/memory/read?id=m1&message_id=',
                             '/api/memory/read?id=m1&id=m2', '/api/memory/read?id=m1&version='):
                    with self.subTest(path=path):
                        self.assertEqual(self.request(port, path)[0], 400)
                self.assertEqual(len(calls), forwarded)

    def test_memory_is_limited_to_the_selected_message(self):
        with TemporaryDirectory() as folder, self.phone(folder) as (port, calls):
            endpoint = '/api/memory/read?offset=0&message_id=one&id='
            self.assertEqual(self.request(port, endpoint + 'unlinked')[0], 404)
            self.assertEqual(self.request(port, endpoint + 'm1')[0], 200)
            self.assertEqual(calls[-1], ('GET', '/api/memory/read?offset=0&id=m1', None))

    def test_html_preview_stays_phone_local(self):
        with TemporaryDirectory() as folder, self.phone(folder) as (port, _):
            preview = '/mobile-preview/' + 'a' * 32 + '.html?t=' + KEY
            status, headers, body = self.request(port, preview)
            self.assertEqual(status, 200)
            self.assertIn('sandbox allow-scripts', headers['Content-Security-Policy'])
            self.assertEqual(body, b'<p>Example attachment</p>')


    @skipUnless(os.environ.get('VEIL_REQUIRE_CHAT_UI') == '1', 'requires a local browser')
    def test_sticker_pack_pointer_reorder_persists_across_phone_and_desktop(self):
        import test_web as web
        from playwright.sync_api import expect, sync_playwright

        from veil.chat.stickers import StickerLibrary

        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        library = fixture.hub.sticker_library = StickerLibrary(fixture.store.root / 'stickers')
        for name in ('One', 'Two', 'Three', 'Four', 'Five', 'Six'):
            library.add_pack(name)
        (fixture.store.root / 'web_service.json').write_text(json.dumps({
            'port': fixture.port, 'token': web.TOKEN, 'gateway_token': fixture.server.gateway_token, 'role_id': 'test',
        }), encoding='utf-8')

        def scenario(_):
            self.assertTrue(fixture.wait(lambda: fixture.call('/api/events')[1].get('ready')))
            phone = create_server('127.0.0.1', 0, '127.0.0.0/24', fixture.store.root, KEY, 'test')
            with serve(phone) as port, sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None)
                for width, height, touch in ((390, 844, True), (430, 932, True), (1280, 900, False)):
                    page = browser.new_page(viewport={'width': width, 'height': height}, has_touch=touch, is_mobile=touch)
                    page.goto(f'http://127.0.0.1:{port}/mobile/?t={KEY}')
                    page.locator('.dock-bar .app-tile').first.click()
                    page.locator('.imsg-pinned-card').first.click()
                    page.get_by_role('button', name='更多功能').click()
                    page.get_by_role('button', name='表情包', exact=True).click()
                    tabs = page.get_by_role('tab')
                    expect(tabs).to_have_count(6)
                    before = tabs.all_text_contents()
                    page.get_by_role('button', name='管理', exact=True).click()

                    def center(locator):
                        bounds = locator.bounding_box()
                        return {'x': bounds['x'] + bounds['width'] / 2, 'y': bounds['y'] + bounds['height'] / 2}

                    source, target = center(tabs.last.locator('[data-pack-grip]')), center(tabs.first)
                    if touch:
                        cdp = page.context.new_cdp_session(page)
                        cdp.send('Input.dispatchTouchEvent', {'type': 'touchStart', 'touchPoints': [source]})
                        cdp.send('Input.dispatchTouchEvent', {'type': 'touchMove', 'touchPoints': [target]})
                        cdp.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})
                    else:
                        page.mouse.move(**source)
                        page.mouse.down()
                        page.mouse.move(**target, steps=5)
                        page.mouse.up()
                    expect(tabs).to_have_text([before[-1], *before[:-1]])
                    self.assertEqual([p['name'] for p in fixture.call('/api/stickers')[1]['packs']],
                                     [before[-1], *before[:-1]])
                    page.close()
                browser.close()

        fixture.run_loop(scenario)

    @skipUnless(os.environ.get('VEIL_REQUIRE_CHAT_UI') == '1', 'requires a local browser')
    def test_sticker_panel_replaces_measured_keyboard_without_moving_composer(self):
        import test_web as web
        from playwright.sync_api import expect, sync_playwright

        fixture = web.WebTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        (fixture.store.root / 'web_service.json').write_text(json.dumps({
            'port': fixture.port, 'token': web.TOKEN, 'gateway_token': fixture.server.gateway_token, 'role_id': 'test',
        }), encoding='utf-8')

        def scenario(_):
            self.assertTrue(fixture.wait(lambda: fixture.call('/api/events')[1].get('ready')))
            phone = create_server('127.0.0.1', 0, '127.0.0.0/24', fixture.store.root, KEY, 'test')
            with serve(phone) as port, sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None)
                for width, height, keyboard in ((390, 844, 310), (430, 932, 350)):
                    page = browser.new_page(viewport={'width': width, 'height': height}, has_touch=True, is_mobile=True)
                    page.add_init_script("""let fakeHeight=innerHeight;
                        Object.defineProperty(visualViewport,'height',{get:()=>fakeHeight});
                        window.testKeyboardHeight=h=>{fakeHeight=h;visualViewport.dispatchEvent(new Event('resize'))}""")
                    page.route('**/api/stickers', lambda route: route.fulfill(json={'packs': [{
                        'id': 'pack', 'name': 'test', 'stickers': [
                            {'id': str(i), 'name': 'tile'+str(i), 'file': f'{i:032x}.png'} for i in range(42)
                        ],
                    }]}))
                    page.goto(f'http://127.0.0.1:{port}/mobile/?t={KEY}')
                    page.locator('.dock-bar .app-tile').first.tap()
                    page.locator('.imsg-pinned-card').first.tap()
                    box = page.locator('textarea')
                    more = page.get_by_role('button', name='更多功能')
                    expect(box).to_be_visible()
                    box.click()
                    page.evaluate('height=>testKeyboardHeight(height)', height-keyboard)
                    expect(page.locator('html.phone-keyboard-open')).to_have_count(1)
                    # Compare keyboard and tray positions after the unrelated 5px chat-page entrance animation.
                    box.evaluate("async el => { await Promise.all(el.closest('.veil-stage-enter').getAnimations().map(a => a.finished)); }")
                    before = box.bounding_box()['y']
                    more.click()
                    # While the native keyboard is closing, the replacement tray must not stack on top of it.
                    expect(page.locator('html.phone-keyboard-open')).to_have_count(1)
                    page.evaluate('height=>testKeyboardHeight(height)', height)
                    expect(page.locator('html.phone-keyboard-open')).to_have_count(0)
                    expect(more).to_have_attribute('aria-expanded', 'true')
                    page.get_by_role('button', name='表情包', exact=True).click()
                    expect(page.get_by_text('tile41', exact=True)).to_be_visible()
                    page.wait_for_function("""(h)=>Math.abs(document.querySelector('div[style*="--phone-keyboard-height"]').getBoundingClientRect().height-h)<2""", arg=keyboard)
                    self.assertAlmostEqual(box.bounding_box()['y'], before, delta=4)
                    sent_texts = []
                    def record_send(request):
                        if request.url.endswith('/api/send'):
                            sent_texts.append(request.post_data_json['text'])

                    page.on('request', record_send)
                    page.get_by_text('tile41', exact=True).click()
                    page.get_by_text('tile40', exact=True).click()
                    expect(more).to_have_attribute('aria-expanded', 'true')
                    page.locator('[data-chat-scroll]').click(position={'x': 4, 'y': 4})
                    expect(more).to_have_attribute('aria-expanded', 'false')
                    box.fill('fixture phone message')
                    page.evaluate('height=>testKeyboardHeight(height)', height-keyboard)
                    expect(page.locator('html.phone-keyboard-open')).to_have_count(1)
                    with page.expect_request(lambda r: r.url.endswith('/api/send') and len(sent_texts) == 3):
                        page.get_by_role('button', name='发送', exact=True).tap()
                    self.assertEqual(sent_texts, ['[表情包：test/tile41]', '[表情包：test/tile40]', 'fixture phone message'])
                    expect(box).to_be_focused()
                    expect(box).to_have_value('')
                    # iOS can dismiss its keyboard without blurring the focused textarea.
                    with page.expect_request(lambda r: r.url.endswith('/api/composing') and
                                             r.post_data_json.get('composing') is False, timeout=2000):
                        page.evaluate('height=>testKeyboardHeight(height)', height)
                    expect(box).to_be_focused()
                    # Empty focus/keyboard is not composing. Actual text restores the wait.
                    blank_composing = []
                    def record_composing(request):
                        if request.url.endswith('/api/composing'):
                            blank_composing.append(request.post_data_json)
                    page.on('request', record_composing)
                    box.tap()
                    page.evaluate('height=>testKeyboardHeight(height)', height-keyboard)
                    expect(page.locator('html.phone-keyboard-open')).to_have_count(1)
                    with page.expect_request(lambda r: r.url.endswith('/api/composing') and
                                             r.post_data_json.get('composing') is True, timeout=2000):
                        box.fill('typing again')
                    self.assertTrue(blank_composing)
                    self.assertTrue(all(r.get('composing') is True for r in blank_composing))
                    page.remove_listener('request', record_composing)
                    with page.expect_request(lambda r: r.url.endswith('/api/composing') and
                                             r.post_data_json.get('composing') is False, timeout=2000):
                        box.fill('')
                    page.evaluate('height=>testKeyboardHeight(height)', height)
                    expect(page.locator('html.phone-keyboard-open')).to_have_count(0)
                    page.get_by_role('button', name='返回主页').click()
                    expect(page.locator('.dock-bar .app-tile').first).to_be_visible()
                    page.close()
                browser.close()

        fixture.run_loop(scenario)
