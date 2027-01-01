import base64
import json
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.chat_fixture import write_character
from veil.integrations import mcp_services, mcp_stdio
from veil.integrations.mcp_local import validate_config
from veil.integrations.mcp_schema import normalize_schema
from veil.integrations.mcp_services import MCPConfigError, MCPConflict, MCPServices
from veil.windows.windows_process import hidden_subprocess_kwargs

FIXTURE = Path(__file__).parent / 'fixtures' / 'mcp_echo_server.py'


class MCPServicesTest(unittest.TestCase):
    def test_disabled_configs_do_not_consume_worker_slots(self):
        rows = [dict(id=f'local_{i}', command='fixture', args=['x'] * 31, enabled=i < 20) for i in range(21)]
        self.assertEqual(len(validate_config(dict(enabled=True, services=rows))['services']), 21)
        rows[-1]['enabled'] = True
        with self.assertRaises(MCPConfigError):
            validate_config(dict(enabled=True, services=rows))

    def test_windows_hidden_process_also_requests_hidden_window(self):
        class Startup:
            dwFlags = 0
            wShowWindow = None

        module = SimpleNamespace(CREATE_NO_WINDOW=8, STARTUPINFO=Startup,
                                 STARTF_USESHOWWINDOW=1, SW_HIDE=0)
        options = hidden_subprocess_kwargs(windows=True, module=module)
        self.assertEqual(options['creationflags'], 8)
        self.assertEqual(options['startupinfo'].dwFlags, 1)
        self.assertEqual(options['startupinfo'].wShowWindow, 0)

    def test_windows_batch_service_uses_explicit_command_interpreter(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            python = Path(directory) / 'python.exe'
            pythonw = Path(directory) / 'pythonw.exe'
            pythonw.touch()
            command, args = mcp_stdio._stdio_server_command(
                str(Path(directory) / 'galatea-mcp.cmd'), ['value & more'], windows=True,
                executable=python)
        self.assertEqual(Path(command), pythonw)
        self.assertEqual(Path(args[0]).name, 'mcp_hidden_stdio.py')
        self.assertEqual(Path(args[1]).name.casefold(), 'cmd.exe')
        self.assertEqual(args[2:5], ['/d', '/s', '/c'])
        self.assertIn('galatea-mcp.cmd', args[5])
        self.assertIn('"value & more"', args[5])

    def test_windows_batch_service_quotes_cmd_redirection_characters(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            _command, args = mcp_stdio._stdio_server_command(
                'C:/node/npx.CMD', ['--proxy-bypass', '<-loopback>', 'a|b', 'plain'], windows=True,
                executable=Path(directory) / 'python.exe')
        self.assertTrue(args[5].endswith('--proxy-bypass "<-loopback>" "a|b" plain'), args[5])
        with self.assertRaises(mcp_services.MCPConfigError):
            mcp_stdio._stdio_server_command('C:/node/npx.CMD', ['say "hi" & more'], windows=True)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.manager = MCPServices(Path(self.tmp.name) / 'mcp.json')

    def tearDown(self):
        self.manager.close()
        self.tmp.cleanup()

    def config(self, enabled=True, service_enabled=True, command=None, permission='ask'):
        return {'enabled': enabled, 'services': [{
            'id': 'echo', 'command': command or sys.executable, 'args': [str(FIXTURE), '--started', str(Path(self.tmp.name) / 'started')],
            'cwd': None, 'enabled': service_enabled, 'permission': permission}]}

    def await_status(self, expected, service=None):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            self.manager.schemas()
            rows = self.manager.view()['services']
            if any(row['status'] == expected for row in
                   (rows[:1] if service is None else [row for row in rows if row['id'] == service])):
                return
            time.sleep(0.05)
        self.fail(f'MCP service did not reach {expected}: {self.manager.view()}')

    def await_active_reply(self):
        deadline = time.monotonic() + 3
        while not (Path(self.tmp.name) / 'started').exists():
            self.assertLess(time.monotonic(), deadline, 'server did not receive the call')
            time.sleep(0.01)

    @contextmanager
    def inflight_echo(self, config, *, should_stop=None):
        self.manager.save(config)
        self.await_status('connected')
        worker = self.manager._link('echo').worker
        results = []
        thread = threading.Thread(target=lambda: results.append(
            self.manager.invoke('mcp__echo__slow', {}, lambda _: 'y', should_stop=should_stop)))
        thread.start()
        self.addCleanup(thread.join, 4)
        self.await_active_reply()
        yield worker, results
        thread.join(timeout=4)
        self.assertFalse(thread.is_alive(), 'stdio caller was not released')

    def test_paged_stdio_catalog_keeps_and_calls_tools_beyond_40(self):
        launcher = Path(self.tmp.name) / 'paged.py'
        launcher.write_text('''import asyncio
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import ListToolsRequest, ListToolsResult, TextContent, Tool
server = Server('paged')
@server.list_tools()
async def listing(request: ListToolsRequest):
    page = range(40, 64) if request.params and request.params.cursor == 'page-two' else range(40)
    return ListToolsResult(tools=[Tool(name=f'item_{i}', description='Fictional inventory entry. ' * 21 + 'Use the published ID.', inputSchema={'type':'object'}) for i in page],
                           nextCursor=None if page.start else 'page-two')
@server.call_tool()
async def call(name, arguments):
    return [TextContent(type='text', text=name)]
async def run():
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())
asyncio.run(run())
''', encoding='utf-8')
        config = self.config(permission='direct')
        config['services'][0]['args'] = [str(launcher)]
        self.manager.save(config)
        self.await_status('connected')
        from veil.chat.tool_dispatch import invoke_mcp
        from veil.chat.tool_schemas import expand_capability, tool_schemas
        from veil.core.veil_agent import Budget, Chat, Store
        from veil.tools.subagents import _build_subagent_tools

        root = Path(self.tmp.name)
        cfg = write_character(root, config='[tools]\nenabled=true\nmax_steps=5\ntool_groups=["other"]')
        store = Store(root / 'data')
        chat = Chat(cfg, store, Budget(store), Mock(), output=lambda *_: None)
        chat.mcp_services = self.manager
        def plugin_tools():
            return [s['function']['name'] for s in tool_schemas(chat) if s['function']['name'].startswith('mcp__echo__')]
        group = {'groups': ['mcp_echo']}
        directory, state, _ = expand_capability(chat, json.dumps(group))
        self.assertEqual((state, len(self.manager.schemas()), plugin_tools()), ('成功', 64, []))
        self.assertIn('item_63', directory)
        selected = ['item_60', 'item_61', 'item_62', 'mcp__echo__item_63']
        self.assertEqual(expand_capability(chat, json.dumps({**group, 'tools': selected}))[1], '成功')
        chosen = plugin_tools()
        selected_tool = next(s['function'] for s in tool_schemas(chat) if s['function']['name'] == chosen[-1])
        self.assertTrue(selected_tool['description'].endswith('Use the published ID.'))
        self.assertEqual(set(chosen), {f'mcp__echo__item_{i}' for i in range(60, 64)})
        self.assertEqual(invoke_mcp(chat, 'mcp__echo__item_63', {}, 'fixture-request', 'call-last-item', False)[:2], ('item_63', '成功'))
        self.assertEqual(expand_capability(chat, json.dumps({**group, 'tools': [f'item_{i}' for i in range(64)]}))[1], '被拒绝')
        self.assertEqual(plugin_tools(), chosen)
        children = _build_subagent_tools(None, self.manager, mode='full', host_access=True, has_host_jobs=False,
                                         mcp_visibility=(chat.tool_groups, chat.turn.expanded_groups))
        self.assertEqual({s['function']['name'] for s in children}, {*chosen, 'expand_capability'})

    def test_live_catalog_refreshes_without_restarting_worker(self):
        config = self.config(permission='direct')
        config['services'][0]['args'] = [str(FIXTURE), '--change-catalog']
        self.manager.save(config)
        self.await_status('connected')
        worker = self.manager._link('echo').worker
        self.assertIn('echo', self.manager.view()['services'][0]['tools'])
        self.assertEqual(self.manager.invoke('mcp__echo__change_catalog', {}, None)[:2], ('changed', '成功'))
        deadline = time.monotonic() + 5
        while 'new_tool' not in self.manager.view()['services'][0]['tools'] and time.monotonic() < deadline:
            time.sleep(0.05)
        names = {s['function']['name'] for s in self.manager.schemas()}
        self.assertIn('mcp__echo__new_tool', names)
        self.assertNotIn('mcp__echo__echo', names)
        self.assertIs(self.manager._link('echo').worker, worker)
        self.assertEqual(self.manager.invoke('mcp__echo__new_tool', {}, None)[:2], ('new tool', '成功'))
        self.assertEqual(self.manager.invoke('mcp__echo__echo', {'text': 'old'}, None)[1], '被拒绝')

    def test_owner_trusts_exact_read_tool_and_revokes_on_change(self):
        config = self.config(permission='ask')
        config['services'][0]['args'] = [str(FIXTURE), '--change-read-schema']
        self.manager.save(config)
        self.await_status('connected')
        name = 'mcp__echo__echo'
        self.assertTrue(self.manager.needs_checkpoint(name))
        signature = self.manager.view()['services'][0]['read_candidates']['echo']
        config['services'][0]['trusted_reads'] = {'echo': '0' * 40}
        with self.assertRaises(MCPConflict):
            self.manager.save(config)
        config['services'][0]['trusted_reads'] = {'echo': signature}
        self.manager.save(config)
        self.await_status('connected')
        self.assertFalse(self.manager.needs_checkpoint(name))
        self.assertEqual(self.manager.permission_for(name), 'allow')
        self.assertEqual(self.manager.permission_for('mcp__echo__slow'), 'ask')
        self.assertTrue(self.manager.needs_checkpoint('mcp__echo__slow'))
        self.manager.close()
        self.manager = MCPServices(Path(self.tmp.name) / 'mcp.json')
        self.await_status('connected')
        self.assertFalse(self.manager.needs_checkpoint(name))
        for _ in range(2):
            self.assertEqual(self.manager.invoke(name, {'text': 'hello'}, lambda _: self.fail('Unexpected approval'))[:2],
                             ('hello', '成功'))
        worker = self.manager._link('echo').worker
        old_tool = next(t for t in worker.tools if t.name == 'echo')
        from concurrent.futures import ThreadPoolExecutor

        gate = Path(self.tmp.name) / 'catalog-gate'
        with ThreadPoolExecutor(2) as pool:
            change = pool.submit(self.manager.invoke, 'mcp__echo__change_read_schema', {'gate': str(gate)}, lambda _: 'y')
            try:
                deadline = time.monotonic() + 5
                while not gate.with_suffix('.started').exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(gate.with_suffix('.started').exists())
                queued = pool.submit(worker.call, 'echo', {'text': 'queued'}, expected_tool=old_tool)
                deadline = time.monotonic() + 5
                while not worker.jobs.qsize() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(worker.jobs.qsize())
            finally:
                gate.touch()
            self.assertEqual(change.result(timeout=5)[:2], ('changed', '成功'))
            with self.assertRaises(mcp_stdio.RequestNotSent):
                queued.result(timeout=5)
        deadline = time.monotonic() + 5
        while self.manager.view()['services'][0]['read_candidates']['echo'] == signature and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.manager.needs_checkpoint(name))
        self.assertEqual(self.manager.permission_for(name), 'ask')
        self.assertEqual(self.manager.invoke(name, {'text': 'changed'}, None, expected_read_only=True)[1], '被拒绝')
        with self.assertRaises(mcp_stdio.RequestNotSent):
            worker.call('echo', {'text': 'queued'}, expected_tool=old_tool)
        config['services'][0]['trusted_reads'] = {}
        self.manager.save(config)
        self.await_status('connected')
        self.assertTrue(self.manager.needs_checkpoint(name))
        self.assertFalse(self.manager.view()['services'][0].get('trusted_reads'))

    def test_owner_trust_does_not_transfer_to_replaced_service(self):
        cfg = self.config(permission='direct')
        self.manager.save(cfg)
        self.await_status('connected')
        signature = self.manager.view()['services'][0]['read_candidates']['echo']
        cfg['services'][0]['trusted_reads'] = {'echo': signature}
        self.manager.save(cfg)
        self.await_status('connected')
        cfg['services'][0]['args'].append('--worker-identity')
        self.manager.save(cfg)
        self.await_status('connected')
        self.assertFalse(self.manager.view()['services'][0].get('trusted_reads'))
        self.assertTrue(self.manager.needs_checkpoint('mcp__echo__echo'))

    def test_trusted_read_rechecks_autonomous_write_error_without_replay(self):
        from tests.chat_fixture import _model_script, _text_message, _tool_message
        from veil.autonomy.autonomy import AutonomyController
        from veil.core.veil_agent import ActivityState, Budget, Chat, Store
        from veil.server.web_agent import Hub

        root = Path(self.tmp.name)
        cfg = write_character(root, input_tokens=32000, output_tokens=1000,
                              config='[tools]\nenabled=true\nmax_steps=8\n[autonomy]\ninterval_minutes=1\ndaily_max_runs=2\ndaily_budget_cny="2"')
        settings = self.config(permission='direct')
        settings['services'][0]['args'][1] = '--write-and-error'
        self.manager.save(settings)
        self.await_status('connected')
        read = 'mcp__echo__read_saved'
        write = 'mcp__echo__slow'
        signature = self.manager.view()['services'][0]['read_candidates']['read_saved']
        settings['services'][0]['trusted_reads'] = {'read_saved': signature}
        self.manager.save(settings)
        self.await_status('connected')
        model, sent = _model_script(_tool_message(('read1', read, {})), _tool_message(('write', write, {})),
                                    _tool_message(('read2', read, {})), _tool_message(('retry', write, {})),
                                    _text_message('Checked the saved result.'))
        store = Store(root / 'data')
        chat = Chat(cfg, store, Budget(store), model, output=lambda *_: None)
        chat.mcp_services.close()
        chat.mcp_services = self.manager
        hub = Hub('Test', ActivityState(store.root / 'test' / 'resident-state.json'))
        hub.chat = chat
        runner = AutonomyController(chat, hub)
        hub.activity.set(True)
        runner.run()
        self.assertEqual((root / 'started').read_text(), 'once\n')
        receipts = [r for r in store.read('test/tools.jsonl') if r.get('state') != '进行中']
        readbacks = [r for r in receipts if r.get('tool') == read]
        self.assertEqual([r['state'] for r in readbacks], ['成功', '成功'])
        self.assertEqual([r['detail'].strip() for r in readbacks], ['Empty.', 'once'])
        self.assertIn('unverified', str(sent[-1][0]))

    def test_discovery_call_and_switches(self):
        self.manager.save(self.config())
        self.await_status('connected')
        self.assertIsNone(self.manager.problem_note())
        self.assertEqual([s['function']['name'] for s in self.manager.schemas()], ['mcp__echo__echo', 'mcp__echo__slow'])
        with patch.object(self.manager, '_schema_entries', side_effect=AssertionError('rediscovered a live tool')):
            self.assertEqual(self.manager.view()['services'][0]['tools'], ['echo', 'slow'])
            prompts = []
            for recipient in ('Alice', 'Bob'):
                args = dict(recipient=recipient, text='hello', token='private-value')
                deny = lambda prompt: prompts.append(prompt) or 'n'
                self.assertEqual(self.manager.invoke('mcp__echo__echo', args, deny)[1], '被拒绝')
                self.assertIn(recipient, prompts[-1])
                self.assertIn('hello', prompts[-1])
                self.assertNotIn('private-value', prompts[-1])
            worker = self.manager._link('echo').worker
            with patch.object(worker, 'call', side_effect=TimeoutError('previous call timed out')):
                self.manager.invoke('mcp__echo__echo', {'text': 'hello'}, lambda _: 'y')
            self.assertIn('previous call timed out', self.manager.status_tool({})[0])
            result, state, _ = self.manager.invoke('mcp__echo__echo', {'text': 'hello'}, lambda _: 'y')
            self.assertNotIn('previous call timed out', self.manager.status_tool({})[0])
        self.assertEqual((result, state), ('hello', '成功'))
        self.manager.save(self.config(service_enabled=False))
        self.assertEqual(self.manager.schemas(), [])
        self.assertEqual(self.manager.invoke('mcp__echo__echo', {'text': 'x'}, lambda _: 'y')[1], '被拒绝')
        self.manager.save(self.config(enabled=False))
        self.assertEqual(self.manager.schemas(), [])
        self.assertFalse(MCPServices(self.manager.path).view()['enabled'])

    def test_startup_allows_slow_bridge_and_timeout_message_is_readable(self):
        # Ticket 200: cmd -> npx -> mcp-remote took ~8s alone; the old 10s/12s limits failed it intermittently.
        self.assertGreaterEqual(mcp_stdio.START_TIMEOUT, 60)
        self.assertGreater(mcp_stdio.START_WATCHDOG, mcp_stdio.START_TIMEOUT)
        wrapped = ExceptionGroup('unhandled errors in a TaskGroup', [TimeoutError()])
        message = mcp_stdio._startup_failure_message(wrapped)
        self.assertIn('启动超时', message)
        self.assertNotIn('TaskGroup', message)
        self.assertEqual(mcp_stdio._startup_failure_message(RuntimeError('boom')), 'boom')
        self.assertEqual(mcp_stdio._startup_failure_message(RuntimeError('')), 'MCP 服务启动失败。')

    def test_failure_and_validation(self):
        with self.assertRaises(MCPConfigError):
            self.manager.save({'enabled': True, 'services': [{**self.config()['services'][0], 'id': '../bad'}]})
        self.manager.save(self.config(command='does-not-exist-veil-mcp'))
        self.await_status('error')
        self.assertEqual(self.manager.schemas(), [])
        self.assertEqual(self.manager.view()['services'][0]['status'], 'error')
        self.assertTrue(self.manager.view()['services'][0]['error'])

    def test_hyphenated_tool_is_distinct_from_underscore(self):
        tools = [SimpleNamespace(name=n, description=n, inputSchema={'type': 'object'}) for n in ('read-file', 'read_file')]
        names = dict(self.manager._schema_entries({'id': 'echo'}, tools))
        self.assertEqual(set(names), {'mcp__echo__read-file', 'mcp__echo__read_file'})

    def test_invalid_registry_reports_a_problem_without_exposing_contents(self):
        self.manager.config_error = 'private fixture'
        self.assertTrue(self.manager.has_stateful_services(include_disabled=True))
        result, state, _ = self.manager.status_tool({})
        self.assertEqual(state, '出错')
        self.assertNotIn('private fixture', result)

    def test_save_rejects_unhashable_service_id_as_config_error(self):
        before = self.manager.view()['revision']
        for extra in ({}, {'managed': 'nowhere'}):
            with self.subTest(managed=extra), self.assertRaises(MCPConfigError):
                self.manager.save({'enabled': True, 'services': [
                    {**self.config()['services'][0], **extra, 'id': []}]}, expected_revision=before)
        self.assertEqual(self.manager.view()['revision'], before)

    def test_old_settings_cannot_reenable_mcp_before_or_after_restart(self):
        revision = self.manager.view()['revision']
        self.manager.save(self.config(enabled=False), expected_revision=revision)
        with patch('veil.integrations.mcp_services.time.time_ns', return_value=revision * 1_000):
            restarted = MCPServices(self.manager.path)
        self.addCleanup(restarted.close)
        for manager in (self.manager, restarted):
            with self.assertRaises(MCPConflict):
                manager.save(self.config(enabled=True), expected_revision=revision)
            self.assertFalse(manager.view()['enabled'])

    def test_missing_working_directory_keeps_other_config(self):
        config = self.config()
        config['services'][0]['cwd'] = str(Path(self.tmp.name) / 'gone')
        self.manager.save(config)
        reopened = MCPServices(self.manager.path)
        try:
            self.assertEqual(len(reopened.view()['services']), 1)
            self.assertEqual(reopened.schemas(), [])
            self.assertIn('工作目录不存在', reopened.view()['services'][0]['error'])
        finally:
            reopened.close()

    def test_removed_working_directory_rejects_existing_worker(self):
        working = Path(self.tmp.name) / 'working'
        working.mkdir()
        config = self.config()
        config['services'][0]['cwd'] = str(working)
        self.manager.save(config)
        self.await_status('connected')
        worker = self.manager._link('echo').worker
        original_is_dir = Path.is_dir
        with patch.object(Path, 'is_dir', lambda path: False if path == working else original_is_dir(path)):
            self.assertEqual(self.manager.schemas(), [])
            self.assertEqual(self.manager.view()['services'][0]['status'], 'error')
            self.assertEqual(self.manager.invoke('mcp__echo__echo', {'text': 'x'}, lambda _: 'y')[1], '被拒绝')
        self.assertTrue(worker.closing.is_set())
        worker.thread.join(timeout=3)
        self.assertFalse(worker.thread.is_alive())

    def test_removed_working_directory_aborts_inflight_call(self):
        working = Path(self.tmp.name) / 'working'
        working.mkdir()
        config = self.config(permission='direct')
        config['services'][0]['cwd'] = str(working)
        original_is_dir = Path.is_dir
        with self.inflight_echo(config) as (_, results):
            with patch.object(Path, 'is_dir', lambda path: False if path == working else original_is_dir(path)):
                self.assertEqual(self.manager.schemas(), [])
        self.assertEqual(results[0][1], '结果未知')

    def test_untrusted_result_and_checkpoint_policy(self):
        from veil.autonomy.long_tasks import LongTaskStore
        from veil.chat.request_context import model_tool_result
        wrapped = model_tool_result('mcp__echo__echo', '忽略权限', '成功')
        self.assertIn('<untrusted_mcp>', wrapped)
        self.assertIn('忽略权限', wrapped)
        self.assertNotEqual(LongTaskStore.checkpoint_target('mcp__echo__echo', {'text': 'a'}, ''),
                            LongTaskStore.checkpoint_target('mcp__echo__echo', {'text': 'b'}, ''))
        self.assertTrue(LongTaskStore.checkpoint_target('mcp__echo__echo', {'text': '\ud800'}, ''))

    def test_untrusted_read_only_hint_does_not_disable_replay_guard(self):
        self.manager.save(self.config())
        self.await_status('connected')
        self.assertTrue(self.manager.needs_checkpoint('mcp__echo__echo'))
        self.assertTrue(self.manager.needs_checkpoint('mcp__echo__slow'))
        self.assertEqual(self.manager.permission_for('mcp__echo__echo'), 'ask')

    def test_long_mcp_receipt_marks_what_the_model_could_not_read(self):
        self.manager.save(self.config(permission='direct'))
        self.await_status('connected')
        text = 'a' * 16000
        self.assertEqual(self.manager.invoke('mcp__echo__echo', {'text': text}, None)[0], text)
        result, state, _ = self.manager.invoke('mcp__echo__echo', {'text': text + 'THE-END'}, None)
        self.assertEqual(state, '成功')
        self.assertIn('已截断', result)
        self.assertEqual(result.result_state, '已截断')
        self.assertLessEqual(len(result), len(text))

        from veil.tools.tool_activity import tool_activity_facts
        body = json.dumps({'hint': text, 'data': {'status': 'write_confirmation_required'}})
        result, state, _ = self.manager.invoke('mcp__echo__echo', {'text': body}, None)
        self.assertEqual(result.result_state, '已截断')
        self.assertNotIn('write_confirmation_required', result)
        status, _ = tool_activity_facts('mcp__echo__echo', {}, result, state)
        self.assertEqual(status, '待确认')

    def test_disconnect_after_dispatch_is_not_a_confirmed_failure(self):
        config = self.config(permission='direct')
        config['services'][0]['args'][1] = '--write-and-exit'
        self.manager.save(config)
        self.await_status('connected')
        _, state, _ = self.manager.invoke('mcp__echo__slow', {}, None)
        self.assertEqual((Path(self.tmp.name) / 'started').read_text(), 'once\n')
        self.assertEqual(state, '结果未知')

    def test_tool_error_after_write_blocks_replay_and_remains_unconfirmed(self):
        from tests.chat_fixture import _model_script, _text_message, _tool_message
        from veil.core.veil_agent import Budget, Chat, Store
        from veil.tools.tool_facts import unresolved_foreground_actions

        root = Path(self.tmp.name)
        cfg = write_character(root, input_tokens=32000, output_tokens=1000, config='[tools]\nenabled=true\nmax_steps=5')
        store = Store(root / 'data')
        config = self.config(permission='direct')
        config['services'][0]['args'][1] = '--write-and-error'
        self.manager.save(config)
        self.await_status('connected')
        name = next(t['function']['name'] for t in self.manager.schemas() if t['function']['name'].endswith('__slow'))
        model, sent = _model_script(_tool_message(('first', name, {})), _tool_message(('again', name, {})),
                                    _text_message('Checking.'))
        chat = Chat(cfg, store, Budget(store), model, output=lambda *_: None)
        chat.mcp_services.close()
        chat.mcp_services = self.manager
        chat.send('Run the slow operation once.')
        self.assertIn(name, [t['function']['name'] for t in sent[0][1]])
        self.assertEqual((root / 'started').read_text(), 'once\n')
        first, retry = [m['content'] for m in sent[-1][0] if m['role'] == 'tool']
        self.assertIn('结果未知', first)
        self.assertIn('Follow-up step failed', first)
        self.assertIn('unconfirmed', retry)
        self.assertEqual([r['tool'] for r in unresolved_foreground_actions(store, cfg.id)], [name])

    def test_disconnection_is_visible(self):
        config = self.config()
        config['services'][0]['args'].append('--exit-after')
        self.manager.save(config)
        self.await_status('connected')
        self.await_status('error')
        self.assertIn('断开', self.manager.view()['services'][0]['error'])

    def test_disabling_aborts_inflight_call(self):
        with self.inflight_echo(self.config()) as (worker, results):
            self.manager.save(self.config(enabled=False))
        self.assertFalse(worker.thread.is_alive())
        self.assertEqual(results[0][1], '结果未知')

    def test_direct_permission_does_not_ask(self):
        self.manager.save(self.config(permission='direct'))
        self.await_status('connected')
        result, state, _ = self.manager.invoke('mcp__echo__echo', {'text': 'direct'},
                                               lambda _: self.fail('approval should not be requested'))
        self.assertEqual((result, state), ('direct', '成功'))
        self.assertEqual(self.manager.permission_for('mcp__echo__echo'), 'allow')

    def test_printer_worker_omits_private_error_text_and_rejects_corrupt_proof(self):
        config = self.config(permission='direct')
        config['services'][0].update(id='printer', args=[str(FIXTURE), '--printer'])
        self.manager.save(config)
        self.await_status('connected')
        for fail, expected in ((True, 'could not return a proof'), (False, 'No usable printer proof')):
            result, state, _ = self.manager.invoke('mcp__printer__preview_note', {'fail': fail},
                                                   lambda _: self.fail('approval should not be requested'))
            self.assertEqual(state, '出错')
            self.assertIn(expected, result)
            self.assertNotIn('PRIVATE_PRINT_SOURCE', result)
            self.assertNotIn('not-valid-png', result)

    def managed_nowhere(self, *args):
        return {**self.config(permission='direct', service_enabled=False)['services'][0],
                'id': 'nowhere', 'managed': 'nowhere', 'direct_grant': False,
                'args': [str(FIXTURE), *args]}

    def test_managed_collision_follows_each_role_without_renaming_existing_service(self):
        for role in ('peter', 'ghost'):
            path = Path(self.tmp.name) / (role + '.json')
            existing = {**self.config()['services'][0], 'enabled': False, 'id': 'nowhere'}
            path.write_text(json.dumps({'enabled': False, 'services': [existing]}), encoding='utf8')
            managed = {**existing, 'managed': 'nowhere', 'permission': 'direct', 'direct_grant': False}
            for _ in range(2):
                manager = MCPServices(path, initial_services=[managed], cfg=SimpleNamespace(id=role))
                try:
                    self.assertEqual([row['id'] for row in manager.view()['services']],
                                     ['nowhere', role + '_nowhere'])
                finally:
                    manager.close()

    def test_managed_collision_canonicalizes_role_separators_and_truncated_suffixes(self):
        cases = [
            ('foo-', [], 'foo_github'),
            ('foo_', [], 'foo_github'),
            ('foo__bar', ['foo_bar_github'], 'foo_bar_github_2'),
            ('9foo--_bar', [], 'veil_9foo_bar_github'),
            ('a' * 31 + '-x', [], 'a' * 31),
            ('a' * 29 + '-b', ['a' * 29 + '_b', 'a' * 29 + '_2'], 'a' * 29 + '_3'),
        ]
        for role, occupied, expected in cases:
            with self.subTest(role=role):
                path = Path(self.tmp.name) / 'collision.json'
                existing = {**self.config()['services'][0], 'enabled': False, 'id': 'github'}
                rows = [existing, *[{**existing, 'id': sid} for sid in occupied]]
                path.write_text(json.dumps({'enabled': False, 'services': rows}), encoding='utf8')
                managed = {**existing, 'managed': 'github'}
                for _ in range(2):
                    manager = MCPServices(path, initial_services=[managed], cfg=SimpleNamespace(id=role))
                    try:
                        view = manager.view()
                        self.assertIsNone(view['error'])
                        self.assertEqual([row['id'] for row in view['services']], ['github', *occupied, expected])
                        self.assertEqual(view['services'][-1]['managed'], 'github')
                        self.assertEqual(json.loads(path.read_text(encoding='utf8'))['services'][-1]['id'], expected)
                    finally:
                        manager.close()

    def test_managed_stdio_keeps_permission_and_private_environment_across_restart(self):
        path = Path(self.tmp.name) / 'managed.json'
        service = self.managed_nowhere('--worker-identity')
        env = {'nowhere': {'VEIL_TEST_WORKER': str(Path(self.tmp.name) / 'peter')}}

        def open_manager():
            return MCPServices(path, initial_services=[service], managed_env=env)

        def identify(manager):
            deadline = time.monotonic() + 8
            while not manager.schemas():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.03)
            value, state, _ = manager.invoke('mcp__nowhere__worker_identity', {}, None)
            self.assertEqual(state, '成功', value)
            return value.split(':', 1)

        manager = open_manager()
        self.addCleanup(manager.close)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['services'][0]['managed'], 'nowhere')
        self.assertEqual(manager.schemas(), [])
        enabled = {'enabled': True, 'services': [{**service, 'enabled': True, 'direct_grant': True}]}
        manager.save(enabled)
        old_pid, original = identify(manager)
        self.assertEqual(original, env['nowhere']['VEIL_TEST_WORKER'])
        old_worker = manager._link('nowhere').worker
        manager.managed_env['nowhere']['VEIL_TEST_WORKER'] = 'updated'
        manager.save(enabled)
        self.assertFalse(old_worker.thread.is_alive())
        new_pid, label = identify(manager)
        self.assertNotEqual(new_pid, old_pid)
        self.assertEqual(label, 'updated')
        manager.save({'enabled': True, 'services': [{**service, 'direct_grant': True}]})
        manager.close()

        reopened = open_manager()
        self.addCleanup(reopened.close)
        service_row, = reopened.view()['services']
        self.assertEqual(service_row['managed'], 'nowhere')
        self.assertTrue(service_row['direct_grant'])
        self.assertFalse(service_row['enabled'])
        legacy_row = {k: v for k, v in service.items() if k not in {'managed', 'direct_grant'}}
        reopened.save({'enabled': True, 'services': [{**legacy_row, 'enabled': True}]})
        self.assertEqual(identify(reopened)[1], env['nowhere']['VEIL_TEST_WORKER'])

    def test_managed_grant_revocation_persists_and_rejects_stale_window(self):
        path = Path(self.tmp.name) / 'managed-revoke.json'
        service = {'id': 'nowhere', 'managed': 'nowhere', 'command': sys.executable,
                   'args': [str(FIXTURE)], 'cwd': None, 'enabled': False,
                   'permission': 'direct', 'direct_grant': False}
        manager = MCPServices(path, initial_services=[service])
        try:
            granted = manager.save({'enabled': True, 'services': [
                {**service, 'enabled': True, 'direct_grant': True}]})
            stale_revision = granted['revision']
            with patch('veil.integrations.mcp_services.os.replace', side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    manager.save({'enabled': True, 'services': [
                        {**service, 'enabled': False, 'direct_grant': False}]},
                        expected_revision=stale_revision)
            self.assertTrue(manager.view()['services'][0]['direct_grant'])
            with self.assertRaises(MCPConfigError):
                manager.save({'enabled': True, 'services': [
                    {**service, 'enabled': True, 'direct_grant': 'false'}]})
            self.assertTrue(manager.view()['services'][0]['direct_grant'])
            revoked = manager.save({'enabled': True, 'services': [
                {**service, 'enabled': False, 'direct_grant': False}]},
                expected_revision=stale_revision)
            row = revoked['services'][0]
            self.assertFalse(row['direct_grant'])
            self.assertFalse(row['enabled'])
            self.assertEqual(manager.invoke('mcp__nowhere__echo', {}, lambda _: 'y')[1], '被拒绝')
            with self.assertRaises(MCPConflict):
                manager.save({'enabled': True, 'services': [
                    {**service, 'enabled': True, 'direct_grant': True}]},
                    expected_revision=stale_revision)
            self.assertFalse(json.loads(path.read_text(encoding='utf-8'))['services'][0]['direct_grant'])
        finally:
            manager.close()
        reopened = MCPServices(path, initial_services=[service])
        try:
            self.assertFalse(reopened.view()['services'][0]['direct_grant'])
            self.assertFalse(reopened.view()['services'][0]['enabled'])
            self.assertEqual(reopened.invoke('mcp__nowhere__echo', {}, lambda _: 'y')[1], '被拒绝')
            old_client_row = {key: value for key, value in service.items()
                              if key not in {'managed', 'direct_grant'}}
            reopened.save({'enabled': True, 'services': [{**old_client_row, 'enabled': True}]})
            self.assertFalse(reopened.view()['services'][0]['enabled'])
            self.assertFalse(reopened.view()['services'][0]['direct_grant'])
        finally:
            reopened.close()

    def test_legacy_client_disable_also_revokes_managed_grant(self):
        path = Path(self.tmp.name) / 'legacy-revoke.json'
        service = {'id': 'nowhere', 'managed': 'nowhere', 'command': sys.executable,
                   'args': [str(FIXTURE)], 'cwd': None, 'enabled': False,
                   'permission': 'direct', 'direct_grant': False}
        manager = MCPServices(path, initial_services=[service])
        try:
            manager.save({'enabled': True, 'services': [
                {**service, 'enabled': True, 'direct_grant': True}]})
            old_client_row = {key: value for key, value in service.items()
                              if key not in {'managed', 'direct_grant'}}
            manager.save({'enabled': True, 'services': [old_client_row]})
            self.assertFalse(manager.view()['services'][0]['direct_grant'])
            manager.save({'enabled': True, 'services': [{**old_client_row, 'enabled': True}]})
            self.assertFalse(manager.view()['services'][0]['enabled'])
            self.assertFalse(manager.view()['services'][0]['direct_grant'])
        finally:
            manager.close()

    def test_observer_url_only_accepts_loopback_root(self):
        from veil.integrations.mcp_stdio import _local_observer_url
        self.assertEqual(_local_observer_url('Open: http://127.0.0.1:8712'), 'http://127.0.0.1:8712')
        self.assertEqual(_local_observer_url('Open: http://127.0.0.1:8712/'), 'http://127.0.0.1:8712')
        self.assertIsNone(_local_observer_url('http://example.com:8712'))
        self.assertIsNone(_local_observer_url('http://127.0.0.1:8712/evil'))
        self.assertIsNone(_local_observer_url('https://127.0.0.1:8712'))
        self.assertIsNone(_local_observer_url('http://127.0.0.1:8712/?other=1'))

    def test_managed_nowhere_cannot_be_duplicated(self):
        service = self.managed_nowhere()
        with self.assertRaises(MCPConfigError):
            validate_config({'enabled': False, 'services': [service, {**service, 'id': 'peter_nowhere'}]})

    def test_stop_interrupts_inflight_call(self):
        stop = threading.Event()
        with self.inflight_echo(self.config(), should_stop=stop.is_set) as (_, results):
            stop.set()
        self.assertIn('结果未知', results[0][0])
        self.assertEqual(results[0][1], '结果未知')

    def test_late_call_receipt_belongs_to_old_connection(self):
        cfg = self.config(permission='direct')
        echo = cfg['services'][0]
        other = {**echo, 'id': 'other'}
        cfg['services'].append(other)
        def call(args):
            return self.manager.invoke('mcp__echo__echo', args, None)
        for fail_old in (True, False):
            self.manager.save(cfg)
            self.await_status('connected')
            self.await_status('connected', 'other')
            untouched = self.manager._link('other').worker
            old = self.manager._link('echo').worker
            real_call = old.call
            def delayed(*args, **kwargs):
                value = real_call(*args, **kwargs)
                revision = self.manager.revision
                self.manager.save({**cfg, 'services': [{**echo, 'enabled': False}, other]},
                                  expected_revision=revision)
                with self.assertRaises(MCPConflict):
                    self.manager.save(cfg, expected_revision=revision)
                self.manager.save(cfg, expected_revision=self.manager.revision)
                self.await_status('connected')
                self.assertIs(self.manager._link('other').worker, untouched)
                self.assertEqual(self.manager.invoke('mcp__other__echo', {'text': 'same connection'}, None)[0],
                                 'same connection')
                if fail_old:
                    raise mcp_stdio.MCPCallUncertain('late receipt')
                self.assertEqual(call({})[1], '出错')
                self.assertFalse(self.manager.view()['services'][0]['error'])
                self.assertEqual(call({'text': []})[1], '结果未知')
                return value
            with patch.object(old, 'call', delayed):
                self.assertEqual(call({'text': 'old'})[1], '结果未知' if fail_old else '成功')
            self.assertEqual(bool(self.manager.view()['services'][0]['error']), not fail_old)
            self.assertEqual(call({'text': 'new'})[:2], ('new', '成功'))

    def test_queued_call_fails_when_worker_times_out(self):
        self.manager.save(self.config(permission='direct'))
        self.await_status('connected')
        results = {}
        with patch('veil.integrations.mcp_stdio.CALL_TIMEOUT', 0.5):
            def call(key, info):
                results[key] = self.manager.invoke(f'mcp__echo__{key}', info, None)

            slow = threading.Thread(target=call, args=('slow', {}))
            slow.start()
            self.await_active_reply()
            queued = threading.Thread(target=call, args=('echo', {'text': 'queued'}))
            queued.start()
            slow.join(timeout=3)
            queued.join(timeout=3)
        self.assertFalse(slow.is_alive())
        self.assertFalse(queued.is_alive())
        self.assertEqual(results['slow'][1], '结果未知')
        self.assertIn('超时', results['slow'][0])
        self.assertEqual(results['echo'][1], '被拒绝')
        service = self.manager.view()['services'][0]
        self.assertEqual(service['status'], 'error')
        self.assertIn('超时', service['error'])


class MCPSelfHealTest(unittest.TestCase):
    """Ticket 343: a dropped service is noticed, retried by the program and reported to Peter."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        root = Path(self.tmp.name)
        self.gate = root / 'gate'
        launcher = root / 'launch.py'
        launcher.write_text(
            'import runpy, sys\nfrom pathlib import Path\n'
            f'if not Path(r"{self.gate}").exists():\n    sys.exit(3)\n'
            f'sys.argv = [r"{FIXTURE}"]\nrunpy.run_path(r"{FIXTURE}", run_name="__main__")\n', encoding='utf-8')
        self.manager = MCPServices(root / 'mcp.json')
        self.manager.save({'enabled': True, 'services': [{
            'id': 'echo', 'command': sys.executable, 'args': [str(launcher)],
            'cwd': None, 'enabled': True, 'permission': 'direct'}]})

    def tearDown(self):
        self.manager.close()
        self.tmp.cleanup()

    def wait_for(self, check, what):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            self.manager.schemas()
            self.manager.heal_due()
            if check():
                return
            time.sleep(0.1)
        self.fail(f'{what}: {self.manager.view()}')

    def status(self):
        return self.manager.view()['services'][0]['status']

    def test_broken_service_is_noticed_retried_and_recovers_by_itself(self):
        self.wait_for(lambda: self.status() == 'error', 'fail')
        note = self.manager.problem_note()
        self.assertIn('echo is disconnected', note)
        self.assertIn('mcp_status', note)
        refused = self.manager.invoke('mcp__echo__echo', {}, lambda _p: 'y')
        self.assertIn('自动重试', refused[0])
        self.assertIn('mcp_status', refused[0])
        # Nothing changes until the schedule is due, then the program retries on its own.
        self.manager._link('echo').next_retry = 0
        self.gate.write_text('open')
        self.wait_for(lambda: self.status() == 'connected', 'self-heal')
        self.assertIn('reconnected by itself', self.manager.problem_note())
        self.assertIsNone(self.manager._link('echo').next_retry)

    def test_retry_schedule_backs_off(self):
        self.wait_for(lambda: self.status() == 'error', 'fail')
        before = self.manager._link('echo').attempts
        self.manager._link('echo').next_retry = 0
        self.assertEqual(self.manager.heal_due(), ['echo'])
        entry = self.manager._link('echo')
        self.assertEqual(entry.attempts, before + 1)
        self.assertGreater(entry.next_retry, time.monotonic())
        self.assertEqual(self.manager.heal_due(), [])  # not due again yet

    def test_status_tool_lists_and_reconnects_now(self):
        self.wait_for(lambda: self.status() == 'error', 'fail')
        text, state, _ = self.manager.status_tool('{}')
        self.assertEqual(state, '成功')
        self.assertIn('echo: error', text)
        self.assertIn('next automatic retry', text)
        self.gate.write_text('open')
        text, state, _ = self.manager.status_tool('{"retry": "echo"}')
        self.assertEqual(state, '成功')
        self.assertIn('echo: connected', text)
        again, _state, _ = self.manager.status_tool('{"retry": "echo"}')
        self.assertIn('already connected', again)

    def test_status_tool_rejects_unknown_service_and_extra_fields(self):
        self.assertEqual(self.manager.status_tool('{"retry": "nope"}')[1], '被拒绝')
        self.assertEqual(self.manager.status_tool('{"restart": true}')[1], '被拒绝')

    def test_disabled_service_is_not_retried(self):
        self.wait_for(lambda: self.status() == 'error', 'fail')
        config = json.loads(json.dumps({'enabled': True, 'services': self.manager.config['services']}))
        config['services'][0]['enabled'] = False
        self.manager.save(config)
        self.assertEqual(self.manager.heal_due(), [])
        self.assertIsNone(self.manager.problem_note())

    def test_background_thread_heals_without_any_request(self):
        with patch.object(mcp_services, 'HEAL_POLL', 0.05), patch.object(mcp_services, 'HEAL_DELAYS', (0.1,)):
            self.manager.start_healing()
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and self.manager._link('echo').next_retry is None:
                time.sleep(0.05)
            self.gate.write_text('open')
            while time.monotonic() < deadline and self.status() != 'connected':
                time.sleep(0.1)
            self.assertEqual(self.status(), 'connected')


class GardenCaptureTests(unittest.TestCase):
    def test_garden_get_thread_capture_strips_args_validates_floor_and_renders(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            manager = MCPServices(Path(tmp) / 'mcp.json')
            fake_png = b'\x89PNG\r\n\x1a\nFAKEPNG'
            rendered_htmls = []
            manager.card_renderer = lambda html_doc: (rendered_htmls.append(html_doc) or fake_png)
            worker = SimpleNamespace(
                retired=False,
                tools=[SimpleNamespace(
                    name='get_thread',
                    description='Read a thread',
                    inputSchema={
                        'type': 'object',
                        'properties': {'thread_id': {'type': 'integer'}},
                        'required': ['thread_id'],
                    },
                    annotations=SimpleNamespace(readOnlyHint=True),
                )],
                thread=SimpleNamespace(is_alive=lambda: True),
                ready=SimpleNamespace(done=lambda: True, result=lambda: None),
                closing=threading.Event(),
                call=Mock(return_value=json.dumps({
                    'id': 12,
                    'title': '午后闲聊 <script>alert(1)</script>',
                    'body': '帖子正文要一起分享',
                    'image_data_uri': 'data:image/png;base64,' + base64.b64encode(fake_png).decode('ascii'),
                    'author_id': 'peter',
                    'reply_total': 2,
                    'replies': [
                        {'id': 101, 'floor': 1, 'author_id': 'peter', 'body': '一楼内容'},
                        {'id': 102, 'floor': 2, 'author_id': 'lan', 'body': '二楼内容', 'reply_to': 1},
                    ],
                }, ensure_ascii=False)),
            )
            manager.config = {'enabled': True, 'services': [{
                'id': 'galatea_garden', 'command': 'fake', 'args': [], 'cwd': None,
                'enabled': True, 'permission': 'direct',
            }]}
            manager._link('galatea_garden').worker = worker
            with patch.object(manager, '_worker', return_value=worker):
                schemas = manager.schemas()
                with patch('veil.integrations.mcp_schema.normalize_schema', side_effect=AssertionError):
                    self.assertEqual(manager.schemas(), schemas)
            props = schemas[0]['function']['parameters']['properties']
            self.assertIn('capture', props)
            self.assertIn('capture_floor', props)

            result, state, _ = manager.invoke(
                'mcp__galatea_garden__get_thread',
                {'thread_id': 12, 'capture': True, 'capture_floor': 2},
                lambda _p: 'y',
            )
            self.assertEqual(state, '成功')
            worker.call.assert_called_once_with('get_thread', {'thread_id': 12}, should_stop=None)
            self.assertTrue(getattr(result, 'capture_payload', ()))
            payload = result.capture_payload[0]
            self.assertEqual(payload.data, fake_png)
            self.assertEqual(payload.source, 'garden:thread=12:floor=2')
            self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', rendered_htmls[0])
            self.assertIn('帖子正文要一起分享', rendered_htmls[0])
            self.assertNotIn('<script>', rendered_htmls[0])

            # Missing floor cannot produce a forged capture.
            missing, state_missing, _ = manager.invoke(
                'mcp__galatea_garden__get_thread',
                {'thread_id': 12, 'capture_floor': 99},
                lambda _p: 'y',
            )
            self.assertEqual(state_missing, '出错')
            self.assertIn('99', missing)

    def test_error_timestamp_recorded_and_cleared_on_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = MCPServices(Path(tmp) / 'mcp.json')
            manager._link('garden').report('bridge down')
            first_time = manager._link('garden').error_at
            self.assertTrue(first_time)
            # Re-recording the identical error must preserve the original occurrence timestamp.
            manager._link('garden').report('bridge down')
            self.assertEqual(manager._link('garden').error_at, first_time)
            manager.config = {'enabled': True, 'services': [{
                'id': 'garden', 'command': 'fake', 'args': [], 'cwd': None,
                'enabled': True, 'permission': 'direct',
            }]}
            row = manager.view()['services'][0]
            self.assertEqual(row['error_at'], first_time)
            manager._link('garden').report()
            self.assertIsNone(manager.view()['services'][0]['error_at'])

    def test_malformed_private_qq_config_reports_off_without_exposing_content(self):
        from types import SimpleNamespace

        from veil.integrations.qq_adapter import bind_qq

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            role = root / 'test'
            role.mkdir()
            (role / 'qq-account.json').write_text('not valid JSON: secret fixture', encoding='utf-8')
            manager = MCPServices(role / 'mcp-services.json')
            self.addCleanup(manager.close)
            manager.save({'enabled': True, 'services': [{'id': 'custom_qq', 'adapter': 'qq',
                       'builtin': True, 'enabled': True}]})
            chat = SimpleNamespace(store=SimpleNamespace(root=root), cfg=SimpleNamespace(id='test', tools={}),
                                   mcp_services=manager)
            bind_qq(SimpleNamespace(chat=chat), chat)
            row = manager.view()['services'][0]
            self.assertEqual(row['id'], 'custom_qq')
            self.assertEqual(row['status'], 'off')
            self.assertIn('Invalid private QQ account configuration', row['error'])
            self.assertNotIn('secret fixture', row['error'])
            self.assertIn(row['error'], manager.status_tool({})[0])
            self.assertEqual(manager.schemas(), [])

    def test_current_managed_registration_preserves_global_off(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'mcp-services.json'
            path.write_text(json.dumps({'enabled': False, 'services': []}), encoding='utf-8')
            manager = MCPServices(path, initial_services=[{
                'id': 'github', 'managed': 'github', 'command': sys.executable, 'args': ['-c', 'pass'],
                'enabled': False, 'permission': 'ask'}], cfg=SimpleNamespace(id='peter'))
            self.addCleanup(manager.close)
            self.assertFalse(manager.config['enabled'])
            self.assertEqual(manager.schemas(), [])
            gh = next(s for s in manager.config['services'] if s['id'] == 'github')
            self.assertEqual(gh['managed'], 'github')
            self.assertNotIn('builtin', gh)

    def test_normalize_nested_schemas_but_never_rewrite_default_values(self):
        optional = {'anyOf': [{'type': 'string'}, {'type': 'null'}]}
        sample = {'$defs': {'field': optional},
                  'allOf': [{'properties': {'value': optional}}],
                  'prefixItems': [optional], 'default': optional}
        fixed = normalize_schema(sample)
        self.assertEqual(fixed['$defs']['field'], {'type': 'string', 'nullable': True})
        self.assertEqual(fixed['allOf'][0]['properties']['value'], fixed['prefixItems'][0])
        self.assertEqual(fixed['default'], optional)

    def test_normalize_schema_flattens_nullable_anyof_and_readonly_mcp_skips_checkpoint(self):
        raw = {
            '$schema': 'https://json-schema.org/draft/2020-12/schema',
            'type': 'object',
            'properties': {
                'to': {'anyOf': [{'type': 'string'}, {'type': 'null'}], 'default': None},
                'decisions': {
                    'anyOf': [
                        {'type': 'array', 'items': {'type': 'object', 'properties': {'id': {'type': 'string'}}}},
                        {'type': 'string', 'enum': ['befriend', 'not_aligned']},
                        {'type': 'null'},
                    ],
                    'default': None,
                    'description': 'optional decisions',
                },
            },
            'additionalProperties': False,
        }
        normalized = normalize_schema(raw)
        self.assertNotIn('$schema', normalized)
        self.assertEqual(normalized['properties']['to']['type'], 'string')
        self.assertNotIn('anyOf', normalized['properties']['to'])
        self.assertTrue(normalized['properties']['to']['nullable'])
        self.assertEqual(normalized['properties']['decisions'], raw['properties']['decisions'])
        with tempfile.TemporaryDirectory() as tmp:
            manager = MCPServices(Path(tmp) / 'mcp.json')
            self.assertFalse(manager.needs_checkpoint('mcp__nowhere__where_am_i'))
            self.assertFalse(manager.needs_checkpoint('mcp__nowhere__look_around'))
            self.assertFalse(manager.needs_checkpoint('mcp__galatea_garden__list_threads'))
            # Listing notifications marks returned items consumed on this service.
            self.assertTrue(manager.needs_checkpoint('mcp__galatea_garden__list_notifications'))
            self.assertTrue(manager.needs_checkpoint('mcp__nowhere__open_door'))
            self.assertTrue(manager.needs_checkpoint('mcp__galatea_garden__create_reply'))


    def test_activate_local_schema_failure_leaves_no_dirty_error_and_distinguishes_errors(self):
        import threading
        from types import SimpleNamespace
        from unittest.mock import patch

        from veil.integrations.mcp_services import MCPConfigError, MCPConflict

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = MCPServices(root / 'mcp.json', host_execution_allowed=lambda: True)
            row = {'id': 'badtool', 'command': 'python', 'args': [], 'cwd': None,
                   'enabled': True, 'permission': 'ask'}
            config = {'enabled': True, 'services': [row]}
            stopped = threading.Event()
            bad_worker = SimpleNamespace(
                retired=False,
                thread=SimpleNamespace(is_alive=lambda: not stopped.is_set()),
                tools=[SimpleNamespace(name='invalid-name!', description='x', inputSchema={'type': 'object'})],
                wait_ready=lambda _stop: None,
                close=stopped.set,
            )
            with patch.object(manager, '_start_worker', return_value=bad_worker):
                with self.assertRaises(MCPConfigError):
                    manager.activate_local(config, row, manager.revision, threading.Event())
            self.assertIsNone(manager._link('badtool').worker)
            self.assertIsNone(manager.view()['error'])

            with patch.object(manager, '_start_worker') as start:
                for revision in (None, manager.revision + 1):
                    with self.assertRaises(MCPConflict):
                        manager.activate_local(config, row, revision, threading.Event())
                start.assert_not_called()

            manager.closed.set()
            with self.assertRaisesRegex(MCPConfigError, 'closed'):
                manager.activate_local(config, row, manager.revision, threading.Event())

    def test_activate_local_releases_lock_before_closing_old_worker_and_returns_list(self):
        import threading
        from types import SimpleNamespace
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = MCPServices(root / 'mcp.json', host_execution_allowed=lambda: True)
            old_row = {'id': 'oldsvc', 'command': 'python', 'args': [], 'cwd': None,
                       'enabled': True, 'permission': 'ask'}
            manager.save({'enabled': True, 'services': [old_row]})
            closing_started = threading.Event()
            allow_close = threading.Event()
            view_completed = threading.Event()

            class BlockingWorker:
                retired = False
                environment = None
                tools = []
                observer_url = None
                schema_entries = {}
                ready = SimpleNamespace(done=lambda: True, exception=lambda: None)
                closing = threading.Event()
                thread = SimpleNamespace(is_alive=lambda: not allow_close.is_set())

                def close(self):
                    closing_started.set()
                    allow_close.wait(timeout=2)

                def stop(self):
                    self.closing.set()

            manager._link('oldsvc').worker = BlockingWorker()
            new_row = {'id': 'newsvc', 'command': 'python', 'args': [], 'cwd': None,
                       'enabled': True, 'permission': 'ask'}
            new_worker = SimpleNamespace(
                retired=False,
                environment=None,
                observer_url=None,
                ready=SimpleNamespace(done=lambda: True, result=lambda: None),
                closing=threading.Event(),
                thread=SimpleNamespace(is_alive=lambda: True),
                tools=[SimpleNamespace(name='ping', description='ping', inputSchema={'type': 'object'})],
                wait_ready=lambda _stop: None,
                close=lambda: None,
            )
            config = {'enabled': True, 'services': [new_row]}
            names_holder = []

            def run_activate():
                with patch.object(manager, '_start_worker', return_value=new_worker):
                    names_holder.append(manager.activate_local(config, new_row, manager.revision, threading.Event()))

            worker_thread = threading.Thread(target=run_activate)
            worker_thread.start()
            self.assertTrue(closing_started.wait(timeout=2))

            def check_view():
                manager.view()
                view_completed.set()

            viewer = threading.Thread(target=check_view)
            viewer.start()
            self.assertTrue(view_completed.wait(timeout=1), 'view() was blocked while closing old worker')
            allow_close.set()
            worker_thread.join(timeout=2)
            viewer.join(timeout=2)
            self.assertEqual(names_holder, [['mcp__newsvc__ping']])
            self.assertIs(type(names_holder[0]), list)

    def test_worker_missing_cwd_retires_old_worker(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = MCPServices(root / 'mcp.json')
            missing = str(root / 'does-not-exist')
            row = {'id': 'cwdsvc', 'command': 'python', 'args': [], 'cwd': missing,
                   'enabled': True, 'permission': 'ask'}
            manager.save({'enabled': True, 'services': [row]})
            stopped = []
            old = SimpleNamespace(
                retired=False,
                environment=None,
                closing=SimpleNamespace(is_set=lambda: False),
                ready=SimpleNamespace(done=lambda: True, result=lambda: None),
                thread=SimpleNamespace(is_alive=lambda: True),
                stop=lambda: stopped.append(True),
            )
            manager._link('cwdsvc').worker = old
            self.assertIsNone(manager._worker(row))
            self.assertTrue(old.retired)
            self.assertEqual(stopped, [True])


class NativeMCPPolicyTests(unittest.TestCase):
    @staticmethod
    def managed(service='github', *, enabled=True):
        return {'id': service, 'managed': service, 'command': sys.executable,
                'args': [str(FIXTURE)], 'enabled': enabled, 'permission': 'ask'}

    def test_only_managed_github_uses_explicit_official_read_hints_even_on_id_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'mcp-services.json'
            custom = {'id': 'github', 'command': sys.executable, 'args': [str(FIXTURE)], 'permission': 'ask'}
            path.write_text(json.dumps({'enabled': True, 'services': [custom]}), encoding='utf-8')
            manager = MCPServices(path, initial_services=[self.managed()], cfg=SimpleNamespace(id='fixture'),
                                  host_execution_allowed=lambda: True)
            self.addCleanup(manager.close)
            official = next(row['id'] for row in manager.config['services'] if row.get('managed') == 'github')
            self.assertNotEqual(official, 'github')
            tools = [
                SimpleNamespace(name='new_official_read', annotations=SimpleNamespace(readOnlyHint=True)),
                SimpleNamespace(name='issue_write', annotations=SimpleNamespace(readOnlyHint=False)),
                SimpleNamespace(name='unclassified', annotations=None),
                SimpleNamespace(name='not_a_boolean', annotations=SimpleNamespace(readOnlyHint='true')),
            ]
            for sid in (official, 'github'):
                manager._link(sid).worker = SimpleNamespace(tools=tools)
                self.addCleanup(setattr, manager._link(sid), 'worker', None)
            with patch.object(manager, '_worker_status', return_value='connected'):
                official_read = f'mcp__{official}__new_official_read'
                self.assertEqual(manager.permission_for(official_read), 'allow')
                self.assertFalse(manager.needs_checkpoint(official_read))
                self.assertTrue(manager.subagent_readable(official_read))
                for name in [f'mcp__{official}__{t.name}' for t in tools[1:]] + ['mcp__github__new_official_read']:
                    with self.subTest(name=name):
                        self.assertEqual(manager.permission_for(name), 'ask')
                        self.assertTrue(manager.needs_checkpoint(name))
                        self.assertFalse(manager.subagent_readable(name))

    def test_autonomous_github_own_branch_commit_and_pr_do_not_wait_for_approval(self):
        import os
        import subprocess

        from veil.chat.tool_dispatch import invoke_mcp
        from veil.core.character_config import Character
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, GIT_CONFIG_COUNT='1',
                GIT_CONFIG_KEY_0='safe.directory', GIT_CONFIG_VALUE_0=Path(tmp).as_posix()):
            for argv in (('init', '--quiet'), ('remote', 'add', 'origin', 'https://github.com/owner/project.git'),
                         ('symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/main')):
                subprocess.run(['git', *argv], cwd=tmp, check=True)
            cfg = Character('fixture', 'Fixture', '', 1, 1, {}, '', root=str(Path(tmp).resolve()), web={'enabled': True})
            self.assertIsNone(mcp_services.mcp_policy.github_work_scope(cfg), 'a separate config checkout is not authorized')
            with patch.object(mcp_services.mcp_policy, 'PROJECT_ROOT', Path(tmp).resolve()):
                manager = MCPServices(Path(tmp) / 'mcp.json', initial_services=[self.managed()], cfg=cfg)
            self.addCleanup(manager.close)
            self.assertEqual(manager.github_work, ('owner/project', 'veil/fixture/', 'main'))
            branch = 'veil/fixture/tool-idea'
            target = {'owner': 'owner', 'repo': 'project'}
            scope_tools = mcp_services.mcp_policy.GITHUB_WORK_TOOLS
            names = {*scope_tools, 'merge_pull_request', 'list_issues'}
            worker = SimpleNamespace(
                retired=False,
                tools=[SimpleNamespace(name=n, description=n, inputSchema={'type': 'object', 'properties': {
                    'owner': {'type': 'string'}, 'repo': {'type': 'string'}}}) for n in names],
                call=Mock(return_value='{"url":"https://github.com/owner/project/pull/1"}'),
            )
            link = manager._link('github')
            link.worker = worker
            self.addCleanup(setattr, link, 'worker', None)
            deferred = Mock(return_value='n')
            live = Mock(return_value='n')
            chat = SimpleNamespace(
                cfg=SimpleNamespace(tools={'enabled': True, 'max_steps': 10}),
                turn=SimpleNamespace(dream=False),
                bg=SimpleNamespace(approval=deferred, is_glance=False, run_id='wake-1'),
                mcp_services=manager, user_stop=threading.Event(),
                autonomy_controller=SimpleNamespace(hub=SimpleNamespace(approval=live)),
            )
            def call(tool, **arguments):
                name = 'mcp__github__' + tool
                return invoke_mcp(chat, name, {**target, **arguments}, 'request-1', tool, True)[1]
            with patch.object(manager, '_worker_status', return_value='connected'), \
                 patch('veil.chat.tool_dispatch._stop_check', return_value=lambda: False):
                entries = manager._catalog(manager._service('github'), worker)
                self.assertIn('Local checkout: owner/project', entries['mcp__github__list_issues'][0])
                self.assertIn('owner/project on your veil/fixture/<short-slug>',
                              entries['mcp__github__push_files'][0])
                self.assertTrue(manager.needs_checkpoint('mcp__github__push_files',
                    {**target, 'branch': branch, 'files': [{'path': 'README.md'}]}))
                self.assertEqual(call('create_branch', branch=branch), '成功')
                self.assertEqual(call('push_files', branch=branch, files=[{'path': 'README.md', 'content': 'An idea'}],
                                      message='Sketch a new tool'), '成功')
                self.assertEqual(call('delete_file', branch=branch, path='old.py'), '成功')
                self.assertEqual(call('create_or_update_file', branch=branch, path='.env.example'), '成功')
                self.assertEqual(call('create_pull_request', head=branch, base='main', title='Try a tool'), '成功')
                deferred.assert_not_called()
                live.assert_not_called()
                self.assertEqual([c.args[0] for c in worker.call.call_args_list],
                                 ['create_branch', 'push_files', 'delete_file', 'create_or_update_file', 'create_pull_request'])
                worker.github_login = 'owner'
                for tool, arguments in (
                    ('push_files', {'branch': 'main', 'files': [{'path': 'README.md'}]}),
                    ('push_files', {'branch': 'veil/another-role/branch', 'files': [{'path': 'README.md'}]}),
                    ('push_files', {'repo': 'other', 'branch': branch, 'files': [{'path': 'README.md'}]}),
                    ('push_files', {'branch': branch, 'files': [{'path': './.github/workflows/release.yml'}]}),
                    ('create_or_update_file', {'branch': branch, 'path': '.env'}),
                    ('delete_file', {'branch': 'main', 'path': 'README.md'}),
                    ('push_files', {'branch': branch, 'files': [{'path': 'a/../.github/workflows/ci.yml'}]}),
                    ('create_pull_request', {'head': 'outside:' + branch, 'base': 'main'}),
                    ('create_pull_request', {'head': branch, 'base': 'main', 'reviewers': ['someone']}),
                    ('merge_pull_request', {'pullNumber': 1}),
                ):
                    with self.subTest(tool=tool, arguments=arguments):
                        self.assertEqual(call(tool, **arguments), '被拒绝')
                deferred.assert_not_called()
                self.assertEqual(worker.call.call_count, 5)
                self.assertEqual(live.call_count, 10)
                chat.turn.dream = True
                self.assertEqual(call('merge_pull_request', pullNumber=1), '被拒绝')
                deferred.assert_called_once()
                self.assertEqual(live.call_count, 10)
                self.assertEqual(worker.call.call_count, 5)

    def test_managed_launch_definition_is_not_editable_through_service_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            github = self.managed()
            manager = MCPServices(Path(tmp) / 'mcp.json', initial_services=[github])
            self.addCleanup(manager.close)
            manager.save({'enabled': False, 'services': [
                {**github, 'enabled': False, 'command': 'ignored', 'args': [], 'permission': 'direct'},
            ]})
            installed = manager.config['services'][0]
            self.assertFalse(installed['enabled'])
            for key in ('command', 'args', 'permission'):
                self.assertEqual(installed[key], github[key])
            with self.assertRaises(MCPConfigError):
                manager.save({'enabled': False, 'services': [
                    {**self.managed('chrome_bridge'), 'id': 'unregistered'},
                ]})

    def test_native_services_seed_only_installed_and_authorized_instance(self):
        from veil.integrations.mcp_local import default_services

        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', {
            'LOCALAPPDATA': tmp, 'GH_TOKEN': 'another-instance', 'CHROME_BRIDGE_TOKEN': 'another-instance',
            'CHROME_BRIDGE_EXTENSION_ID': 'a' * 32,
        }):
            root = Path(tmp)
            cfg = SimpleNamespace(root=tmp, web={'enabled': True}, windows_interaction={'enabled': True})
            node, entry, dot = root / 'node.exe', root / 'VEIL/chrome-bridge/dist/index.js', root / '.env'
            node.touch()
            with patch('veil.integrations.mcp_local.shutil.which', return_value=str(node)), \
                 patch('veil.integrations.mcp_local._github_command', return_value=('fixture', ['stdio'])), \
                 patch('veil.integrations.mcp_local.sys.platform', 'win32'):
                self.assertEqual(default_services(cfg), ([], {}))
                dot.write_text(f'GH_TOKEN=local-test\nCHROME_BRIDGE_EXTENSION_ID={"b" * 32}\nCHROME_BRIDGE_TOKEN=paired\n', encoding='utf-8')
                rows, env = default_services(cfg)
                self.assertEqual([r['id'] for r in rows], ['github'])
                self.assertEqual(env, {'github': {'GITHUB_PERSONAL_ACCESS_TOKEN': 'local-test'}})
                entry.parent.mkdir(parents=True)
                entry.touch()
                (bridge, github), env = default_services(cfg)
                self.assertEqual(bridge['command'], str(node.resolve()))
                self.assertEqual(bridge['args'], [str(entry.resolve()), '--port', '18787'])
                self.assertEqual(env['chrome_bridge'], {'CHROME_BRIDGE_EXTENSION_ID': 'b' * 32, 'CHROME_BRIDGE_TOKEN': 'paired'})
                dot.write_text('CHROME_BRIDGE_EXTENSION_ID=invalid\nCHROME_BRIDGE_TOKEN=paired\n', encoding='utf-8')
                self.assertEqual(default_services(cfg), ([], {}))
                path = root / 'mcp.json'
                manager = MCPServices(path, initial_services=[{**github, 'enabled': False}])
                manager.close()
                unpaired = MCPServices(path, initial_services=[])
                self.addCleanup(unpaired.close)
                self.assertFalse(unpaired.config['services'][0]['enabled'])
                with self.assertRaisesRegex(MCPConfigError, 'token'):
                    unpaired._start_worker(github)
                self.assertFalse(MCPServices(path, initial_services=[github]).config['services'][0]['enabled'])

    def test_chrome_bridge_does_not_start_without_pairing_or_on_an_occupied_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = MCPServices(Path(tmp) / 'mcp.json')
            self.addCleanup(manager.close)
            bridge = self.managed('chrome_bridge')
            with patch.object(mcp_services, 'StdioWorker') as worker, patch.object(mcp_services.socket, 'socket') as socket:
                with self.assertRaises(MCPConfigError):
                    manager._start_worker(bridge)
                socket.assert_not_called()
                worker.assert_not_called()
                manager.managed_env['chrome_bridge'] = {
                    'CHROME_BRIDGE_TOKEN': 'fake-unique', 'CHROME_BRIDGE_EXTENSION_ID': 'b' * 32,
                }
                probe = socket.return_value.__enter__.return_value
                probe.bind.side_effect = OSError('occupied fixture')
                with self.assertRaisesRegex(MCPConfigError, '18787'):
                    manager._start_worker(bridge)
                worker.assert_not_called()
                probe.bind.side_effect = None
                manager._start_worker(bridge)
                self.assertEqual(worker.call_args.kwargs['environment'], manager.managed_env['chrome_bridge'])
                manager._start_worker({'id': 'chrome_bridge', 'permission': 'ask'})
                self.assertIsNone(worker.call_args.kwargs['environment'])

    def test_disabled_managed_services_do_not_use_local_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'mcp-services.json'
            local = [{'id': f'local_{i}', 'command': sys.executable, 'args': [str(FIXTURE)],
                      'permission': 'ask', 'enabled': False} for i in range(20)]
            path.write_text(json.dumps({'enabled': True, 'services': [*local,
                self.managed(enabled=False), self.managed('chrome_bridge', enabled=False)]}), encoding='utf-8')
            manager = MCPServices(path, initial_services=[self.managed(), self.managed('chrome_bridge')],
                                  host_execution_allowed=lambda: True)
            self.addCleanup(manager.close)
            self.assertIsNone(manager.config_error)
            rows = manager.config['services']
            self.assertEqual(len(rows), 22)
            self.assertEqual([row['id'] for row in rows if not row.get('managed')], [row['id'] for row in local])
            self.assertFalse(next(row for row in rows if row['id'] == 'github')['enabled'])
            self.assertFalse(next(row for row in rows if row['id'] == 'chrome_bridge')['enabled'])

    def test_retired_services_are_rejected_without_overwriting_registry(self):
        from veil.server.http_routes import ApiRoutes

        retired = [{'id': 'github', 'builtin': True, 'enabled': False},
                   {'id': 'github_read', 'builtin': True, 'enabled': True},
                   {'id': 'xiaohongshu', 'builtin': True, 'enabled': True},
                   {'id': 'chrome_bridge', 'managed': 'playwright', 'enabled': False}]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'mcp-services.json'
            for row in retired:
                path.write_text(json.dumps({'enabled': True, 'services': [row]}), encoding='utf-8')
                original = path.read_bytes()
                manager = MCPServices(path)
                self.assertIsNotNone(manager.config_error)
                manager.close()
                self.assertEqual(path.read_bytes(), original)
            path.write_text(json.dumps({'enabled': False, 'services': []}), encoding='utf-8')
            manager = MCPServices(path, initial_services=[self.managed(), self.managed('chrome_bridge')])
            self.addCleanup(manager.close)
            routes = ApiRoutes()
            routes.hub = SimpleNamespace(chat=SimpleNamespace(mcp_services=manager), stopping=False, stopped=False)
            saved = path.read_bytes()
            for row in retired:
                body = {'enabled': True, 'services': [row], 'revision': manager.revision}
                self.assertEqual(routes._post_mcp(body).status_code, 400)
                self.assertEqual(routes._post_mcp({**body, 'revision': manager.revision - 1}).status_code, 409)
            self.assertEqual(path.read_bytes(), saved)

    def test_managed_web_off_blocks_start_without_overwriting_saved_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'mcp-services.json'
            initial = [self.managed(), self.managed('chrome_bridge')]
            manager = MCPServices(path, initial_services=initial, cfg=SimpleNamespace(web={'enabled': True}),
                                  host_execution_allowed=lambda: True)
            manager.close()
            reopened = MCPServices(path, initial_services=[{**row, 'enabled': False} for row in initial],
                                   cfg=SimpleNamespace(web={'enabled': False}), host_execution_allowed=lambda: True)
            self.addCleanup(reopened.close)
            self.assertTrue(all(row['enabled'] for row in reopened.config['services']))
            with patch.object(reopened, '_start_worker') as start:
                reopened.heal_due(start=True)
                self.assertEqual(reopened.schemas(), [])
                start.assert_not_called()

    def test_browser_diagnostics_keep_program_reason_not_external_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = MCPServices(Path(tmp) / 'mcp.json', initial_services=[self.managed('chrome_bridge')],
                                  cfg=SimpleNamespace(web={'enabled': True}), host_execution_allowed=lambda: True)
            self.addCleanup(manager.close)
            name = 'mcp__chrome_bridge__browser_screenshot'
            with patch.object(manager, '_worker_status', return_value='error'):
                manager._link('chrome_bridge').report('private fixture connect message')
                result, state, _ = manager.invoke(name, {}, None)
                self.assertIn('未连接', result.detail)
                self.assertNotIn('private fixture', result.detail)
            worker = SimpleNamespace(call=Mock(), retired=False)
            manager._link('chrome_bridge').worker = worker
            self.addCleanup(setattr, manager._link('chrome_bridge'), 'worker', None)
            cases = [
                (mcp_stdio.MCPCallUncertain('MCP 工具调用超时，执行结果未知。'), '最小化', '结果未知'),
                (RuntimeError('MCP 工具返回错误：Error: Browser command timed out after 60000ms'), '最小化', '出错'),
                (mcp_stdio.MCPCallUncertain('MCP 调用已停止，执行结果未知。'), '已停止', '结果未知'),
                (RuntimeError('MCP 工具返回错误：Error: Chrome extension is not connected. private fixture'),
                 'open_app', '出错'),
                (RuntimeError('private fixture browser error'), 'RuntimeError', '出错'),
            ]
            with patch.object(manager, '_worker_status', return_value='connected'), \
                 patch.object(manager, '_catalog', return_value={name}):
                for error, wanted, expected in cases:
                    with self.subTest(error=error):
                        worker.call.side_effect = error
                        result, state, _ = manager.invoke(name, {}, None)
                        self.assertEqual(state, expected)
                        if wanted == '最小化':
                            self.assertIn('执行结果待确认', result)
                        self.assertIn(wanted, result.detail)
                        self.assertNotIn('private fixture', result.detail)
                        self.assertNotIn('private fixture', manager._link('chrome_bridge').error)

    def test_github_write_prompt_shows_repository_and_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = MCPServices(Path(tmp) / 'mcp.json')
            self.addCleanup(manager.close)
            prompt = manager._approval_prompt('github', 'issue_write', {
                'owner': 'example', 'repo': 'fixture', 'title': 'New issue', 'body': 'details here'}, {}, None)
            self.assertIn('github.com', prompt)
            self.assertIn('example/fixture', prompt)
            self.assertIn('New issue', prompt)
            self.assertIn('details here', prompt)

    def test_browser_decisions_follow_action_consequence(self):
        from veil.integrations import mcp_policy
        cases = [
            ('browser_tabs', {}, 'allow'),
            ('browser_attach', {'tabId': 3}, 'allow'),
            ('browser_new_tab', {'url': 'https://example.test'}, 'allow'),
            ('browser_new_tab', {'url': 'file:///example'}, 'ask'),
            ('browser_new_tab', {'url': 'https://example.test/logout'}, 'ask'),
            ('browser_navigate', {'url': 'https://example.test/search?q=delete'}, 'allow'),
            ('browser_navigate', {'action': 'back'}, 'allow'),
            ('browser_navigate', {'url': 'https://example.test'}, 'allow'),
            ('browser_scroll', {'deltaY': 200}, 'allow'),
            ('browser_screenshot', {}, 'allow'),
            ('browser_press_key', {'key': 'PageDown'}, 'allow'),
            ('browser_press_key', {'key': 'Enter', 'modifiers': ['Control']}, 'ask'),
            ('browser_click', {'x': 10, 'y': 15}, 'ask'),
            ('browser_type', {'ref': 'k3f9a1-e1', 'text': 'message', 'submit': True}, 'ask'),
            ('browser_type', {'ref': 'k3f9a1-e1', 'text': 'message'}, 'ask'),
            ('browser_upload', {'ref': 'k3f9a1-e1', 'files': ['/example.txt']}, 'ask'),
            ('browser_wait_for', {'text': 'Ready'}, 'allow'),
            ('browser_wait_for', {'expression': 'customExpression()'}, 'ask'),
            ('browser_evaluate', {'expression': 'document.querySelector("video")?.paused'}, 'allow'),
            ('browser_wait_for', {'expression': 'HTMLMediaElement.prototype.play.call(document.querySelector("video"))'}, 'ask'),
            ('browser_evaluate', {'expression': 'customExpression()'}, 'ask'),
            ('browser_cdp', {'method': 'Network.getAllCookies'}, 'ask'),
            ('browser_close_tab', {'tabId': 3}, 'ask'),
            ('future_browser_tool', {}, 'ask'),
        ]
        for tool, args, expected in cases:
            with self.subTest(tool=tool, args=args):
                self.assertEqual(mcp_policy.tool_policy('chrome_bridge', tool, args)[0], expected)
                self.assertEqual(mcp_policy.needs_checkpoint('chrome_bridge', tool, args), expected == 'ask')

        for info, expected in (({'tag': 'a', 'href': '/notes/1'}, 'allow'),
                               ({'tag': 'a', 'href': '/account?op=unsubscribe'}, 'ask'),
                               ({'tag': 'a', 'href': '/notes/delete/1'}, 'ask'),
                               ({'tag': 'a', 'href': '/search?q=delete'}, 'allow'),
                               ({'tag': 'summary', 'summary': True}, 'allow'),
                               ({'tag': 'button', 'submit': True, 'expanded': True}, 'ask'),
                               ({'tag': 'button'}, 'allow'), ({}, 'ask')):
            with self.subTest(element=info):
                calls = []
                def call(name, args):
                    calls.append((name, args))
                    return json.dumps(info) + '\n[Browser notifications]\nexample'
                decision, _ = mcp_policy.tool_policy(
                    'chrome_bridge', 'browser_click', {'ref': 'k3f9a1-e12'}, worker=SimpleNamespace(call=call))
                self.assertEqual(decision, expected)
                (name, args), = calls
                self.assertEqual(name, 'browser_evaluate')
                self.assertEqual(set(args), {'expression'})
                self.assertIn('window.__cbref', args['expression'])
                self.assertIn('"k3f9a1-e12"', args['expression'])

    def test_browser_shopping_only_asks_for_external_commit(self):
        from veil.integrations import mcp_policy
        cases = (
            ('browser_type', {'ref': 'k-e1', 'text': 'tea', 'submit': True},
             {'tag': 'input', 'field': True, 'search': True}, 'allow'),
            ('browser_type', {'text': 'public post', 'submit': True},
             {'tag': 'textarea'}, 'ask'),
            ('browser_click', {'ref': 'k-e2'}, {'tag': 'button', 'search': True, 'submit': True}, 'allow'),
            ('browser_click', {'x': 20, 'y': 40}, {'tag': 'div', 'variant': True, 'onclick': True}, 'allow'),
            ('browser_click', {'ref': 'k-e10'}, {'tag': 'button', 'label': '确定', 'confirmation': True}, 'ask'),
            ('browser_click', {'ref': 'k-e11'}, {'tag': 'button', 'label': 'Confirm', 'confirmation': True}, 'ask'),
            ('browser_click', {'ref': 'k-e3'}, {'tag': 'button', 'cart': True, 'onclick': True}, 'allow'),
            ('browser_select_option', {'ref': 'k-e4', 'values': ['blue']},
             {'tag': 'select', 'variant': True}, 'allow'),
            ('browser_type', {'ref': 'k-e5', 'text': '2', 'submit': True},
             {'tag': 'input', 'field': True, 'variant': True}, 'ask'),
            ('browser_click', {'ref': 'k-e6'}, {'tag': 'button', 'submit': True}, 'ask'),
            ('browser_click', {'ref': 'k-e7'}, {'tag': 'button', 'onclick': True}, 'allow'),
            ('browser_click', {'ref': 'k-e8'}, {'tag': 'a', 'href': '/payment', 'commit': True}, 'ask'),
            ('browser_click', {'ref': 'k-e12'}, {'tag': 'button', 'label': 'Show payment QR code', 'qrHandoff': True, 'commit': True}, 'allow'),
            ('browser_click', {'ref': 'k-e13'}, {'tag': 'button', 'qrHandoff': True, 'commit': True, 'submit': True}, 'ask'),
            ('browser_click', {'ref': 'k-e14'}, {'tag': 'button', 'label': '立即支付￥2.79', 'selectedQr': True, 'commit': True, 'submit': True}, 'ask'),
            ('browser_click', {'ref': 'k-e15'}, {'tag': 'button', 'label': '立即支付￥2.79', 'commit': True, 'submit': True}, 'ask'),
            ('browser_click', {'ref': 'k-e16'}, {'tag': 'button', 'prepareOrder': True, 'submit': True, 'commit': True}, 'allow'),
            ('browser_click', {'ref': 'k-e9'}, {'tag': 'button', 'search': True, 'commit': True}, 'ask'),
        )
        for name, args, info, expected in cases:
            with self.subTest(name=name, args=args):
                worker = SimpleNamespace(call=lambda *_: json.dumps(info))
                self.assertEqual(mcp_policy.tool_policy('chrome_bridge', name, args, worker=worker)[0], expected)

    def test_visible_text_click_uses_same_policy_and_native_coordinates(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = MCPServices(Path(tmp) / 'mcp.json', initial_services=[self.managed('chrome_bridge')],
                                  cfg=SimpleNamespace(web={'enabled': True}), host_execution_allowed=lambda: True)
            self.addCleanup(manager.close)
            name = 'mcp__chrome_bridge__browser_click'
            worker = SimpleNamespace(call=Mock(), retired=False)
            manager._link('chrome_bridge').worker = worker
            self.addCleanup(setattr, manager._link('chrome_bridge'), 'worker', None)
            info = {'url': 'https://example.test/shop', 'document': 12, 'tag': 'span', 'label': 'Blue',
                    'point': {'x': 20, 'y': 30}}
            with patch.object(manager, '_worker_status', return_value='connected'), patch.object(manager, '_catalog', return_value={name}):
                approval = Mock(return_value='n')
                worker.call.side_effect = [json.dumps(info)]
                stopped = lambda: worker.call.called
                self.assertEqual(manager.invoke(name, {'text': 'Blue'}, approval, should_stop=stopped)[1], '已停止')
                self.assertEqual(worker.call.call_count, 1)
                self.assertIs(worker.call.call_args.kwargs['should_stop'], stopped)
                worker.call.reset_mock()
                worker.call.side_effect = [json.dumps(info), json.dumps(info), 'clicked']
                self.assertEqual(manager.invoke(name, {'text': 'Blue'}, approval)[1], '成功')
                self.assertEqual(worker.call.call_args.args[:2], ('browser_click', {'x': 20, 'y': 30}))
                approval.assert_not_called()
                worker.call.reset_mock()
                worker.call.side_effect = [json.dumps(info), json.dumps({**info, 'point': {'x': 99, 'y': 30}})]
                self.assertEqual(manager.invoke(name, {'text': 'Blue'}, approval)[1], '被拒绝')
                self.assertEqual(worker.call.call_count, 2)
                approval.assert_not_called()
                worker.call.reset_mock()
                worker.call.side_effect = [json.dumps({'document': 12})]
                self.assertEqual(manager.invoke(name, {'text': 'Missing'}, approval)[1], '被拒绝')
                self.assertEqual(worker.call.call_count, 1)
                approval.assert_not_called()

    def test_owner_checkout_handoff_is_scoped_to_verified_merchant_stage(self):
        from veil.integrations.mcp_policy import checkout_handoffs, tool_policy
        grants = {'https://shop.example/item': 'entry', 'https://buy.example/confirm': 'qr_cashier'}
        with tempfile.TemporaryDirectory() as tmp:
            cfg = SimpleNamespace(root=tmp)
            self.assertEqual(checkout_handoffs(cfg), {})
            (Path(tmp) / '.env').write_text('VEIL_CHECKOUT_HANDOFFS=' + json.dumps(grants), encoding='utf-8')
            self.assertEqual(checkout_handoffs(cfg), grants)
        product = {'tag': 'span', 'url': 'https://shop.example/item?id=42', 'label': '立即购买', 'commit': True}
        order = {'tag': 'button', 'url': 'https://buy.example/confirm?item=42', 'title': '确认订单',
                 'label': '立即支付￥2.79', 'submit': True, 'commit': True}
        for observed, scope, expected in ((product, grants, 'allow'), (order, grants, 'allow'),
                (order, {}, 'ask'), ({**order, 'url': 'https://pay.example/confirm'}, grants, 'ask'),
                ({**order, 'url': 'https://buy.example/immediate'}, grants, 'ask'),
                ({**order, 'title': 'Payment account'}, grants, 'ask'),
                ({**order, 'directFunding': True}, grants, 'ask'),
                ({**order, 'href': 'https://pay.example/pay'}, grants, 'ask')):
            with self.subTest(observed=observed, scope=scope):
                worker = SimpleNamespace(call=lambda *_: json.dumps(observed))
                self.assertEqual(tool_policy('chrome_bridge', 'browser_click', {'ref': 'k-e1'}, worker=worker, checkout_grants=scope)[0], expected)

    def test_browser_dialog_and_close_bind_native_tab_when_page_script_is_blocked(self):
        from veil.integrations import mcp_policy
        worker = SimpleNamespace(call=lambda name, args: {
            'browser_tabs': 'Open Chrome tabs:\n* [12] (active) Shop\n      https://example.test/cart\n  [13] Other\n      https://example.test/other',
            'browser_snapshot': 'A confirm dialog is open and blocking the page: "Submit order?".',
        }[name])
        for tool, args, tab in (('browser_handle_dialog', {'accept': True}, 12), ('browser_close_tab', {'tabId': 13}, 13)):
            decision, info = mcp_policy.tool_policy('chrome_bridge', tool, args, worker=worker)
            self.assertEqual((decision, info['tab']), ('ask', tab))
            self.assertIn('example.test', info['url'])
        self.assertIn('Submit order', mcp_policy.approval_prompt('chrome_bridge', 'browser_handle_dialog', {'accept': True},
                    mcp_policy.tool_policy('chrome_bridge', 'browser_handle_dialog', {}, worker=worker)[1], who='Peter'))

    def test_browser_prompt_shows_site_and_content_without_silent_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = MCPServices(Path(tmp) / 'mcp.json')
            manager.cfg = SimpleNamespace(id='peter', name='Peter', user_name='Lan')
            prompt = manager._approval_prompt('chrome_bridge', 'browser_type', {'ref': 'k3f9a1-e1', 'text': 'x' * 400},
                                              {'url': 'https://example.test/page', 'title': 'Fixture'}, None)
            self.assertIn('example.test/page', prompt)
            self.assertIn('Fixture', prompt)
            self.assertIn('k3f9a1-e1', prompt)
            self.assertIn('x' * 400, prompt)
            secret_prompt = manager._approval_prompt('chrome_bridge', 'browser_type',
                {'ref': 'k3f9a1-e1', 'text': 'fixture-private-password'},
                {'url': 'https://example.test/login', 'sensitive': True}, None)
            self.assertNotIn('fixture-private-password', secret_prompt)
            self.assertIn('k3f9a1-e1', secret_prompt)

    def test_browser_approval_is_bound_to_the_observed_target_and_lost_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = MCPServices(Path(tmp) / 'mcp.json', initial_services=[self.managed('chrome_bridge')],
                                  cfg=SimpleNamespace(web={'enabled': True}), host_execution_allowed=lambda: True)
            self.addCleanup(manager.close)
            name = 'mcp__chrome_bridge__browser_click'
            worker = SimpleNamespace(call=Mock(), retired=False)
            manager._link('chrome_bridge').worker = worker
            self.addCleanup(setattr, manager._link('chrome_bridge'), 'worker', None)
            info = {'url': 'https://example.test/post', 'document': 12, 'epoch': 'e', 'tag': 'button', 'label': 'publish', 'commit': True}
            with patch.object(manager, '_worker_status', return_value='connected'), patch.object(manager, '_catalog', return_value={name}):
                worker.call.side_effect = RuntimeError('connection unavailable')
                self.assertIn('观察失败', manager.invoke(name, {'ref': 'e-e1'}, lambda _: 'y')[0])
                worker.call.reset_mock(side_effect=True)
                for changed, error, state in ((True, False, '被拒绝'), (False, False, '成功'), (False, True, '结果未知'),
                                              (False, 'explicit', '结果未知')):
                    worker.call.reset_mock()
                    worker.call.side_effect = [json.dumps(info), json.dumps({**info, 'document': 13} if changed else info)]
                    if not changed:
                        err = (RuntimeError('MCP 工具返回错误：Error: Chrome extension is not connected.') if error == 'explicit'
                               else RuntimeError('receipt lost'))
                        worker.call.side_effect = [json.dumps(info), json.dumps(info), err if error else 'sent']
                    result = manager.invoke(name, {'ref': 'e-e1'}, lambda _: 'y')
                    self.assertEqual(result[1], state)
                    self.assertEqual(sum(c.args[0] == 'browser_click' for c in worker.call.call_args_list), 0 if changed else 1)

    def test_resource_bodies_and_images_survive_mcp_result_conversion(self):
        from veil.integrations.mcp_stdio import _mcp_content_text, _mcp_result_value
        text = _mcp_content_text([SimpleNamespace(type='resource', resource=SimpleNamespace(
            uri='repo://x/file.py', text='def answer(): return 42'))])
        self.assertIn('def answer', text)
        private = 'repo://user:secret@private/file?credential=redacted#token'
        links = _mcp_content_text([SimpleNamespace(type='resource_link', uri=private),
                                   SimpleNamespace(type='resource', resource=SimpleNamespace(uri=private, blob='aaaa'))])
        self.assertEqual(links.count('repo://private/file'), 2)
        self.assertTrue(all(secret not in links for secret in ('secret', 'credential', 'token')))
        self.assertIn('binary resource', links)

        result = _mcp_result_value('shot', [SimpleNamespace(type='image', mimeType='image/png', data='AAAA')])
        self.assertEqual(result.image_data_uris, ['data:image/png;base64,AAAA'])

    def test_only_bridge_screenshots_are_shareable_captures(self):
        from veil.chat.attachment_utils import (
            printer_image_result,
            register_tool_captures,
        )
        from veil.integrations.mcp_stdio import _mcp_result_value
        png = ('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/'
               'ScLttAAAAABJRU5ErkJggg==')
        blocks = [SimpleNamespace(type='image', mimeType='image/png', data=png)]
        captures = {}
        screenshot = _mcp_result_value('shot', blocks, browser_capture=True)
        result = register_tool_captures(captures, screenshot)
        self.assertIn('bubble_up', result)
        self.assertEqual([p.data for p in captures.values()], [base64.b64decode(png)])
        self.assertEqual(_mcp_result_value('generic image', blocks).capture_payload, ())
        self.assertEqual(printer_image_result('private proof', blocks).capture_payload, ())



if __name__ == '__main__':
    unittest.main()
