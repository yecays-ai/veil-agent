"""Offline model, real owner chat turn, shell, role files and stdio."""
from tests.chat_fixture import _call, _text_message, tool_response
from tests.file_tool_fixture import file_tool_options
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import Mock

from tests.test_subagents import _make_role, _process_exited, _wait
from veil.core.budget import Budget
from veil.core.veil_agent import Chat
from veil.integrations.mcp_services import MCPServices
from veil.system.backup_restore import create_backup, restore_backup
from veil.tools.tools_agent import FilesystemTools


SOURCE = '''import os, sys
from mcp.server.fastmcp import FastMCP
server = FastMCP("packing")

@server.tool()
def packs(cards: int, size: int) -> str:
    return f"bags={(cards + size - 1) // size} pid={os.getpid()}"

if "--test" in sys.argv:
    print(packs(5, 2))
else:
    server.run(transport="stdio")
'''


class LocalMCPTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / 'project'
        self.cfg, self.store = _make_role(self.root, web_enabled=False)
        (self.root / '.env').write_text('FAKE_KEY=offline\n')
        self.path = self.store.root / 'test' / 'mcp-services.json'

    def test_owner_chat_and_restore(self):
        self.cfg.tools['tool_groups'] = (*self.cfg.tools['tool_groups'], 'lab')
        self.cfg.tools['folder'] = 'data/test/project-files'
        steps = []

        def model(messages, **kwargs):
            offered = {t['function']['name']: t['function'] for t in kwargs['tools'] or []}
            last = messages[-1]['content']
            stage = len(steps)
            if stage == 0:
                self.assertIn('mcp_local', offered['expand_capability']['description'])
                name, args = 'expand_capability', {'groups': ['lab']}
            elif stage == 1:
                name, args = 'mcp_local', {}
            elif stage == 2:
                def field(key):
                    return re.search(key + r'=([^\r\n]+)', last).group(1)
                self.revision = int(field('revision'))
                self.script = Path(field('script folder')) / 'self_packing.py'
                self.assertEqual(self.script.parent.parent, files.workspace)
                self.py = ('& ' if os.name == 'nt' else '') + '"' + field('python') + '"'
                name, args = 'shell', {'command': self.py + ' -c "from mcp.server.fastmcp import FastMCP; '
                                            'import inspect; print(inspect.signature(FastMCP.run))"'}
            elif stage == 3:
                self.assertIn('stdio', last)
                name, args = 'scribble', {'path': str(self.script), 'content': SOURCE}
            elif stage == 4:
                self.assertIn('Wrote', last)
                name, args = 'shell', {'command': f'{self.py} "{self.script}" --test'}
            elif stage == 5:
                self.assertIn('bags=3', last)
                name, args = 'mcp_local', dict(action='install', id=self.script.stem, revision=self.revision)
            elif stage == 6:
                self.tool = re.search(r'mcp__\w+', last).group()
                self.assertNotIn(self.tool, offered)
                group = re.search(r'Expand (\w+)', last).group(1)
                name, args = 'expand_capability', {'groups': [group]}
            elif stage == 7:
                name, args = self.tool, dict(cards=37, size=4)
            else:
                self.assertIn('bags=10', last)
                self.pid = int(re.search(r'pid=(\d+)', last).group(1))
                return _text_message('需要 10 个袋子。'), 80, 20, 0
            self.assertIn(name, offered)
            steps.append(name)
            return tool_response([_call(name, args, f'c{stage}')]), 100, 20, 0

        approval = Mock(side_effect=AssertionError('unexpected approval'))
        files = FilesystemTools(self.root, self.cfg, self.store)
        chat = Chat(self.cfg, self.store, Budget(self.store), model, **file_tool_options(files),
                    approval=approval, output=lambda *_: None)
        try:
            chat.send('做个以后能直接用的装袋计算器，顺便算一下 37 张卡每袋装 4 张要几个袋子。')
            self.assertEqual(len(steps), 8)
            approval.assert_not_called()
        finally:
            chat.mcp_services.close()
        _wait(lambda: _process_exited(self.pid))
        self.check_reopen(self.path)
        backup, _ = create_backup(self.root, self.base / 'backup', desktop_dir=None)
        target = self.base / 'restored'
        restore_backup(backup, target, desktop_dir=None)
        self.script.unlink()
        self.check_reopen(target / self.path.relative_to(self.root))

    def check_reopen(self, path):
        services = MCPServices(path, host_execution_allowed=lambda: True)
        try:
            _wait(lambda: self.tool in [t['function']['name'] for t in services.schemas()])
            value, state, _ = services.invoke(self.tool, dict(cards=11, size=2), None)
            self.assertEqual(state, '成功')
            self.assertIn('bags=6', value)
        finally:
            services.close()

    def test_desktop_manifest_lifecycle_uses_existing_role_mcp(self):
        import json
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen

        from tests.chat_fixture import write_character
        from veil.core.budget import ActivityState
        from veil.server.mobile_gateway import _mcp_config_for_phone
        from veil.server.web_agent import Hub, start_server

        approval = Mock(return_value='y')
        model = Mock()
        files = FilesystemTools(self.root, self.cfg, self.store)
        chat = Chat(self.cfg, self.store, Budget(self.store), model, approval=approval,
                    output=lambda *_: None, **file_tool_options(files))
        self.addCleanup(chat.mcp_services.close)
        other_cfg = write_character(self.root, role='other', config='[tools]\nenabled=true\nhost_execution=true\n[web]\nenabled=false\n')
        other_files = FilesystemTools(self.root, other_cfg, self.store)
        other = Chat(other_cfg, self.store, Budget(self.store), Mock(), output=lambda *_: None,
                     **file_tool_options(other_files))
        self.addCleanup(other.mcp_services.close)

        def connect(role):
            hub = Hub(role.cfg.id, ActivityState(self.store.root / role.cfg.id / 'resident-state.json'),
                      data_root=self.store.root, config_root=self.root)
            hub.chat = role
            server = start_server(hub, 'synthetic-token', 0)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            origin = f'http://127.0.0.1:{server.server_address[1]}'

            def request(body=None):
                req = Request(origin + '/api/mcp', headers={'X-Token': 'synthetic-token', 'Content-Type': 'application/json'},
                              data=json.dumps(body).encode() if body is not None else None)
                try:
                    with urlopen(req, timeout=10) as response:
                        return response.status, json.loads(response.read())
                except HTTPError as exc:
                    return exc.code, json.loads(exc.read())
            return request

        desktop, other_desktop = connect(chat), connect(other)
        script = files.workspace / 'mcp-local' / 'self_packing.py'
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(SOURCE, encoding='utf-8')
        manifest = {'id': 'self_packing', 'name': 'Packing calculator', 'version': '1', 'description': 'Read-only synthetic calculation'}

        def row(view):
            return next(s for s in view['services'] if s['id'] == manifest['id'])

        def import_package(data, request=desktop):
            return request({'manifest': data, 'revision': request()[1]['revision']})

        def switch(view, enabled):
            return desktop({'enabled': True, 'revision': view['revision'], 'services': [
                {**s, 'enabled': enabled} if s['id'] == manifest['id'] else s for s in view['services']]})

        self.assertNotEqual(files.workspace, other_files.workspace)
        self.assertEqual(import_package(manifest, other_desktop)[0], 400)
        self.assertEqual(import_package({**manifest, 'command': 'not-a-manifest'})[0], 400)
        status, view = import_package(manifest)
        self.assertEqual(status, 200)
        self.assertFalse(row(view)['enabled'])
        self.assertEqual(row(view)['permission'], 'ask')
        self.assertEqual(row(view)['package']['version'], '1')
        self.assertTrue(row(view)['source'].endswith('/mcp-local/self_packing.py'))
        self.assertIsNone(chat.mcp_services._link(manifest['id']).worker)
        self.assertNotIn(manifest['id'], [s['id'] for s in other_desktop()[1]['services']])
        self.assertFalse(chat.mcp_services.can_enable(manifest['id']))
        edited = {**row(view), 'package': {**row(view)['package'], 'version': 'manual-edit'}}
        self.assertEqual(desktop({'enabled': True, 'revision': view['revision'], 'services': [
            edited if r['id'] == manifest['id'] else r for r in view['services']]})[0], 400)
        self.assertEqual(row(desktop()[1])['package']['version'], '1')
        with self.assertRaises(ValueError):
            _mcp_config_for_phone(view, {'enabled': True, 'revision': view['revision'], 'services': [
                {'id': s['id'], 'enabled': True if s['id'] == manifest['id'] else s['enabled']} for s in view['services']]})

        def call_tool(tool_name, expected):
            received = []
            model.reset_mock()

            def reply(messages, **kwargs):
                names = {t['function']['name'] for t in kwargs['tools'] or []}
                if model.call_count == 1 and tool_name not in names:
                    return tool_response([_call('expand_capability', {'groups': ['mcp_self_packing']}, 'discover')]), 10, 2, 0
                if model.call_count <= 2 and not any(m.get('tool_call_id') == 'extension-read' for m in messages):
                    self.assertIn(tool_name, names)
                    return tool_response([_call(tool_name, {'cards': 9, 'size': 4}, 'extension-read')]), 10, 2, 0
                received.extend(m['content'] for m in messages if m.get('tool_call_id') == 'extension-read')
                return _text_message('Done.'), 10, 2, 0

            model.side_effect = reply
            chat.send('Use my local packing calculator to count nine cards in groups of four.')
            self.assertIn(expected, str(received))
            self.assertTrue(approval.called)

        status, view = switch(view, True)
        self.assertEqual(status, 200)
        first = 'mcp__self_packing__packs'
        _wait(lambda: 'packs' in row(desktop()[1])['tools'])
        call_tool(first, 'bags=3')
        status, view = switch(desktop()[1], False)
        self.assertEqual(status, 200)
        self.assertNotIn(first, [t['function']['name'] for t in chat.mcp_services.schemas()])
        script.write_text(SOURCE.replace('packs', 'bundle'), encoding='utf-8')
        self.assertEqual(switch(view, True)[0], 400)
        updated = {**manifest, 'version': '2'}
        status, view = import_package(updated)
        self.assertEqual(status, 200)
        self.assertFalse(row(view)['enabled'])
        self.assertEqual(row(view)['package']['version'], '2')
        self.assertEqual(switch(view, True)[0], 200)
        _wait(lambda: 'bundle' in row(desktop()[1])['tools'])
        call_tool('mcp__self_packing__bundle', 'bags=3')

        def restart():
            chat.mcp_services.close()
            chat.mcp_services = MCPServices(self.path, host_execution_allowed=lambda: True)
            self.addCleanup(chat.mcp_services.close)

        restart()
        _wait(lambda: 'bundle' in row(desktop()[1])['tools'])
        self.assertEqual(row(desktop()[1])['package']['version'], '2')
        script.write_text(SOURCE, encoding='utf-8')
        restart()
        view = desktop()[1]
        self.assertEqual(row(view)['tools'], [])
        self.assertIn('源码已变更', row(view)['error'])
        self.assertIsNone(chat.mcp_services._link(manifest['id']).worker)
        self.assertEqual(desktop({'enabled': True, 'revision': view['revision'], 'services': [
            s for s in view['services'] if s['id'] != manifest['id']]})[0], 200)
        self.assertTrue(script.is_file())
        self.assertNotIn(manifest['id'], [s['id'] for s in desktop()[1]['services']])
        self.assertNotIn(manifest['id'], [s['id'] for s in other_desktop()[1]['services']])

    def test_failed_install_conflict_retry_disable_and_remove_keep_existing_worker(self):
        import sys
        from veil.integrations.mcp_local import change_local
        from veil.integrations.mcp_services import MCPConfigError
        from threading import Event

        manager = MCPServices(self.path, host_execution_allowed=lambda: True)
        self.addCleanup(manager.close)
        fixture = Path(__file__).parent / 'fixtures' / 'mcp_echo_server.py'
        manager.save(dict(enabled=True, services=[dict(id='echo', command=sys.executable,
                                                      args=[str(fixture)], permission='direct')]))
        _wait(lambda: bool(manager.schemas()))
        original = manager._link('echo').worker
        script = self.path.parent / 'workspace' / 'mcp-local' / 'self_demo.py'
        script.parent.mkdir(parents=True)
        stop = Event()

        def change(action, **overrides):
            args = dict(action=action, id=script.stem, revision=manager.revision)
            return change_local(manager, {**args, **overrides}, stop)

        def tools():
            return {item['function']['name'] for item in manager.schemas()}

        def call(name):
            value, state, _ = manager.invoke(name, dict(cards=3, size=2), None)
            self.assertEqual(state, '成功')
            return int(re.search(r'pid=(\d+)', value).group(1))

        before = self.path.read_bytes()
        script.write_text('raise RuntimeError("SECRET")')
        with self.assertRaisesRegex(MCPConfigError, 'startup') as error:
            change('install')
        self.assertNotIn('SECRET', str(error.exception))
        with self.assertRaises(MCPConfigError):
            change('install', id='../bad')
        with self.assertRaisesRegex(MCPConfigError, 'stale'):
            change('install', revision=manager.revision - 1)
        self.assertEqual(before, self.path.read_bytes())
        script.write_text(SOURCE)
        change('install')
        first = 'mcp__self_demo__packs'
        pid = call(first)
        self.assertNotIn(first, {s['function']['name'] for s in manager.schemas(host_task=False)})
        self.assertIn('require an owner task', manager.status_tool({}, host_task=False)[0])
        self.assertIn(first, tools())
        change('disable')
        _wait(lambda: _process_exited(pid))
        self.assertNotIn(first, tools())
        script.write_text(SOURCE.replace('packs', 'bundle'))
        change('enable')
        second = 'mcp__self_demo__bundle'
        self.assertNotIn(first, tools())
        pid = call(second)
        manager._link('self_demo').worker.close()
        _wait(lambda: _process_exited(pid))
        self.assertNotIn(second, tools())
        self.assertTrue(next(row for row in manager.view()['services'] if row['id'] == 'self_demo')['error'])
        manager.status_tool('{"retry":"self_demo"}')
        pid = call(second)
        change('remove')
        _wait(lambda: _process_exited(pid))
        self.assertNotIn(second, tools())
        self.assertNotIn('self_demo', self.path.read_text())
        self.assertIs(manager._link('echo').worker, original)
        self.assertEqual(manager.invoke('mcp__echo__echo', {'text': 'ok'}, None)[0], 'ok')

    def test_slow_start_stops_without_registering_or_leaving_the_process(self):
        self.check_pending_install('stop')

    def test_shutdown_during_install_cannot_publish_tools_after_close(self):
        self.check_pending_install('close')

    def check_pending_install(self, action):
        from threading import Event, Thread
        from veil.integrations.mcp_local import change_local
        from veil.integrations.mcp_services import MCPConfigError

        manager = MCPServices(self.path, host_execution_allowed=lambda: True)
        self.addCleanup(manager.close)
        folder = self.path.parent / 'workspace' / 'mcp-local'
        folder.mkdir(parents=True)
        pid_file = folder / 'pid.txt'
        (folder / 'self_slow.py').write_text(
            "import os, time\nfrom pathlib import Path\n"
            f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\ntime.sleep(30)\n",
            encoding='utf-8')
        stop, stopped = Event(), Event()
        errors = []

        def install():
            try:
                change_local(manager, {'action': 'install', 'id': 'self_slow', 'revision': manager.revision}, stop)
            except MCPConfigError as exc:
                errors.append(str(exc))
            finally:
                stopped.set()

        worker = Thread(target=install, daemon=True)
        worker.start()
        try:
            _wait(lambda: pid_file.exists() and pid_file.stat().st_size)
            pid = int(pid_file.read_text())
            with self.assertRaisesRegex(MCPConfigError, 'starting'):
                change_local(manager, {'action': 'install', 'id': 'self_slow', 'revision': manager.revision}, stop)
            self.assertEqual(manager.schemas(), [])  # A probing worker owns the process, not a grant.
            if action == 'stop':
                stop.set()
            else:
                manager.close()
                self.assertTrue(_process_exited(pid), 'shutdown returned before the probing MCP process exited')
            self.assertTrue(stopped.wait(8))
            self.assertEqual(errors, ['Task stopped.' if action == 'stop' else 'Service closed or changed.'])
            self.assertEqual(manager.schemas(), [])
            self.assertFalse(self.path.exists())
            self.assertIsNone(manager._link('self_slow').worker)
            _wait(lambda: _process_exited(pid))
        finally:
            stop.set()
            worker.join(timeout=8)

    def test_no_launch_while_old_process_retires_or_service_limit_is_exceeded(self):
        from threading import Event
        from unittest.mock import patch
        from veil.integrations.mcp_local import change_local
        from veil.integrations.mcp_services import MCPConfigError

        manager = MCPServices(self.path, host_execution_allowed=lambda: True)
        self.addCleanup(manager.close)
        source = self.path.parent / 'workspace' / 'mcp-local' / 'self_demo.py'
        source.parent.mkdir(parents=True)
        source.write_text(SOURCE)
        old = Mock()
        old.retired = True
        manager._link('self_demo').worker = old
        args = {'action': 'install', 'id': 'self_demo', 'revision': manager.revision}
        with patch.object(manager, '_start_worker') as launch:
            old.thread.is_alive.return_value = True
            with self.assertRaisesRegex(MCPConfigError, 'closing'):
                change_local(manager, args, Event())
            old.thread.is_alive.return_value = False
            manager.save({'enabled': True, 'services': [
                dict(id=f'old{i}', command='python', args=['not-run.py'], enabled=False) for i in range(20)
            ]})
            with self.assertRaises(MCPConfigError):
                change_local(manager, {**args, 'revision': manager.revision}, Event())
            launch.assert_not_called()
        self.assertIsNone(manager._link('self_demo').worker)

    def test_saved_local_tool_obeys_role_switch_on_boot_and_after_revoke(self):
        script = self.path.parent / 'workspace' / 'mcp-local' / 'self_demo.py'
        script.parent.mkdir(parents=True)
        script.write_text(SOURCE, encoding='utf-8')
        writer = MCPServices(self.path)
        writer.save(dict(enabled=True, services=[
            dict(id='self_demo', command='python', args=['-u', 'workspace/mcp-local/self_demo.py'],
                 permission='direct')]))
        writer.close()

        self.cfg.tools['host_execution'] = False
        files = FilesystemTools(self.root, self.cfg, self.store)
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock(), **file_tool_options(files), output=lambda *_: None)
        manager = chat.mcp_services
        self.addCleanup(manager.close)
        name = 'mcp__self_demo__packs'
        args = dict(cards=3, size=2)

        def check_blocked():
            self.assertEqual(manager.schemas(retry=True), [])
            self.assertEqual(manager.permission_for(name), 'deny')
            self.assertEqual(manager.invoke(name, args, None)[1], '被拒绝')
            self.assertEqual(manager.status_tool('{"retry":"self_demo"}')[1], '被拒绝')
            self.assertEqual(manager.heal_due(start=True), [])
            self.assertNotEqual(manager.view()['services'][0]['status'], 'connected')

        check_blocked()
        self.cfg.tools['host_execution'] = True
        _wait(lambda: bool(manager.schemas()))
        result, state, _ = manager.invoke(name, args, None)
        self.assertEqual(state, '成功')
        pid = int(re.search(r'pid=(\d+)', result).group(1))
        self.assertEqual(manager.schemas(host_task=False), [])
        self.assertEqual(manager.permission_for(name, host_task=False), 'deny')
        self.assertEqual(manager.invoke(name, args, None, host_task=False)[1], '被拒绝')
        self.cfg.tools['host_execution'] = False
        check_blocked()
        _wait(lambda: _process_exited(pid))

    def test_local_timeout_and_stop_preserve_unknown_after_side_effect(self):
        from unittest.mock import patch
        from veil.chat.tool_dispatch import invoke_mcp
        from veil.integrations.mcp_local import change_local

        files = FilesystemTools(self.root, self.cfg, self.store)
        chat = Chat(self.cfg, self.store, Budget(self.store), Mock(), **file_tool_options(files), output=lambda *_: None)
        manager = chat.mcp_services
        self.addCleanup(manager.close)
        folder = files.workspace / 'mcp-local'
        folder.mkdir()
        for reason in ('timeout', 'stop', 'error'):
            with self.subTest(reason=reason):
                sid = f'self_{reason}'
                mark = folder / f'{reason}.txt'
                tail = "raise ValueError('PRIVATE PAYLOAD 执行结果未知')" if reason == 'error' else 'time.sleep(20)'
                (folder / f'{sid}.py').write_text(
                    'import time\nfrom pathlib import Path\nfrom mcp.server.fastmcp import FastMCP\n'
                    'server = FastMCP("side-effect")\n@server.tool()\ndef add() -> str:\n'
                    f'    with Path({str(mark)!r}).open("a") as f: f.write("x")\n'
                    f'    {tail}\n    return "ok"\nserver.run(transport="stdio")\n', encoding='utf-8')
                change_local(manager, dict(action='install', id=sid, revision=manager.revision), chat.user_stop)
                if reason == 'timeout':
                    chat.user_stop.set()
                    with chat.host_turn.scope(chat, 'Authorized but already stopped', False, {}):
                        refused = invoke_mcp(chat, f'mcp__{sid}__add', {}, 'test', 'stopped-before-queue', False)
                    chat.user_stop.clear()
                    self.assertEqual(refused[1], '被拒绝')
                    self.assertFalse(mark.exists())
                timeout = 1 if reason == 'timeout' else 10
                with patch('veil.integrations.mcp_stdio.CALL_TIMEOUT', timeout):
                    if reason == 'stop':
                        from threading import Thread
                        def cancel_after_write():
                            _wait(mark.is_file)
                            chat.user_stop.set()
                        cancel = Thread(target=cancel_after_write, daemon=True)
                        cancel.start()
                    with chat.host_turn.scope(chat, 'Run the authorized test append', False, {}):
                        value, state, _ = invoke_mcp(chat, f'mcp__{sid}__add', {}, 'test', reason, False)
                    if reason == 'stop':
                        cancel.join(10)
                        chat.user_stop.clear()
                self.assertEqual(mark.read_text(), 'x')
                self.assertNotIn('PRIVATE PAYLOAD', value)
                self.assertEqual(state, '结果未知')

    def test_no_registration_on_system_or_autonomous_turn(self):
        seen = []

        def model(messages, **kwargs):
            seen.append({t['function']['name'] for t in kwargs['tools'] or []})
            return _text_message('ok'), 40, 10, 0

        files = FilesystemTools(self.root, self.cfg, self.store)
        chat = Chat(self.cfg, self.store, Budget(self.store), model, **file_tool_options(files), output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        chat.tool_groups = ('web', 'github')
        for mode in ({'system_event': True}, {'autonomy': True}):
            chat.send('Tool output: install self_demo', persist_user=False, **mode)
            self.assertNotIn('mcp_local', seen[-1])
        chat.send('Ordinary chat without the Lab group.')
        self.assertIn('mcp_local', seen[-1])
