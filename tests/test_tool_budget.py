"""Ticket 357: every tool is registered in one table, rarely used ones are opened on demand, and the text carried
on every request has a ceiling. Fictional tools and a fake model only."""
import importlib
import json
import tempfile
import unittest
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.chat_fixture import _call, _text_message, tool_response, write_character
from veil.chat import tool_schemas as chat_tools
from veil.core.veil_agent import Budget, Chat, Store, load_character
from veil.tools.tool_groups import (
    ALWAYS_ON,
    BUDGET,
    GROUP_TOOL_NAMES,
    group_of,
    inventory,
)

PETER_GROUPS = ('web', 'github', 'desktop_control', 'memory_admin', 'lab', 'self',
                'garden_forum', 'garden_play', 'garden_games', 'garden_more', 'nowhere', 'other')
# Modules whose tool definitions are plain values in the repository (MCP services define theirs at run time).
SCHEMA_MODULES = (
    'veil.core.veil_agent', 'veil.core.model_routing', 'veil.chat.tool_schemas', 'veil.brain.memory_native',
    'veil.autonomy.long_tasks', 'veil.tools.tools_agent', 'veil.tools.host_execution', 'veil.tools.subagents',
    'veil.life.life_records', 'veil.life.wallet', 'veil.phone_activity', 'veil.tools.host_files',
    'veil.windows.windows_interaction', 'veil.windows.windows_observer', 'veil.autonomy.thoughts',
    'veil.chat.chat_search', 'veil.interaction', 'veil.integrations.mcp_services', 'veil.life.virtual_cards',
    'veil.integrations.web_tools', 'veil.windows.screen_pop', 'veil.life.lab_games', 'veil.life.lab_preview',
)


def tool(name, text=''):
    return SimpleNamespace(name=name, description=text or f'{name} tool.',
                           inputSchema={'type': 'object', 'properties': {}})


def schema(name, text='x'):
    return {'type': 'function', 'function': {'name': name, 'description': text,
                                             'parameters': {'type': 'object', 'properties': {}}}}


def repository_schemas():
    found = {}

    def consider(value):
        if isinstance(value, dict) and value.get('type') == 'function' and isinstance(value.get('function'), dict):
            found[value['function']['name']] = value
        elif hasattr(value, 'inputSchema') and isinstance(getattr(value, 'name', None), str):
            found[value.name] = {'type': 'function', 'function': {
                'name': value.name, 'description': getattr(value, 'description', ''),
                'parameters': value.inputSchema}}
        elif isinstance(value, (list, tuple)):
            for item in value:
                consider(item)

    for module in SCHEMA_MODULES:
        for value in list(vars(importlib.import_module(module)).values()):
            consider(value)
    return found


class RegistryTests(unittest.TestCase):
    def test_every_tool_the_program_defines_is_registered(self):
        from veil.tools.tool_access import LOCAL_TOOL_POLICIES
        known = LOCAL_TOOL_POLICIES.keys() | repository_schemas().keys()
        unregistered = sorted(name for name in known if group_of(name) == 'other')
        self.assertEqual(unregistered, [], 'add these tools to ALWAYS_ON or a group in tool_groups.py')

    def test_a_tool_sits_in_one_place_only(self):
        grouped = [name for names in GROUP_TOOL_NAMES.values() for name in names]
        self.assertEqual(len(grouped), len(set(grouped)))
        self.assertEqual(ALWAYS_ON & set(grouped), set())

    def test_access_metadata_separates_readonly_and_side_effects(self):
        from veil.tools.subagents import SUBAGENT_READONLY_NAMES
        from veil.tools.tool_access import READ_ONLY_TOOLS, tools_with
        self.assertIn('read_notes', READ_ONLY_TOOLS)
        self.assertNotIn('read_notes', tools_with('w'))
        self.assertIn('scribble', tools_with('w'))
        self.assertTrue(SUBAGENT_READONLY_NAMES.isdisjoint(tools_with('w')))
        self.assertEqual(tools_with('r') & tools_with('w'), frozenset())
        self.assertEqual(tools_with('d') & tools_with('w'), frozenset())
        self.assertNotIn('shell', SUBAGENT_READONLY_NAMES)


class BudgetTests(unittest.TestCase):
    def test_repository_tools_carried_on_every_request_fit_the_budget(self):
        rows = inventory(list(repository_schemas().values()), PETER_GROUPS)
        large = {row['name']: row['bytes'] for row in rows['rows'] if row['bytes'] > BUDGET['tool']}
        if large:
            warnings.warn(f"Tool definitions above advisory {BUDGET['tool']} bytes: {large}")
        self.assertLessEqual(rows['always_on_bytes'], BUDGET['always_on'])
        self.assertEqual([item for item in rows['over'] if item['kind'] == 'always_on'], [])

    def test_inventory_reports_sizes_groups_and_overruns(self):
        big = 'x' * (BUDGET['group'] + 1)
        schemas = [schema('hold'), schema('trace_mem'), schema('memory_timeline'),
                   schema('mem_shelf'), schema('mcp__weather__today', big)]
        report = inventory(schemas, PETER_GROUPS, selected=['mcp__weather__today'])
        by_tool = {row['name']: row for row in report['rows']}
        self.assertEqual(by_tool['hold']['name'], 'hold')
        self.assertIsNone(by_tool['hold']['group'])
        self.assertEqual(by_tool['trace_mem']['group'], 'memory_admin')
        self.assertEqual(by_tool['memory_timeline']['group'], 'memory_admin')
        self.assertEqual(by_tool['mem_shelf']['group'], 'memory_admin')
        expected_always = (
            by_tool['hold']['bytes']
            + by_tool['expand_capability']['bytes']
        )
        self.assertEqual(report['always_on_bytes'], expected_always)
        self.assertEqual([(item['kind'], item['group']) for item in report['over']], [('group', 'mcp_weather')])


class ChatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        groups = ', '.join(f'"{name}"' for name in PETER_GROUPS)
        self.cfg = write_character(root, config=f'''[tools]
enabled = true
max_steps = 4
tool_groups = [{groups}]
''')
        store = Store(root / 'data')
        self.tools = SimpleNamespace(begin_request=lambda autonomy=False: None,
            tools=[tool('read_notes'), tool('herd_window'), tool('hold'),
                   tool('trace_mem'), tool('memory_timeline'), tool('mem_shelf')],
            capability_event=None, capability_event_model=None, description='Tools. ',
            preview_summary=Mock(return_value='x'), invoke=Mock(return_value=('ok', '成功', 'x')))
        self.chat = Chat(self.cfg, store, Budget(store), Mock(), tools=self.tools, output=lambda *_: None)
        self.chat.mcp_services = Mock()
        self.chat.mcp_services.schemas.return_value = [
            schema('mcp__galatea_garden__get_thread'), schema('mcp__galatea_garden__nostos_status'),
            schema('mcp__nowhere__walk'), schema('mcp__weather__today')]
        self.chat.mcp_services.has_stateful_services.return_value = False

    def test_manifest_reads_do_not_block_retry_and_checkup_only_writes_on_append(self):
        from veil.tools.tool_facts import requires_replay_guard

        for name in ('profile_sheet', 'patch_notes'):
            self.assertFalse(requires_replay_guard(name, {}, None))
        for action in ('read', 'list', 'append'):
            self.assertEqual(requires_replay_guard('memory_checkup', dict(action=action), None), action == 'append')

    def test_checkup_tool_reads_and_appends_to_local_issue(self):
        from veil.brain.checkups import archive
        from veil.chat.tool_dispatch import _execute_tool_call
        key = '2027-01-01-000'
        root, role = self.chat.store.root, self.chat.cfg.id
        status, _ = archive(root, role, dict(action='create', key=key, report='# Test\n## Recall\nHello',
                                             artwork=['data:image/svg+xml;base64,PHN2Zy8+']))
        self.assertEqual(status, 200)
        self.chat.turn.autonomy = True
        chat_tools.expand_capability(self.chat, {'groups': ['memory_admin']})
        name = 'memory_checkup'
        self.assertIn(name, self.names())

        def call(action, **args):
            request = SimpleNamespace(id=name, function=SimpleNamespace(name=name, arguments=json.dumps(dict(action=action, **args))))
            return _execute_tool_call(self.chat, request, 'probe', name, True, offered=chat_tools.tool_schemas(self.chat))

        self.assertEqual(json.loads(call('list').result)[0]['title'], 'Test')
        item = json.loads(call('read', key=key).result)
        self.assertNotIn('artwork', item)
        fields = dict(key=key, revision=item['revision'], archive_id=item['archive_id'])
        self.assertEqual(call('append', text='## Recall\nMy note', **fields).state, '成功')
        self.assertEqual(call('append', text='stale', **fields).state, '被拒绝')
        self.assertNotEqual(call('delete', **dict(fields, revision=2)).state, '成功')
        saved = archive(root, role, dict(action='read', key=key))[1]
        self.assertEqual(saved['notes'], '## Recall\nMy note')
        self.assertEqual(saved['report'], item['report'])

    def test_phone_tools_are_available_only_when_paired_without_expansion(self):
        from veil.chat.tool_dispatch import _execute_tool_call
        from veil.phone_activity import activity
        directory = self.chat.store.root / self.cfg.id
        self.assertNotIn('check_phone', self.names())
        self.assertNotIn('peek_phone_screen', self.names())
        key = activity(directory, 'pair', device='demo')['key']
        activity(directory, 'report', device='demo', key=key, body={'event': '打开 相册\n电量 50\n已锁定\n开始充电'})

        def call(name, **args):
            offered = chat_tools.tool_schemas(self.chat)
            request = SimpleNamespace(id=name, function=SimpleNamespace(name=name, arguments=json.dumps(args)))
            return _execute_tool_call(self.chat, request, 'probe', name, False, offered=offered)

        self.assertIn('check_phone', self.names())
        self.assertIn('peek_phone_screen', self.names())
        self.assertNotIn('ask_phone_screen', self.names())
        self.assertNotIn('check_phone', str(next(t for t in chat_tools.tool_schemas(self.chat) if t['function']['name']=='expand_capability')))
        self.assertEqual(call('peek_phone_screen', reason='May I see your screen?').state, '被拒绝')
        self.assertFalse(self.chat.pending_approvals.screen_share_request())
        with patch('veil.autonomy.phone_push.has_subscription', return_value=True):
            self.assertEqual(call('peek_phone_screen', reason='May I see your screen?').state, '成功')
        self.assertTrue(self.chat.pending_approvals.screen_share_request())
        result = call('check_phone', app='相册')
        self.assertEqual(result.state, '成功')
        self.assertIn('打开 相册（🔋 50% · 未收到离开记录）', result.result)
        self.assertNotIn('开始充电', result.result)
        self.assertNotIn(key, result.result)
        self.assertEqual(call('check_phone', limit=0).state, '被拒绝')
        self.assertEqual(call('check_phone', view='live').state, '被拒绝')
        with patch('veil.life.watch_pulse.read', return_value=dict(target='test-band', name='HUAWEI Band')) as read:
            found = activity(directory, 'pulse_scan', device='demo')
            activity(directory, 'pulse_on', device='demo', body=found)
            read.return_value = {'bpm': 79, 'received_at': '12:05'}
            self.assertIn('"bpm": 79', call('check_phone', view='live').result)
            self.assertEqual(read.call_args.args[0], 'test-band')

            def stop_during_scan(_, check):
                self.chat.user_stop.set()
                check()
                self.fail('Connected after stop')

            read.side_effect = stop_during_scan
            self.assertIn('已停止', call('check_phone', view='live').result)
            self.chat.user_stop.clear()
        activity(directory, 'report', device='demo', key=key, body={'event': '离开 相册'})
        closed = call('check_phone', limit=1).result
        self.assertIn('打开到离开间隔', closed)
        self.assertIn('🔋 50%', closed)
        activity(directory, 'disable', device='demo')
        self.assertNotIn('check_phone', self.names())
        self.assertNotIn('peek_phone_screen', self.names())
        self.assertEqual(call('check_phone').state, '被拒绝')

    def test_live_heart_chat_uses_a_clean_ble_thread(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from importlib.util import find_spec

        from veil.chat.tool_dispatch import _execute_tool_call
        from veil.life import watch_pulse
        from veil.phone_activity import activity

        # Stub only the radio. On Windows the actual Bleak apartment check still runs.
        try:
            from bleak.backends.winrt.util import assert_mta
            from bleak.exc import (
                BleakBluetoothNotAvailableError,
                BleakBluetoothNotAvailableReason,
                BleakError,
            )
            adapter_error = BleakBluetoothNotAvailableError('synthetic-private-id', BleakBluetoothNotAvailableReason.POWERED_OFF)
            has_sta = find_spec('pythoncom') is not None
        except ImportError:
            has_sta, assert_mta = False, None
            BleakError = ConnectionError
            adapter_error = BleakError('synthetic-private-id')
            adapter_error.reason = SimpleNamespace(name='POWERED_OFF')
        root = self.chat.store.root / self.cfg.id
        activity(root, 'pair', device='fixture')
        caller = None
        scans = []
        closed = []
        scan_started, resume_scan = threading.Event(), threading.Event()
        stall_scan = False
        scan_error = None

        async def discover(**_):
            scans.append(threading.get_ident())
            if assert_mta:
                await assert_mta()
            if scan_error:
                raise scan_error
            if stall_scan:
                scan_started.set()
                self.assertTrue(resume_scan.wait(5))
            device = SimpleNamespace(address='synthetic-band', name='HUAWEI Band')
            return {'fixture': (device, SimpleNamespace(local_name=None))}

        class Client:
            def __init__(self, device, **_):
                self.device = device

            async def __aenter__(self):
                return self

            async def start_notify(self, _, received):
                received(None, bytes([6, 79]))

            async def __aexit__(self, *_):
                closed.append(self.device.address)

        fake_ble = SimpleNamespace(BleakScanner=SimpleNamespace(discover=discover), BleakClient=Client)
        modules = {'bleak': fake_ble, 'bleak.exc': SimpleNamespace(BleakError=BleakError)}
        with patch.dict('sys.modules', modules), ThreadPoolExecutor(max_workers=1) as pool:
            # Establish the pairing through the normal activity entry in an ordinary worker.
            found = pool.submit(activity, root, 'pulse_scan', device='fixture').result()
            activity(root, 'pulse_on', device='fixture', body=found)
            for sta in (False, True) if has_sta else (False,):
                with self.subTest(sta=sta):
                    received = []
                    self.chat.model.reset_mock()

                    def model(messages, **kwargs):
                        if self.chat.model.call_count == 1:
                            reply = tool_response([_call('check_phone', {'view': 'live'}, 'pulse')])
                        else:
                            received.extend(m['content'] for m in messages if m.get('tool_call_id') == 'pulse')
                            reply = _text_message('Read it.')
                        return reply, 10, 2, 0

                    self.chat.model.side_effect = model

                    def send():
                        nonlocal caller
                        caller = threading.get_ident()
                        if sta:
                            import pythoncom

                            pythoncom.CoInitialize()
                        try:
                            self.chat.send('Check my current heart rate.')
                        finally:
                            if sta:
                                pythoncom.CoUninitialize()

                    pool.submit(send).result()
                    self.assertEqual(self.chat.model.call_count, 2)
                    self.assertIn('"bpm": 79', str(received))
                    self.assertNotEqual(scans[-1], caller)
            self.assertEqual(closed, ['synthetic-band'] * (2 if has_sta else 1))
            stall_scan = True
            call = SimpleNamespace(id='pulse-stop', function=SimpleNamespace(name='check_phone', arguments='{"view":"live"}'))
            task = pool.submit(_execute_tool_call, self.chat, call, 'stop-probe', call.id, False,
                               offered=chat_tools.tool_schemas(self.chat))
            try:
                self.assertTrue(scan_started.wait(5))
                with self.assertRaisesRegex(ValueError, '正在读取'):
                    watch_pulse.read()
                self.chat.user_stop.set()
            finally:
                resume_scan.set()
            result = task.result(timeout=5)
            self.chat.user_stop.clear()
            self.assertIn('已停止', result.result)
            self.assertEqual(closed, ['synthetic-band'] * (2 if has_sta else 1))
            self.assertFalse(watch_pulse._radio.locked())
            stall_scan = False
            for scan_error, expected in (
                (TimeoutError(), '超时'),
                (ImportError('synthetic-private-id'), '组件无法加载'),
                (BleakError('Thread is configured for Windows GUI'), 'COM STA'),
                (BleakError('synthetic-private-id'), '蓝牙服务读取失败'),
                (adapter_error, 'POWERED_OFF'),
                (OSError(5, 'synthetic-private-id'), '错误码 5'),
            ):
                with self.subTest(error=type(scan_error).__name__):
                    result = pool.submit(_execute_tool_call, self.chat, call, 'error-probe', call.id, False,
                                         offered=chat_tools.tool_schemas(self.chat)).result()
                    self.assertIn(expected, result.result)
                    self.assertNotIn('synthetic-private-id', result.result)
                    self.assertFalse(watch_pulse._radio.locked())

    def test_my_log_daily_tool_rankings(self):
        from datetime import datetime, timedelta

        from veil.chat.tool_dispatch import _execute_tool_call
        now = datetime.now().astimezone()
        for when, names in ((now, ['footprints', 'check_phone', 'peek_screen']),
                            (now, ['check_phone', 'scout_desktop']),
                            (now-timedelta(days=1), ['peek_pc_screen'] * 20)):
            self.chat.store.append(f'{self.cfg.id}/autonomy.jsonl', {
                'started_at': when.isoformat(), 'tools': [{'tool':name} for name in names]})
        offered = chat_tools.tool_schemas(self.chat)
        req = SimpleNamespace(id='stats', function=SimpleNamespace(name='my_log', arguments=json.dumps({'view':'today_stats'})))
        result = _execute_tool_call(self.chat, req, 'probe', 'my_log', False, offered=offered)
        self.assertEqual(result.state, '成功')
        stats = json.loads(result.result)
        self.assertEqual((stats['runs'], stats['calls']), (2, 5))
        self.assertEqual(stats['most'], {'name':'check_phone', 'count':3})
        self.assertEqual(stats['least'], {'name':'peek_pc_screen', 'count':1})

    def test_phone_tool_reaches_model_without_logging_activity(self):
        from veil.phone_activity import activity
        self.cfg.provider['max_input_tokens'] = 65536
        root = self.chat.store.root / self.cfg.id
        key = activity(root, 'pair', device='fixture')['key']
        activity(root, 'report', device='fixture', key=key, body={'event': '位置 31.22220,121.23333\n打开 样例相册'})
        activity(root, 'report', device='fixture', key=key, body={'event': '快照 睡眠 synthetic_private_sleep_data'})

        def model(messages, **kwargs):
            tools = {item['function']['name']: item['function'] for item in kwargs['tools']}
            if self.chat.model.call_count == 1:
                self.assertNotIn('样例相册', str(messages))
                self.assertNotIn('31.222200', str(messages))
                self.assertIn('check_phone', tools)
                self.assertIn('peek_phone_screen', tools)
                reply = tool_response([_call('check_phone', {}, 'read'),
                                   _call('check_phone', {'topic': '睡眠', 'day': 'today'}, 'sleep')])
            else:
                receipt = next(m['content'] for m in messages if m.get('tool_call_id') == 'read')
                self.assertIn('31.222200', receipt)
                self.assertNotIn('synthetic_private_sleep_data', receipt)
                detail = next(m['content'] for m in messages if m.get('tool_call_id') == 'sleep')
                self.assertIn('synthetic_private_sleep_data', detail)
                reply = _text_message('Read it.')
            return reply, 10, 2, 0

        self.chat.model.side_effect = model
        self.chat.send('Check recent activity.')
        self.assertEqual(self.chat.model.call_count, 2)
        receipts = self.chat.store.read_incremental(f'{self.cfg.id}/tools.jsonl')
        self.assertTrue(any(r.get('tool') == 'check_phone' and r.get('path') == '睡眠' for r in receipts))
        activity(root, 'disable', device='fixture')
        for path in root.rglob('*'):
            if path.is_file():
                data = path.read_bytes()
                self.assertNotIn(b'31.222200', data, path.name)
                self.assertNotIn('样例相册'.encode(), data, path.name)
                self.assertNotIn(b'synthetic_private_sleep_data', data, path.name)

    def test_retired_tool_groups_are_rejected(self):
        from veil.core.agent_types import UserError

        root = Path(self.tmp.name)
        file = root / 'characters' / 'test' / 'character.toml'
        current = file.read_text(encoding='utf-8')
        for group in ('desktop_files', 'build', 'xiaohongshu', 'social', 'unknown_group'):
            with self.subTest(group=group):
                file.write_text(current.replace('tool_groups = [', f'tool_groups = ["{group}", '), encoding='utf-8')
                with self.assertRaises(UserError):
                    load_character(root, 'test')

    def names(self):
        return {item['function']['name'] for item in chat_tools.tool_schemas(self.chat)}

    def test_first_autonomous_request_can_search_and_read_public_pages(self):
        from contextlib import ExitStack

        from veil.integrations.web_tools import WebTools
        from veil.tools.tools_agent import FilesystemTools, open_tool_services

        root, store = Path(self.tmp.name), self.chat.store
        self.cfg.web = {'enabled': True}
        self.cfg.provider['max_input_tokens'] = 16000
        result_url = 'https://example.org/fixture'
        worker = Mock()
        worker.call.return_value = 'Fictional public page excerpt.'
        with patch('veil.integrations.web_tools._fetch_python', return_value='fixture'), \
             patch('veil.integrations.web_tools.DDGS', new=Mock()):
            files = FilesystemTools(root, self.cfg, store)
            web = WebTools(root, self.cfg, worker_factory=lambda _: worker)
            stack = ExitStack()
            self.addCleanup(stack.close)
            tools, *_ = open_tool_services(stack, files, None, lambda *_: web, None)
        seen = []
        def model(messages, **kwargs):
            names = {item['function']['name'] for item in kwargs['tools']}
            seen.append(names)
            if len(seen) == 1:
                self.assertTrue({'rabbit_hole', 'skim_page', 'expand_capability'} <= names)
                self.assertTrue({'shell'}.isdisjoint(names))
                reply = tool_response([_call('rabbit_hole', {'query': 'fictional example'}, 'search')])
            elif len(seen) == 2:
                self.assertTrue(any(result_url in str(row['content']) for row in messages if row['role'] == 'tool'))
                reply = tool_response([_call('skim_page', {'url': result_url}, 'read')])
            else:
                self.assertTrue(any('Fictional public page excerpt.' in str(row['content'])
                                    for row in messages if row['role'] == 'tool'))
                reply = _text_message('Read it.')
            return reply, 10, 2, 0

        chat = Chat(self.cfg, store, Budget(store), model, tools=tools, files=files, output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        with patch.object(web, '_find_results',
                          return_value=([('Fictional result', result_url, 'sample')], None)):
            chat.send('Look up this fictional example.', autonomy=True)
        self.assertEqual(len(seen), 3)
        self.assertEqual(worker.call.call_args.args[1]['url'], result_url)
        chat.turn.autonomy = False
        self.assertTrue({'rabbit_hole', 'skim_page'}.isdisjoint(
            {item['function']['name'] for item in chat_tools.tool_schemas(chat)}))

    def test_work_entry_points_are_visible_on_the_first_model_request(self):
        self.chat.tool_groups = tuple(g for g in PETER_GROUPS if g != 'web')
        self.cfg.tools['host_execution'] = True
        self.cfg.provider['max_input_tokens'] = 65536
        direct = {'shell', 'case_the_lab', 'read_notes', 'scribble',
                  'eye_window', 'scout_desktop',
                  'tidy_icons', 'test_drive', 'launch_game',
                  'ambush_screen'}
        extra = {'rabbit_hole', 'skim_page', 'herd_window', 'poke_control'}
        self.tools.tools = [tool(n) for n in sorted(direct | extra)]
        printer = {'mcp__printer__preview_note', 'mcp__printer__preview_image', 'mcp__printer__submit_print'}
        self.chat.mcp_services.schemas.return_value = [schema(n) for n in sorted(printer | {'mcp__printer__read_print'})]
        seen = []
        def model(messages, **kwargs):
            seen.append([x['function']['name'] for x in kwargs['tools']])
            return SimpleNamespace(content='ok', tool_calls=[]), 10, 5, 0
        self.chat.model.side_effect = model
        for request in ('hello', 'Count the rows in this CSV'):
            self.chat.send(request)
        self.assertEqual(len(seen), 2)
        for names in seen:
            self.assertEqual(set(names) & (direct | extra), direct)
            self.assertLessEqual(printer | {'bubble_up'}, set(names))
            self.assertNotIn('mcp__printer__read_print', names)
        chat_tools.expand_capability(self.chat, json.dumps({'groups': ['web', 'lab', 'desktop_control']}))
        self.assertLessEqual(extra, self.names())
        self.assertNotIn('append_file', self.names())
        self.cfg.tools['host_execution'] = False
        self.chat.send('Check again')
        self.assertNotIn('shell', seen[-1])

    def test_everyday_tools_stay_and_rare_ones_wait_behind_expand(self):
        from veil.brain.recall.recall_budget import reading_tools

        schemas = chat_tools.tool_schemas(self.chat)
        names = self.names()
        self.assertLessEqual(
            {'read_notes', 'hold', 'bubble_up', 'expand_capability'},
            names,
        )
        self.assertNotIn('memory_timeline', names)
        self.assertEqual(reading_tools(schemas)['memory_timeline'], 'expand memory_admin, then memory_timeline')
        for hidden in ('herd_window', 'trace_mem', 'mem_shelf', 'memory_timeline', 'mcp__galatea_garden__get_thread',
                       'mcp__nowhere__walk', 'mcp__weather__today'):
            self.assertNotIn(hidden, names)
        expand = next(item for item in schemas if item['function']['name'] == 'expand_capability')
        enum = expand['function']['parameters']['properties']['groups']['items']['enum']
        self.assertLessEqual({'memory_admin', 'garden_forum', 'garden_play', 'nowhere',
                              'mcp_weather'}, set(enum))
        chat_tools.expand_capability(self.chat, json.dumps({'groups': ['memory_admin']}))
        self.assertIn('memory_timeline', reading_tools(chat_tools.tool_schemas(self.chat)))
        self.assertIn('swap_brain', expand['function']['description'])
        self.assertIn('trace_mem', expand['function']['description'])
        self.assertIn('mem_shelf', chat_tools.expand_capability(self.chat, {'groups': ['memory_admin']})[0])
        self.assertIn('mem_shelf', self.names())
        self.assertIn('mcp_weather (mcp__weather__today)', expand['function']['description'])

    def test_opening_the_forum_does_not_bring_nowhere_along(self):
        result, state, _ = chat_tools.expand_capability(self.chat, json.dumps({'groups': ['garden_forum']}))
        self.assertEqual(state, '成功')
        self.assertIn('mcp__galatea_garden__get_thread', result)
        names = self.names()
        self.assertIn('mcp__galatea_garden__get_thread', names)
        self.assertNotIn('mcp__nowhere__walk', names)
        self.assertNotIn('mcp__galatea_garden__nostos_status', names)

    def test_unoffered_social_group_does_not_open_tools(self):
        _, state, _ = chat_tools.expand_capability(self.chat, json.dumps({'groups': ['social']}))
        self.assertEqual(state, '被拒绝')
        self.assertTrue({'mcp__galatea_garden__get_thread', 'mcp__galatea_garden__nostos_status',
                         'mcp__nowhere__walk'}.isdisjoint(self.names()))

    def test_managed_github_is_grouped_by_provider_not_service_alias(self):
        custom = 'mcp__github__get_me'
        official = 'mcp__peter_github__get_me'
        write = 'mcp__peter_github__create_issue'
        self.chat.mcp_services.schemas.return_value = [schema(custom), schema(official), schema(write)]
        self.chat.mcp_services.managed_provider.side_effect = lambda name: 'github' if name in (official, write) else None
        self.chat.mcp_services.subagent_readable.side_effect = lambda name: name == official
        self.assertTrue({custom, official, write}.isdisjoint(self.names()))
        def choose(group, **kwargs):
            return chat_tools.expand_capability(self.chat, json.dumps({'groups': [group], **kwargs}))[:2]
        self.chat.mcp_services.github_work = ('sample/real-project', 'veil/fixture/', 'trunk')
        directory, _ = choose('github')
        self.assertIn('get_me', directory)
        self.assertIn('Local checkout: sample/real-project', directory)
        self.assertNotIn('create_issue', choose('github')[0])
        self.assertTrue({custom, official, write}.isdisjoint(self.names()))
        self.assertEqual(choose('github', tools=['get_me'])[1], '成功')
        self.assertIn(official, self.names())
        for wrong in ([custom], ['create_issue'], ['invented']):
            self.assertEqual(choose('github', tools=wrong)[1], '被拒绝')
        self.assertEqual(choose('github', tools=['get_me'] * 4)[1], '成功')
        self.assertTrue({custom, write}.isdisjoint(self.names()))
        self.assertEqual(choose('github_write', tools=['create_issue'])[1], '成功')
        self.assertIn(write, self.names())
        self.assertIn(official, self.names())
        self.assertEqual(choose('github_write', tools=[])[1], '成功')
        self.assertNotIn(write, self.names())
        chat_tools.expand_capability(self.chat, json.dumps({'groups': ['mcp_github']}))
        self.assertIn(custom, self.names())

    def test_managed_github_direct_reads_require_official_boolean_hint(self):
        from veil.integrations.mcp_policy import readable, tool_policy
        for tool, hint in [('get_me', True), ('get_me', False), ('get_a_new_feature', True), ('issue_write', None), ('issue_write', 'true')]:
            expected = hint is True
            self.assertEqual(readable('github', tool, hint), expected)
            self.assertEqual(tool_policy('github', tool, read_hint=hint)[0], 'allow' if expected else 'ask')

    def test_managed_chrome_bridge_uses_web_group_even_after_an_id_collision(self):
        official = [f'mcp__peter_chrome_bridge__tool_{i}' for i in range(21)]
        custom = 'mcp__chrome_bridge__tool_0'
        self.chat.mcp_services.schemas.return_value = [schema(name) for name in [custom, *official]]
        self.chat.mcp_services.managed_provider.side_effect = lambda name: 'chrome_bridge' if name in official else None
        self.assertTrue(set(official).isdisjoint(self.names()))
        chat_tools.expand_capability(self.chat, json.dumps({'groups': ['web']}))
        self.assertLessEqual(set(official), self.names())
        advanced = 'mcp__peter_chrome_bridge__browser_evaluate'
        wait = 'mcp__peter_chrome_bridge__browser_wait_for'
        self.chat.mcp_services.schemas.return_value.extend([schema(advanced), schema(wait)])
        self.chat.mcp_services.managed_provider.side_effect = lambda name: 'chrome_bridge' if name in [*official, advanced, wait] else None
        self.assertIn(wait, self.names())
        self.assertNotIn(advanced, self.names())
        chat_tools.expand_capability(self.chat, json.dumps({'groups': ['web_advanced']}))
        self.assertIn(advanced, self.names())
        self.assertNotIn(custom, self.names())
        chat_tools.expand_capability(self.chat, json.dumps({'groups': ['mcp_chrome_bridge']}))
        self.assertIn(custom, self.names())

    def test_a_new_service_can_be_opened_by_its_own_group(self):
        _, state, _ = chat_tools.expand_capability(self.chat, json.dumps({'groups': ['mcp_weather']}))
        self.assertEqual(state, '成功')
        self.assertIn('mcp__weather__today', self.names())

    def test_open_editor_during_dream_preserves_the_catalog_without_extending_dream(self):
        from veil.prompts.instructions import _tool_rows

        catalog = _tool_rows(self.chat)
        self.assertIn('tool.ledger', [row['id'] for row in catalog])
        self.chat.turn.dream = True
        self.assertEqual(_tool_rows(self.chat), catalog)
        self.assertNotIn('ledger', self.names())
        self.assertIn('dig_back', self.names())

    def test_configurable_tool_inventory_and_editor_use_rendered_schema(self):
        from veil.prompts.instructions import _tool_rows

        self.cfg.tools['host_execution'] = True
        self.tools.tools.append(tool('shell'))
        description = 'A saved host-tool description.'
        with patch('veil.prompts.tool_overrides', return_value={'shell': description}):
            schemas = chat_tools.tool_schemas(self.chat, full=True)
            inventory_rows = self.chat.tool_inventory_snapshot['rows']
            editor_rows = _tool_rows(self.chat)
        definition = next(x for x in schemas if x['function']['name'] == 'shell')
        self.assertEqual(definition['function']['description'], description)
        row = next(x for x in inventory_rows if x['name'] == 'shell')
        self.assertEqual(row['name'], 'shell')
        self.assertEqual(row['bytes'], len(json.dumps(definition, ensure_ascii=False).encode('utf-8')))
        editor = next(x for x in editor_rows if x['id'] == 'tool.shell')
        self.assertEqual(editor['text'], description)
        self.chat.tool_groups = ()
        self.assertIn('每轮都带', next(x for x in _tool_rows(self.chat) if x['id'] == 'tool.shell')['site'])
        self.assertFalse(self.chat.mcp_services.schemas.call_args.kwargs['start'])


if __name__ == '__main__':
    unittest.main()
