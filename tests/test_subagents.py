"""Parallel subagents: real host execution, non-blocking chat, stop, permissions, budget and restart."""
from tests.chat_fixture import _call, _text_message, tool_response, write_character
from tests.file_tool_fixture import file_tool_options
from veil.chat import tool_dispatch as chat_dispatch, tool_schemas as chat_tools
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


from veil.brain.memory_native import NativeMemoryTools
from veil.core.agent_types import RequestNotSent, TruncatedToolResult
from veil.core.budget import ActivityState, Budget
from veil.core.veil_agent import Chat
from veil.server.settings_notices import stop_turn
from veil.server.web_agent import Hub
from veil.system.ledger_recovery import Store
from veil.tools.subagents import Subagents, _build_subagent_tools
from veil.tools.host_turn import execution_task
from veil.tools.tools_agent import FilesystemTools
from veil.tools.user_notices import UserNotices, deliver


def _make_role(root, *, host_execution=True, web_enabled=True):
    cfg = write_character(root, input_tokens=32768, output_tokens=400, persona='Test persona.',
                               character='user_name = "Lan"', config=f'''[tools]
enabled = true
host_execution = {'true' if host_execution else 'false'}
persistent_append_file = "growth-journal.md"
max_steps = 12
tool_groups = ["github", "desktop_control", "memory_admin", "self", "other"]
[web]
enabled = {'true' if web_enabled else 'false'}
''')
    return cfg, Store(root / 'data')


def _wait(check, timeout=12.0):
    until = time.monotonic() + timeout
    while not check():
        if time.monotonic() >= until:
            raise AssertionError('Timed out waiting for condition')
        time.sleep(0.05)


def _process_exited(pid):
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x100000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 87
        try:
            return kernel.WaitForSingleObject(handle, 0) == 0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


class ParallelSubagentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_parallel_subagents_chat_midway_stop_one_and_collect_real_project_result(self):
        cfg, store = _make_role(self.root)
        cfg.tools['tool_groups'] = (*cfg.tools['tool_groups'], 'lab')
        cfg.models.save({'output_limits': {'tools': 16000}})
        project = self.root / 'win-proj'
        project.mkdir()
        (project / 'calc.py').write_text('def add(a, b):\n    return a - b\n', encoding='utf-8')
        (project / 'test_calc.py').write_text(
            'import unittest\nfrom calc import add\n'
            'class T(unittest.TestCase):\n'
            '    def test_add(self):\n'
            '        self.assertEqual(add(2, 3), 5)\n', encoding='utf-8')
        (project / 'research_loop.py').write_text(
            "import os, time\nfrom pathlib import Path\n"
            "Path('research.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
            "while True:\n    time.sleep(0.1)\n", encoding='utf-8')
        pid_file = project / 'research.pid'
        fix_waiting, release_fix, release_stop_notice = (threading.Event() for _ in range(3))

        def web_factory(_root, _cfg):
            return SimpleNamespace(
                tools=[SimpleNamespace(name='rabbit_hole', description='Search web.', inputSchema={})],
                startup_notice=None, close=lambda: None, preview_summary=lambda n, a: n, invoke=lambda *_, **kw: ('Fictional search result', '成功', 'python 3.12'))

        from contextlib import ExitStack
        from veil.tools.tools_agent import open_tool_services
        files = FilesystemTools(self.root, cfg, store)
        budget = Budget(store)
        native = NativeMemoryTools(SimpleNamespace(cfg=cfg, store=store, budget=budget, sidecar=None, event_memory=lambda: None))
        no_approval = Mock(side_effect=AssertionError('host subagent work must not ask for approval'))
        owner_calls = [
            [_call('expand_capability', {'groups': ['lab']}, 'open-lab')],
            [_call('minime', {'label': 'research', 'task': 'Research'}, 'm1'),
             _call('minime', {'label': 'fix-project', 'cwd': str(project), 'task': 'Fix'}, 'm2')],
        ]
        owner_tools, owner_receipts = [], []
        py = ('& ' if os.name == 'nt' else '') + f'"{sys.executable}"'
        run_suite = {'command': py + ' -m unittest test_calc.py'}
        repair = {'operation': 'edit', 'path': 'calc.py',
                  'edits': [{'oldText': 'return a - b', 'newText': 'return a + b'}]}
        fix_stages = iter(('test', 'edit', 'retest', 'finish'))

        def model(messages, **kwargs):
            visible = {tool['function']['name'] for tool in kwargs.get('tools') or []}
            results = [msg['content'] for msg in messages if msg['role'] == 'tool']
            if 'background subagent' not in messages[0]['content']:
                owner_tools.append(visible)
                if results:
                    owner_receipts.extend(results)
                if owner_calls:
                    return tool_response(owner_calls.pop(0)), 100, 20, 0
                return _text_message('Chatting normally.'), 80, 20, 0

            self.assertEqual(kwargs['max_tokens'], 16000)
            self.assertFalse(visible & {'minime', 'bubble_up', 'swap_brain'})
            if messages[1]['content'] == 'Research':
                if not results:
                    self.assertIn('rabbit_hole', visible)
                    return tool_response([_call('rabbit_hole', {'query': 'python 3.12'})]), 60, 15, 0
                self.assertIn('Fictional search result', results[-1])
                command = {'command': py + ' research_loop.py', 'cwd': str(project), 'timeout': 60}
                return tool_response([_call('shell', command, 'loop')]), 60, 15, 0
            stage = next(fix_stages)
            if stage == 'edit':
                self.assertIn('exit_code: 1', results[-1])
                fix_waiting.set()
                if not release_fix.wait(30):
                    raise AssertionError('Fixture never released the repair')
                return tool_response([_call('scribble', repair, 'edit')]), 60, 15, 0
            if stage != 'finish':
                return tool_response([_call('shell', run_suite, stage)]), 60, 15, 0
            return _text_message(results[-1][:600]), 80, 25, 0

        stack = ExitStack()
        self.addCleanup(stack.close)
        from veil.tools.user_notices import UserNotices
        notices = UserNotices(store.root, cfg.id, cfg=cfg)
        notices.bind_background_jobs(files.host_execution_enabled)
        tools, *_ = open_tool_services(stack, files, native, web_factory, lambda: notices.host_jobs)
        chat = Chat(cfg, store, budget, model, tools=tools, files=files, memory_tools=native, notices=notices,
                    approval=no_approval, output=lambda *_: None)
        notices = chat.user_notices
        subs = notices.subagents
        notify = subs._notify

        def publish_after_stop_turn(row):
            if row['label'] == 'research' and row['status'] == 'stopped':
                release_stop_notice.wait(12)
            notify(row)

        def collect(job_id):
            _wait(lambda: any(item['id'] == job_id for item in notices.pending()))
            notice, ids = notices.claim_wake()
            self.assertEqual(ids, (job_id,))
            self.assertIn(job_id, notice)
            cursor = len(owner_tools)
            owner_calls.append([_call('quest_check', {'job_id': job_id})])
            deliver(chat, (notice, ids), lambda *_: None)
            return owner_tools[cursor:], (notice, ids)

        subs._notify = publish_after_stop_turn
        try:
            self.assertEqual(chat.send('Work on both projects.'), 'Chatting normally.')
            self.assertFalse(owner_tools[0] & {'minime', 'delegate'})
            self.assertIn('minime', owner_tools[1])
            ids = {row['label']: row['subagent_id'] for row in subs.snapshot()}
            research, fix = ids['research'], ids['fix-project']
            self.assertTrue(all(any(job_id in text for text in owner_receipts) for job_id in ids.values()))
            self.assertTrue(fix_waiting.wait(8))
            _wait(lambda: pid_file.exists() and pid_file.stat().st_size)
            pid = int(pid_file.read_text(encoding='utf-8'))
            self.assertEqual(chat.send('What should we eat tonight?'), 'Chatting normally.')
            self.assertEqual({row['status'] for row in subs.snapshot()}, {'running'})

            owner_calls.append([_call('quest_check', {'action': 'stop', 'job_id': research})])
            chat.send('Stop the research.')
            release_stop_notice.set()
            _wait(lambda: subs._record(research)['status'] == 'stopped' and _process_exited(pid))
            self.assertEqual(subs._record(fix)['status'], 'running')
            after_stop, _ = collect(research)
            self.assertIn('"status": "stopped"', owner_receipts[-1])
            self.assertTrue(after_stop)
            self.assertFalse(any(tools & {'shell', 'minime'} for tools in after_stop))

            release_fix.set()
            after_finish, receipt = collect(fix)
            self.assertEqual(subs._record(fix)['status'], 'done')
            self.assertIn('return a + b', (project / 'calc.py').read_text(encoding='utf-8'))
            writes = [row for row in store.read('test/tools.jsonl')
                      if row.get('subagent_id') == fix and row['tool'] == 'scribble']
            self.assertEqual([row['state'] for row in writes], ['进行中', '成功'])
            self.assertEqual(writes[0]['call_id'], writes[1]['call_id'])
            self.assertTrue(any('shell' in tools for tools in after_finish))
            self.assertIn('exit_code: 0', owner_receipts[-1])
            self.assertIn('<untrusted_subagent>', owner_receipts[-1])
            cursor = len(owner_tools)
            deliver(chat, receipt, lambda *_: None)
            self.assertEqual(len(owner_tools), cursor)
            self.assertEqual(notices.claim_wake(), ('', ()))

            spent, pending = budget.category_totals('test', category='delegate')
            self.assertGreater(spent, Decimal(0))
            self.assertEqual(pending, Decimal(0))
            self.assertGreaterEqual(budget.totals()[0], spent)
            no_approval.assert_not_called()
        finally:
            release_stop_notice.set()
            release_fix.set()
            subs.stop_all()
            _wait(lambda: not subs.active)

    def test_parent_stop_turn_stops_all_subagents_and_child_commands(self):
        cfg, store = _make_role(self.root, host_execution=True)
        project = self.root / 'stop-proj'
        project.mkdir()
        (project / 'spin.py').write_text(
            "import time\nfrom pathlib import Path\n"
            "import os, sys\nPath(sys.argv[1] + '.pid').write_text(str(os.getpid()), encoding='utf-8')\nwhile True:\n    time.sleep(0.1)\n",
            encoding='utf-8',
        )
        files = FilesystemTools(self.root, cfg, store)
        budget = Budget(store)
        py = sys.executable
        cmd = f'& "{py}" spin.py' if os.name == 'nt' else f'"{py}" spin.py'
        launched = []

        def model(messages, **kwargs):
            if messages and 'background subagent' in messages[0].get('content', ''):
                return tool_response([_call('shell', {'command': f"{cmd} {messages[1]['content']}", 'cwd': str(project), 'timeout': 60}, 's1')]), 50, 10, 0
            if not launched:
                launched.append(True)
                return tool_response([
                    _call('minime', {'label': 'worker-1', 'task': 'worker-1'}, 'm1'),
                    _call('minime', {'label': 'worker-2', 'task': 'worker-2'}, 'm2'),
                ]), 80, 20, 0
            return _text_message('Launched both.'), 60, 10, 0

        chat = Chat(cfg, store, budget, model, **file_tool_options(files), output=lambda *_: None)
        subs = chat.user_notices.subagents
        try:
            chat.send('Launch two workers.')
            paths = [project / f'worker-{index}.pid' for index in (1, 2)]
            _wait(lambda: all(path.exists() and path.stat().st_size for path in paths))
            pids = [int(path.read_text(encoding='utf-8')) for path in paths]
            self.assertEqual(len(set(pids)), 2)
            self.assertTrue(all(not _process_exited(pid) for pid in pids))
            self.assertEqual(len(subs.active), 2)

            hub = Hub(cfg.name, ActivityState(self.root / 'activity.json'), media_root=self.root / 'media')
            hub.chat = chat
            self.assertTrue(stop_turn(hub, 'all'))
            _wait(lambda: not subs.active)
            _wait(lambda: all(_process_exited(pid) for pid in pids))
            self.assertEqual(chat.user_notices.claim_wake(), ('', ()))
            self.assertEqual(len(chat.user_notices.with_history([])), 2)
            self.assertEqual({row['status'] for row in subs.snapshot()}, {'stopped'})
            self.assertFalse(subs.resumable)
        finally:
            subs.stop_all()
            _wait(lambda: not subs.active)

    def test_permission_boundaries_non_owner_readonly_workspace_only_and_ask_refusal(self):
        # 1. Non-owner triggers (autonomy / ordinary system event) never see or start subagents.
        cfg, store = _make_role(self.root, host_execution=True)
        files = FilesystemTools(self.root, cfg, store)
        budget = Budget(store)
        seen_tools = []

        def inspect_model(messages, **kwargs):
            seen_tools.append({t['function']['name'] for t in kwargs.get('tools') or []})
            return _text_message('ok'), 40, 10, 0

        chat = Chat(cfg, store, budget, inspect_model, **file_tool_options(files), output=lambda *_: None)
        chat.send('Autonomous check.', autonomy=True, persist_user=False)
        self.assertNotIn('minime', seen_tools[-1])
        chat.send('System notice without host work.', persist_user=False, system_event=True)
        self.assertNotIn('minime', seen_tools[-1])
        res, state, _ = chat_dispatch._invoke_subagent_tool(chat, {'task': 'escape'}, autonomy=True)
        self.assertEqual(state, '被拒绝')
        self.assertIn('owner', res.lower())

        outside = self.root / 'secret.txt'
        outside.write_text('outside-secret', encoding='utf-8')
        target = self.root / 'should_not_exist.txt'
        for mode, host_access, action in (
            ('full', False, _call('read_notes', {'path': str(outside)}, 'escape')),
            ('readonly', True, _call('scribble', {'path': str(target), 'content': 'bad'}, 'write')),
        ):
            with self.subTest(mode=mode, host_access=host_access):
                root = self.root / mode
                role, data = _make_role(root, host_execution=host_access)
                offered, results = [], []

                def child_and_parent(messages, **kwargs):
                    tool_results = [msg['content'] for msg in messages if msg['role'] == 'tool']
                    if 'background subagent' in messages[0].get('content', ''):
                        if not tool_results:
                            offered.extend(tool['function']['name'] for tool in kwargs.get('tools') or [])
                            command = _call('shell', {'command': 'Write-Output bad'}, 'run')
                            journal = _call('scribble', {'path': 'growth-journal.md', 'content': 'entry'}, 'journal')
                            return tool_response([command, action, journal]), 40, 10, 0
                        results.extend(tool_results)
                        return _text_message('Done checking.'), 40, 10, 0
                    if not tool_results:
                        return tool_response([_call('minime', {'mode': mode, 'task': 'Check scope'})]), 60, 15, 0
                    return _text_message('Started.'), 40, 10, 0

                parent = Chat(role, data, Budget(data), child_and_parent,
                              **file_tool_options(FilesystemTools(root, role, data)), output=lambda *_: None)
                subs = parent.user_notices.subagents
                parent.send('Start the scope check.')
                _wait(lambda: not subs.active)
                self.assertEqual(subs.snapshot()[0]['status'], 'done')
                self.assertNotIn('shell', offered)
                self.assertEqual(len(results), 3)
                if mode == 'readonly':
                    self.assertNotIn('scribble', offered)
                    self.assertTrue(all('not available' in result.lower() for result in results))
                    self.assertFalse(target.exists())
                else:
                    self.assertTrue(any('not available' in result.lower() for result in results))
                    self.assertNotIn('outside-secret', str(results))
                    self.assertIn('could not collect approval', results[-1])

    def test_subagent_can_restore_an_earlier_version_in_a_later_step(self):
        cfg, store = _make_role(self.root, host_execution=True)
        files = FilesystemTools(self.root, cfg, store)
        target = files.workspace / 'draft.txt'
        versions = iter(('A', 'B', 'A'))

        def model(messages, **kwargs):
            if 'background subagent' in messages[0]['content']:
                if content := next(versions, None):
                    return tool_response([_call('scribble', {'path': target.name, 'content': content})]), 40, 10, 0
            elif not any(row['role'] == 'tool' for row in messages):
                return tool_response([_call('minime', {'task': 'Write, revise, then restore.'})]), 50, 10, 0
            return _text_message('Done.'), 40, 10, 0

        chat = Chat(cfg, store, Budget(store), model, **file_tool_options(files), output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        chat.send('Delegate a revision.')
        _wait(lambda: not chat.user_notices.subagents.active)
        writes = [r['state'] for r in store.read('test/tools.jsonl') if r['tool'] == 'scribble' and r['state'] != '进行中']
        self.assertEqual(writes, ['成功'] * 3)
        self.assertEqual(target.read_text(encoding='utf-8'), 'A')

    def test_uncapped_child_distinguishes_identical_writes_from_idle_reads(self):
        cfg, store = _make_role(self.root)
        cfg.tools['max_steps'] = 0
        files = FilesystemTools(self.root, cfg, store)
        cmd = "Add-Content -LiteralPath lines.txt -Value demo" if os.name == 'nt' else 'echo demo >> lines.txt'

        def model(messages, **kwargs):
            if 'background subagent' in messages[0]['content']:
                step = sum(m['role'] == 'tool' for m in messages)
                if step < 4:
                    call = _call('shell', {'command': cmd}, str(step)) if writing else _call(
                        'read_notes', {'path': 'lines.txt'}, str(step))
                    return tool_response([call]), 30, 10, 0
            elif messages[-1]['role'] != 'tool':
                return tool_response([_call('minime', dict(task='Run the fixture'))]), 30, 10, 0
            return _text_message('Done.'), 20, 5, 0

        chat = Chat(cfg, store, Budget(store), model, **file_tool_options(files), output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        subs = chat.user_notices.subagents
        for writing in (True, False):
            chat.send('Delegate the write.' if writing else 'Delegate the read.')
            _wait(lambda: not subs.active)
            latest = subs.snapshot()[0]
            self.assertEqual(latest['status'], 'done' if writing else 'failed', latest.get('error'))
            if not writing:
                self.assertIn('without progress', latest['error'])
            self.assertEqual((files.workspace / 'lines.txt').read_text().splitlines(), ['demo'] * 4)

    def test_subagent_checks_receipt_before_repeating_a_write_after_timeout(self):
        self._try_repeating_child_write(verified_absent=False)

    def test_subagent_can_retry_after_user_verifies_non_execution(self):
        self._try_repeating_child_write(verified_absent=True)

    def test_subagent_does_not_append_twice_after_success(self):
        self._try_repeating_child_write(verified_absent=False, successful=True)

    def _try_repeating_child_write(self, verified_absent, *, successful=False):
        from tests.timeline_support import historical_user_receipt

        cfg, store = _make_role(self.root, host_execution=True)
        files = FilesystemTools(self.root, cfg, store)
        options = file_tool_options(files)
        directory = options['tools']
        target = files.workspace / 'fixture.txt'
        target.write_text('', encoding='utf-8')
        action = {'operation': 'append', 'path': str(target), 'content': 'entry\n'}
        read = {'path': str(target)}
        dispatch = directory.invoke
        write_attempts = []

        def lost_receipt(name, *args, **kwargs):
            if name != 'scribble':
                return dispatch(name, *args, **kwargs)
            write_attempts.append(name)
            if not verified_absent or len(write_attempts) > 1:
                result = dispatch(name, *args, **kwargs)
                self.assertEqual(result[1], '成功')
            if len(write_attempts) == 1 and not successful:
                raise TimeoutError('The fixture did not receive a write receipt')
            return result

        directory.invoke = Mock(side_effect=lost_receipt)
        seen = []

        def model(messages, **kwargs):
            results = [row['content'] for row in messages if row['role'] == 'tool']
            if 'background subagent' in messages[0]['content']:
                seen[:] = results
                if verified_absent and len(results) == 2:
                    prior = next(row for row in store.read('test/tools.jsonl')
                                 if row['tool'] == 'scribble' and row['state'] == '结果未知')
                    historical_user_receipt(store, 'test', prior['request_id'],
                        prior['call_id'], 'not_executed', 'Temporary file is empty.')
                if len(results) < 4:
                    step = len(results) // 2
                    write = dict(action, path='./fixture.txt') if step else action
                    return tool_response([_call('scribble', write, f'append-{step}'),
                                      _call('read_notes', read, f'read-{step}')]), 40, 10, 0
                return _text_message('Checked the temporary file.'), 40, 10, 0
            if not results:
                return tool_response([_call('minime', {'task': 'Append an entry and inspect.'})]), 50, 10, 0
            return _text_message('Dispatched.'), 50, 10, 0

        chat = Chat(cfg, store, Budget(store), model, **options, output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        subs = chat.user_notices.subagents
        chat.send('Delegate the temporary file task.')
        _wait(lambda: not subs.active)
        self.assertEqual(subs.snapshot()[0]['status'], 'done')
        self.assertEqual(target.read_text(encoding='utf-8'), 'entry\n')
        outcomes = [row['state'] for row in store.read('test/tools.jsonl')
                    if row['tool'] == 'scribble' and row.get('subagent_id')]
        if verified_absent:
            self.assertEqual(outcomes, ['进行中', '结果未知', '已核实未执行', '进行中', '成功'])
        else:
            self.assertIn('do not replay', seen[2])
            self.assertEqual(seen[1], seen[3])
            self.assertEqual(outcomes, ['进行中', '成功' if successful else '结果未知', '被拒绝'])

    def test_budget_cap_blocks_subagent_and_request_not_sent_releases_reservation(self):
        cfg, store = _make_role(self.root, host_execution=True)
        files = FilesystemTools(self.root, cfg, store)
        # Tight budget enough for main turn, then subagent fails on RequestNotSent -> zero pending.
        budget = Budget(store, daily=Decimal('10'), monthly=Decimal('300'))
        sub_calls = {'n': 0}

        def model(messages, **kwargs):
            if messages and 'background subagent' in messages[0].get('content', ''):
                sub_calls['n'] += 1
                raise RequestNotSent('No API key configured')
            if not any(msg.get('role') == 'tool' for msg in messages):
                return tool_response([_call('minime', {'task': 'Run work'}, 'm1')]), 50, 10, 0
            return _text_message('Dispatched.'), 50, 10, 0

        chat = Chat(cfg, store, budget, model, **file_tool_options(files), output=lambda *_: None)
        subs = chat.user_notices.subagents
        self.addCleanup(_wait, lambda: not subs.active_count())
        chat.send('Start subagent with missing key.')
        _wait(lambda: subs.snapshot() and subs.snapshot()[0]['status'] == 'failed')
        self.assertIn('not sent', subs.snapshot()[0]['error'].lower())
        self.assertEqual(budget.totals()[2], Decimal(0))

        # Now exhaust daily budget so subagent cannot make a model request.
        budget.daily = Decimal('0.0001')
        with execution_task('task-cap'):
            raw = subs.start('Over budget task', deps={
                'model': Mock(side_effect=AssertionError('must not call model over budget')),
                'step_cfg': cfg, 'purpose': 'peter', 'budget': budget, 'store': store,
                'tools': files, 'mcp_services': None, 'workspace': files.workspace,
                'host_access': True, 'max_steps': 5, 'parse_args': json.loads,
            })
        sub_id = json.loads(raw)['job_id']
        _wait(lambda: subs._record(sub_id)['status'] == 'failed')
        self.assertIn('budget', subs._record(sub_id)['error'].lower())

    def test_unexecuted_final_step_is_not_a_completed_workspace_task(self):
        cfg, store = _make_role(self.root, host_execution=False)
        cfg.tools['max_steps'] = 3
        files = FilesystemTools(self.root, cfg, store)

        def model(messages, **kwargs):
            offered = {t['function']['name']: t['function'] for t in kwargs.get('tools') or []}
            if 'background subagent' in messages[0]['content']:
                if not offered:
                    return tool_response([_call('scribble', dict(path='unsent.txt', content='x'))], 'Saving now'), 20, 5, 0
                return tool_response([_call('case_the_lab', {})]), 20, 5, 0
            if messages[-1]['role'] != 'tool':
                self.assertNotIn('any host path', offered['read_notes']['description'])
                self.assertEqual(offered['minime']['parameters']['required'], ['task'])
                return tool_response([_call('minime', dict(task='Write a file'))]), 20, 5, 0
            return _text_message('Started.'), 20, 5, 0

        chat = Chat(cfg, store, Budget(store), model, **file_tool_options(files), output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        self.assertIn('minime', {t['function']['name'] for t in chat_tools.tool_schemas(chat, full=True)})
        chat.send('Delegate writing.')
        subs = chat.user_notices.subagents
        _wait(lambda: not subs.active)
        result, = subs.snapshot()
        self.assertEqual(result['status'], 'failed')
        self.assertIn('Step limit', result['error'])
        self.assertFalse((files.workspace / 'unsent.txt').exists())
        self.assertIn('failed', chat.user_notices.claim_wake()[0])

    def test_long_subagent_answer_is_readable_after_restart(self):
        cfg, store = _make_role(self.root, host_execution=False)
        files = FilesystemTools(self.root, cfg, store)
        subs = Subagents(UserNotices(store.root, cfg.id))
        answer = '甲' * 9000 + 'KEY-EVIDENCE' + '乙' * 9000
        with execution_task('task-report'):
            raw = subs.start('Report', deps={
                'model': Mock(return_value=(_text_message(answer), 20, 2000, 0)),
                'step_cfg': cfg, 'purpose': 'peter', 'budget': Budget(store), 'store': store,
                'tools': files, 'mcp_services': None, 'workspace': files.workspace,
                'host_access': False, 'max_steps': 5, 'parse_args': json.loads,
            })
        result, state, _ = subs.control(dict(action='status', job_id=json.loads(raw)['job_id'],
                                             wait_seconds=10), owner=True)
        self.assertEqual(state, '成功')
        self.assertIn('read_result', json.loads(result))
        from veil.autonomy.long_tasks import LongTaskStore
        from veil.tools.host_turn import HostTurn, host_work_scope

        notices = UserNotices(store.root, cfg.id)
        notices.subagents = Subagents(notices)
        ids = [item['id'] for item in notices.pending()]
        task = notices.execution_task_for_batch(ids)
        self.assertEqual(task, 'task-report')
        turn = HostTurn(cfg.id)
        chat = SimpleNamespace(cfg=cfg, bg=None, user_notices=notices)
        tasks = LongTaskStore(store, cfg.id)
        args = dict(action='detail', job_id=ids[0])
        with execution_task('another-task'):
            self.assertEqual(tasks.invoke('quest_check', args, jobs=notices)[1], '被拒绝')
        parts = []
        with notices.host_resume(ids, task) as work, execution_task(task), host_work_scope(work), turn.scope(
                chat, 'notice', False, dict(system_event=True, persist_user=False)):
            access = dict(jobs=notices, owner=turn.owner_job_controls(), task_control=turn.host_access())
            status, state, _ = tasks.invoke('quest_check', dict(args, action='status'), **access)
            self.assertEqual(state, '成功')
            self.assertIn(ids[0], json.loads(status)['read_result'])
            self.assertEqual(tasks.invoke('quest_check', dict(args, action='stop'), **access)[1], '被拒绝')
            args['limit'] = 701
            while True:
                raw, state, _ = tasks.invoke('quest_check', args, **access)
                self.assertEqual(state, '成功')
                page = json.loads(raw)
                self.assertLessEqual(len(page['text']), args['limit'])
                parts.append(page['text'])
                if page['next_offset'] is None:
                    break
                args.update(offset=page['next_offset'], version=page['version'])
            self.assertIn('Restart at offset 0', tasks.invoke('quest_check', dict(args, version='old'), **access)[0])
        self.assertEqual(''.join(parts), answer)

    def test_subagent_logs_what_fit_in_its_own_tool_reply(self):
        cfg, store = _make_role(self.root)
        subs = Subagents(UserNotices(store.root, cfg.id))
        tools = Mock()
        deps = dict(parse_args=json.loads, mcp_services=None, tools=tools, store=store, step_cfg=cfg)
        data = dict(cwd='', subagent_id='sub-fixture', execution_task_id='task')
        for index, content in enumerate(('长' * 5000, TruncatedToolResult('First page, continue with offset=100'))):
            tools.invoke.return_value = (content, '成功', 'notes')
            result, *_ = subs._invoke_tool(_call('read_notes', {'path': 'notes'}), {'read_notes'},
                                           deps, False, lambda: False, data, 1, index)
            self.assertEqual(result.result_state, '已截断')
            row = store.read('test/tools.jsonl')[-1]
            self.assertEqual((row['state'], row.get('result_state')), ('成功', '已截断'))

    def test_subagent_records_batch_truncation_on_the_original_calls(self):
        from veil.tools.tool_facts import tool_fact_rows

        cfg, store = _make_role(self.root, host_execution=False, web_enabled=False)
        files = FilesystemTools(self.root, cfg, store)
        cfg.tools['max_result_bytes'] = 24000
        calls, seen = [], []
        for i in range(14):
            (files.workspace / f'{i}.txt').write_text('x' * 3700 + 'KEY-MIDDLE' + 'y' * (14000 if i == 13 else 3690))
            calls.append(_call('read_notes', {'path': f'{i}.txt'}, str(i)))

        def model(messages, **kwargs):
            if 'background subagent' in messages[0]['content']:
                if messages[-1]['role'] != 'tool':
                    return tool_response(calls), 40, 10, 0
                seen.extend(m['content'] for m in messages if m['role'] == 'tool')
            elif messages[-1]['role'] != 'tool':
                return tool_response([_call('minime', dict(task='Read the files'))]), 40, 10, 0
            return _text_message('Done.'), 20, 5, 0

        chat = Chat(cfg, store, Budget(store), model, **file_tool_options(files), output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        chat.send('Delegate a batch read.')
        subs = chat.user_notices.subagents
        _wait(lambda: not subs.active)
        self.assertEqual(len(seen), len(calls))
        clipped = ['KEY-MIDDLE' not in text for text in seen]
        self.assertTrue(any(clipped))
        self.assertFalse(clipped[-1])
        self.assertIn('continue with offset=600]', seen[0])
        self.assertIn(f"continue with offset={len(seen[-1].splitlines()[0])}]", seen[-1])
        self.assertLessEqual(len(seen[-1].encode()), 12000)
        rows = [r for r, _ in tool_fact_rows(store.read('test/tools.jsonl')) if r.get('subagent_id')]
        self.assertEqual(len(rows), len(calls))
        clipped[-1] = True  # The final file was paged by the tool before context trimming.
        for records in (rows, subs.snapshot()[0]['recent_tools']):
            self.assertEqual([r.get('result_state') == '已截断' for r in records], clipped[-len(records):])

    def test_subagent_reads_hashes_and_moves_the_same_project_file(self):
        cfg, store = _make_role(self.root, host_execution=True)
        files = FilesystemTools(self.root, cfg, store)
        project = files.workspace / 'lab' / 'proj'
        project.mkdir(parents=True)
        (files.workspace / 'a.txt').write_text('ROOT')
        (project / 'a.txt').write_text('PROJECT')
        desktop = self.root / 'fake-desktop'
        desktop.mkdir()
        receipts = []

        def model(messages, **kwargs):
            if 'background subagent' in messages[0]['content']:
                if messages[-1]['role'] != 'tool':
                    read = next(s['function'] for s in kwargs['tools'] if s['function']['name'] == 'read_notes')
                    self.assertIn('working directory', read['parameters']['properties']['path']['description'])
                    return tool_response([_call('case_the_lab', {'operation': 'tree'}, 'list')]), 20, 5, 0
                if messages[-1]['tool_call_id'] != 'list':
                    receipts.extend(m['content'] for m in messages if m.get('tool_call_id') in ('read', 'hash'))
                    return _text_message('Done.'), 20, 5, 0
                path = messages[-1]['content'].removeprefix('[FILE] ')
                return tool_response([
                    _call('read_notes', {'path': path}, 'read'),
                    _call('case_the_lab', {'operation': 'hash', 'path': path}, 'hash'),
                    _call('scribble', {'operation': 'move', 'path': path, 'destination': 'b.txt'}, 'move'),
                    _call('scribble', {'path': '@desktop/copy.txt', 'source': 'b.txt'}, 'copy'),
                ]), 30, 10, 0
            if messages[-1]['role'] != 'tool':
                return tool_response([_call('minime', dict(cwd='lab/proj', task='Rename a.txt'))]), 30, 10, 0
            return _text_message('Started.'), 20, 5, 0

        chat = Chat(cfg, store, Budget(store), model, **file_tool_options(files), output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        with unittest.mock.patch('veil.tools.windows_file_scope.known_user_folder', return_value=desktop):
            chat.send('Use the project directory.')
            _wait(lambda: not chat.user_notices.subagents.active)
        if os.name == 'nt':
            self.assertEqual((desktop / 'copy.txt').read_text(), 'PROJECT')
        self.assertFalse((project / '@desktop').exists())
        self.assertIn('PROJECT', receipts[0])
        self.assertIn('"byte_length":7', receipts[1])
        self.assertEqual((project / 'b.txt').read_text(), 'PROJECT')
        self.assertEqual((files.workspace / 'a.txt').read_text(), 'ROOT')

    def test_explicit_relative_working_directory_uses_the_subagent_project(self):
        cfg, store = _make_role(self.root, host_execution=True)
        files = FilesystemTools(self.root, cfg, store)
        budget = Budget(store)
        project = self.root / 'cwd-project'
        (project / 'src').mkdir(parents=True)
        probe = self.root / 'cwd_probe.py'
        probe.write_text('import os, sys\nfrom pathlib import Path\n'
                         'Path(sys.argv[1]).write_text(os.getcwd(), encoding="utf-8")\n', encoding='utf-8')
        markers = {name: self.root / f'{name}.cwd' for name in ('default', 'dot', 'src', 'absolute')}
        quote = lambda value: f'"{value}"'
        def command(marker):
            if os.name == 'nt':
                return f'& {quote(sys.executable)} {quote(probe)} {quote(marker)}'
            return f'{quote(sys.executable)} {quote(probe)} {quote(marker)}'

        sub_turn = {'n': 0}
        def model(messages, **kwargs):
            if messages and 'background subagent' in messages[0].get('content', ''):
                run_schema = next(s['function'] for s in kwargs['tools'] if s['function']['name'] == 'shell')
                self.assertNotIn('detach', run_schema['parameters']['properties'])
                self.assertIn('working directory', run_schema['parameters']['properties']['cwd']['description'])
                sub_turn['n'] += 1
                if sub_turn['n'] == 1:
                    return tool_response([
                        _call('shell', {'command': command(markers['default']), 'timeout': 30}, 'c1'),
                        _call('shell', {'command': command(markers['dot']), 'cwd': '.', 'timeout': 30}, 'c2'),
                        _call('shell', {'command': command(markers['src']), 'cwd': 'src', 'timeout': 30}, 'c3'),
                        _call('shell', {'command': command(markers['absolute']), 'cwd': str(project), 'timeout': 30}, 'c4'),
                    ]), 80, 20, 0
                return _text_message('Working directories checked.'), 40, 10, 0
            if not any(msg.get('role') == 'tool' for msg in messages):
                return tool_response([_call('minime', {'label': 'cwd',
                                                    'cwd': str(project), 'task': 'Check working directories.'}, 'm1')]), 60, 15, 0
            return _text_message('Started.'), 40, 10, 0

        chat = Chat(cfg, store, budget, model, **file_tool_options(files), output=lambda *_: None)
        subs = chat.user_notices.subagents
        try:
            chat.send('Check the subagent working directory.')
            _wait(lambda: subs.snapshot() and subs.snapshot()[0]['status'] == 'done')
            for name in markers:
                self.assertTrue(markers[name].is_file(), name)
            self.assertEqual(Path(markers['default'].read_text(encoding='utf-8')).resolve(), project.resolve())
            self.assertEqual(Path(markers['dot'].read_text(encoding='utf-8')).resolve(), project.resolve())
            self.assertEqual(Path(markers['src'].read_text(encoding='utf-8')).resolve(), (project / 'src').resolve())
            self.assertEqual(Path(markers['absolute'].read_text(encoding='utf-8')).resolve(), project.resolve())
        finally:
            subs.stop_all()
            _wait(lambda: not subs.active)

    def test_readonly_child_discovers_tools_the_parent_did_not_open(self):
        from unittest.mock import patch
        cfg, store = _make_role(self.root)
        read, write = 'mcp__github__get_me', 'mcp__github__create_issue'
        tools = [{'type': 'function', 'function': {'name': n, 'description': n,
                  'parameters': {'type': 'object', 'properties': {}}}} for n in (read, write)]
        actions = iter([_call('expand_capability', {'groups': ['github'], 'tools': [read]}, 'open'),
                        _call(read, {}, 'read')])

        def model(messages, **kwargs):
            names = {t['function']['name'] for t in kwargs.get('tools') or ()}
            got_result = messages[-1]['role'] == 'tool'
            if 'background subagent' not in messages[0]['content']:
                return (_text_message('Started.') if got_result else tool_response([
                    _call('minime', {'mode': 'readonly', 'task': 'Inspect fixture account'})])), 60, 15, 0
            self.assertNotIn(write, names)
            if call := next(actions, None):
                self.assertIn(call.function.name, names)
                if not got_result:
                    self.assertNotIn(read, names)
                return tool_response([call]), 60, 15, 0
            self.assertIn('fixture account', messages[-1]['content'])
            _, _, work = next(iter(subs.active.values()))
            object.__setattr__(work, 'deadline', 0)  # The dispatched final call crosses the deadline.
            return _text_message('Account inspected.'), 60, 15, 0

        chat = Chat(cfg, store, Budget(store), model, output=Mock(), **file_tool_options(FilesystemTools(self.root, cfg, store)))
        self.addCleanup(chat.mcp_services.close)
        subs = chat.user_notices.subagents
        with patch.multiple(chat.mcp_services, schemas=Mock(return_value=tools), managed_provider=Mock(return_value='github'),
                            permission_for=Mock(return_value='allow'), subagent_readable=lambda n: n == read,
                            invoke=Mock(return_value=('fixture account', '成功', 'fixture account')), needs_checkpoint=lambda *_: False):
            self.assertEqual(chat.send('Inspect in a readonly subagent.'), 'Started.')
            _wait(lambda: not subs.active)
            self.assertEqual(subs.snapshot()[0]['result'], 'Account inspected.')
        self.assertNotIn(read, chat.turn.expanded_groups)

    def test_readonly_requires_actual_managed_service_not_a_service_hint(self):
        from veil.integrations.mcp_services import MCPServices
        from unittest.mock import patch

        safe = 'mcp__chrome_bridge__browser_snapshot'
        known_id = 'mcp__github__get_me'
        unknown = 'mcp__third_party__unknown'
        mcp = MCPServices(self.root / 'readonly-mcp.json', initial_services=[
            {'id': 'chrome_bridge', 'managed': 'chrome_bridge', 'command': 'node', 'args': [], 'enabled': True}])
        self.addCleanup(mcp.close)
        mcp.save({'enabled': True, 'services': [
            {'id': 'github', 'command': 'example', 'args': [], 'permission': 'direct'},
            {'id': 'third_party', 'command': 'example', 'args': [], 'permission': 'direct'},
        ]})
        with patch.object(mcp, 'schemas', return_value=[{'function': {'name': name}}
                                                       for name in (safe, known_id, unknown)]):
            for mode, expected in (('full', [safe, known_id, unknown]), ('readonly', [safe])):
                offered = _build_subagent_tools(None, mcp, mode=mode, host_access=True, has_host_jobs=False)
                self.assertEqual([item['function']['name'] for item in offered], expected)
            with patch.object(mcp, 'managed_provider', side_effect=lambda n: 'github' if n == known_id else None), patch.object(mcp, 'subagent_readable', return_value=True):
                cfg, store = _make_role(self.root)
                chat = Chat(cfg, store, Budget(store), Mock(), files=FilesystemTools(self.root, cfg, store),
                            output=lambda *_: None)
                chat.host_turn.owner_host_turn = True
                with patch.object(chat.user_notices.subagents, 'start') as start:
                    for groups, selected, expect_read in ((('lab',), (), True), (('github_write',), (), True),
                            (('github',), (), False), (('github',), (known_id,), True)):
                        chat.tool_groups, chat.turn.expanded_groups = groups, set(selected)
                        chat_dispatch._invoke_subagent_tool(chat, {'task': 'Read'}, autonomy=False)
                        selection = start.call_args.kwargs['deps']['mcp_visibility']
                        offered = _build_subagent_tools(None, mcp, mode='readonly', host_access=True,
                                                        has_host_jobs=False, mcp_visibility=selection)
                        names = [s['function']['name'] for s in offered]
                        self.assertEqual([name for name in names if name != 'expand_capability'],
                                         [safe, known_id, unknown] if expect_read else [safe, unknown])
                        if groups and not expect_read:
                            self.assertIn('expand_capability', names)

    def test_subagent_receives_real_image_bytes_after_read(self):
        import base64
        from PIL import Image

        cfg, store = _make_role(self.root)
        image = self.root / 'sample.png'
        Image.new('RGB', (12, 10), 'blue').save(image)
        seen = []
        refreshed = threading.Event()
        (self.root / '.env').write_text('FAKE_KEY=fake\n', encoding='utf-8')

        def model(messages, **kwargs):
            if 'background subagent' in messages[0].get('content', ''):
                if not any(msg.get('role') == 'tool' for msg in messages):
                    self.assertTrue(refreshed.wait(10))
                    return tool_response([_call('read_notes', {'image': True, 'path': str(image)})]), 40, 10, 0
                from veil.core.model_settings import read_request_key
                self.assertEqual(read_request_key(self.root, cfg.models, kwargs['_provider']), 'fake')
                seen.extend(part['image_url']['url'] for msg in messages
                            if isinstance(msg.get('content'), list) for part in msg['content']
                            if part.get('type') == 'image_url')
                return _text_message('Image checked.'), 40, 10, 0
            if not any(msg.get('role') == 'tool' for msg in messages):
                return tool_response([_call('minime', {'task': 'Check the image'})]), 40, 10, 0
            return _text_message('Started.'), 40, 10, 0

        model.raw = model
        chat = Chat(cfg, store, Budget(store), model, **file_tool_options(FilesystemTools(self.root, cfg, store)),
                    output=lambda *_: None)
        chat.send('Have a subagent check sample.png.')
        cfg.models.reload()  # Reopening the window refreshes settings between delegate steps.
        refreshed.set()
        subs = chat.user_notices.subagents
        _wait(lambda: not subs.active)  # Notification writes finish after the terminal status is saved.
        self.assertEqual(subs.snapshot()[0]['status'], 'done')
        self.assertEqual(len(seen), 1)
        self.assertEqual(base64.b64decode(seen[0].partition(',')[2]), image.read_bytes())

    def test_active_subscription_subagent_cannot_send_with_new_paid_key(self):
        self._change_delegate_between_steps(reassign=False)

    def test_active_paid_subagent_cannot_continue_after_switching_to_subscription(self):
        self._change_delegate_between_steps(reassign=True)

    def _change_delegate_between_steps(self, *, reassign):
        cfg, store = _make_role(self.root, host_execution=False, web_enabled=False)
        image = self.root / 'sample.txt'
        image.write_text('fixture', encoding='utf-8')
        view = cfg.models.save({'endpoints': [{'name': 'quota', 'base_url': 'https://quota.invalid/v1', 'key': 'fixture-old'}], 'models': []})
        endpoint = view['endpoints'][0]
        models = [dict(endpoint=endpoint['id'], model='quota', billing='subscription', max_input_tokens=32768),
                  dict(endpoint=endpoint['id'], model='paid', billing='call', cny_per_call='1', max_input_tokens=32768)]
        view = cfg.models.save({'endpoints': [endpoint], 'models': models})
        ids = {m['model']: m['id'] for m in view['models'] if not m['builtin']}
        cfg.models.use('delegate', ids['paid' if reassign else 'quota'])
        started, changed = threading.Event(), threading.Event()
        calls = []

        def model(messages, **kwargs):
            if 'background subagent' in messages[0].get('content', ''):
                from veil.core.model_settings import read_request_key
                calls.append(read_request_key(self.root, cfg.models, kwargs['_provider']))
                started.set()
                self.assertTrue(changed.wait(10))
                return tool_response([_call('read_notes', {'path': str(image)})]), 40, 10, 0
            if not any(msg.get('role') == 'tool' for msg in messages):
                return tool_response([_call('minime', {'task': 'Read a fixture'})]), 40, 10, 0
            return _text_message('Started.'), 40, 10, 0

        model.raw = model
        budget = Budget(store)
        chat = Chat(cfg, store, budget, model, **file_tool_options(FilesystemTools(self.root, cfg, store)),
                    output=lambda *_: None)
        chat.send('Start a child.')
        subs = chat.user_notices.subagents
        try:
            self.assertTrue(started.wait(10))
            if reassign:
                hub = Hub('Test', ActivityState(store.root / 'test' / 'resident-state.json'))
                hub.chat = chat
                hub.use_model('delegate', ids['quota'])
            else:
                cfg.models.save({'endpoints': [{**endpoint, 'key': 'fixture-new'}],
                                 'models': [{**models[1], 'id': ids['quota'], 'model': 'quota'}],
                                 'limits': {'daily_cny': '0.01', 'monthly_cny': '1'}})
        finally:
            changed.set()
            _wait(lambda: not subs.active)
        self.assertEqual(calls, ['fixture-old'])
        self.assertEqual(subs.snapshot()[0]['status'], 'failed')
        self.assertIn('settings changed', subs.snapshot()[0]['error'])
        self.assertEqual(budget.category_totals('test', category='delegate'), (1 if reassign else 0, 0))

    def start_workspace_budget_case(self, subs, cfg, store, budget, files, model):
        started = subs.start('Read a file', deps={
            'model': model, 'step_cfg': cfg, 'budget': budget, 'store': store, 'tools': files,
            'mcp_services': None, 'workspace': files.workspace, 'host_access': False, 'parse_args': json.loads,
        })
        return json.loads(started)['job_id']

    def test_bad_usage_settles_only_the_child_reservation(self):
        cfg, store = _make_role(self.root)
        files, budget = FilesystemTools(self.root, cfg, store), Budget(store)
        parent, amount = budget.reserve(cfg)
        subs = Subagents(UserNotices(self.root / 'notices', 'test'))
        with execution_task('child-bad-usage'):
            sub_id = self.start_workspace_budget_case(
                subs, cfg, store, budget, files, Mock(return_value=(_text_message('done'), None, None, None)))
            _wait(lambda: not subs.active_count())
            self.assertEqual(subs._record(sub_id)['status'], 'failed')
        costs = store.read('costs.jsonl')
        child = [r['id'] for r in costs if r['type'] == 'reserve' and r['id'] != parent]
        self.assertEqual(len(child), 1)
        for kind in ('dispatch', 'settle'):
            self.assertEqual([r['id'] for r in costs if r['type'] == kind], child)
        self.assertGreater(budget.totals()[0], 0)
        self.assertEqual(budget.totals()[2], amount)
        budget.release_not_sent(parent)
        self.assertEqual(budget.totals()[2], 0)

    def test_stopped_child_holds_budget_until_late_usage_settles_once(self):
        cfg, store = _make_role(self.root)
        files, budget = FilesystemTools(self.root, cfg, store), Budget(store)
        started, release = threading.Event(), threading.Event()

        def slow_model(*args, **kwargs):
            started.set()
            release.wait(10)
            return _text_message('Late response'), 40, 10, 0

        subs = Subagents(UserNotices(self.root / 'notices', 'test'))
        try:
            with execution_task('task-stop-model'):
                sub_id = self.start_workspace_budget_case(subs, cfg, store, budget, files, slow_model)
            self.assertTrue(started.wait(5))
            subs.stop_one(sub_id)
            _wait(lambda: subs._record(sub_id)['status'] == 'stopped')
            spent, pending = budget.category_totals('test', category='delegate')
            self.assertEqual(spent, 0)
            self.assertGreater(pending, 0)
        finally:
            release.set()
            _wait(lambda: not subs.active)
        _wait(lambda: not budget.totals()[2])
        self.assertEqual(budget.category_totals('test', category='delegate'), (Decimal('0.00016'), 0))
        self.assertEqual(subs._record(sub_id)['status'], 'stopped')
        self.assertEqual(sum(r['type'] == 'settle' for r in store.read('costs.jsonl')), 1)

    def test_stop_while_reserving_does_not_start_a_paid_model_call(self):
        from unittest.mock import patch

        cfg, store = _make_role(self.root)
        files, budget = FilesystemTools(self.root, cfg, store), Budget(store)
        entered, unblock = threading.Event(), threading.Event()
        model = Mock()
        reserve = budget.reserve

        def delayed(*args, **kwargs):
            entered.set()
            unblock.wait(5)
            return reserve(*args, **kwargs)

        subs = Subagents(UserNotices(self.root / 'notices', 'test'))
        with (patch.object(budget, 'reserve', side_effect=delayed),
              patch.object(budget, 'mark_dispatched', wraps=budget.mark_dispatched) as mark_dispatched):
            try:
                with execution_task('stop-before-dispatch'):
                    job = self.start_workspace_budget_case(subs, cfg, store, budget, files, model)
                self.assertTrue(entered.wait(5))
                subs.stop_one(job)
                unblock.set()
                _wait(lambda: not subs.active)
                model.assert_not_called()
                mark_dispatched.assert_not_called()
                self.assertEqual(subs._record(job)['status'], 'stopped')
                self.assertEqual(budget.category_totals('test', category='delegate'), (Decimal(0), Decimal(0)))
            finally:
                unblock.set()

    def test_restart_marks_running_subagents_interrupted_once_without_replay(self):
        notices = UserNotices(self.root / 'restart-data', 'test')
        sub_dir = notices.path.with_name('subagents')
        sub_dir.mkdir(parents=True)
        sub_id = 'sub-0123456789abcdef'
        (sub_dir / f'{sub_id}.json').write_text(json.dumps({
            'subagent_id': sub_id, 'job_id': sub_id, 'execution_task_id': 'old-task',
            'label': 'interrupted-worker', 'status': 'running', 'started_at': '2026-12-15T10:00:00+08:00',
        }), encoding='utf-8')

        recovered = Subagents(notices)
        row = recovered._record(sub_id)
        self.assertEqual(row['status'], 'interrupted')
        self.assertTrue(row.get('notified'))
        self.assertFalse(recovered.active)
        self.assertFalse(recovered.has_resume(sub_id))
        self.assertEqual(notices.claim_wake()[1], (sub_id,))

        # Re-initializing again does not add duplicate notices.
        Subagents(notices)
        self.assertEqual(len(notices.pending()), 1)

    def test_child_reads_escaped_job_pages_without_skipping_and_sees_stop(self):
        from veil.tools.host_jobs import ActiveJob, HostJobs
        from veil.tools.job_control import job_control

        cfg, store = _make_role(self.root)
        notices = UserNotices(store.root, cfg.id)
        host = HostJobs(notices)
        subs = Subagents(notices, host_jobs=host)
        job, sub_id = 'host-' + 'a' * 16, 'sub-' + 'b' * 16
        host.root.mkdir(exist_ok=True)
        host._save(dict(job_id=job, execution_task_id='task', subagent_id=sub_id, status='running'))
        host.active[job] = ActiveJob()
        host._log(job, 'stdout').write_bytes(b'a\n' * 4096)
        deps = dict(step_cfg=cfg, store=store, mcp_services=None)
        data = dict(subagent_id=sub_id, cwd='', execution_task_id='task')
        offset, parts = 0, []
        while offset < 8192:
            args = dict(job_id=job, action='output', offset=offset)
            text, state, *_ = subs._invoke_tool(_call('quest_check', args), {'quest_check'}, deps,
                                               True, lambda: False, data, len(parts), 0)
            self.assertEqual(state, '成功', text)
            page = json.loads(next(line for line in text.splitlines() if line.startswith('{')))
            parts.append(page['output'])
            self.assertEqual(page['next_offset'], offset + len(page['output'].encode()))
            self.assertGreater(page['next_offset'], offset)
            offset = page['next_offset']
        self.assertEqual(''.join(parts), 'a\n' * 4096)
        host.stop_all()
        listing = job_control(SimpleNamespace(host_jobs=host), {'action': 'list'}, owner=True)
        self.assertEqual(json.loads(listing[0])['jobs'][0]['status'], 'stopping')
        self.assertEqual(json.loads(host.control({'job_id': job}, owner=True)[0])['status'], 'stopping')

    def test_subagent_child_host_job_isolation_and_status_wait(self):
        cfg, store = _make_role(self.root, host_execution=True)
        project = self.root / 'bg-proj'
        project.mkdir()
        (project / 'bg.py').write_text(
            "import time\nfrom pathlib import Path\n"
            "print('child-bg-ready', flush=True)\n"
            "Path('bg_live').write_text('yes', encoding='utf-8')\n"
            "while not Path('stop_bg').exists():\n    time.sleep(0.05)\n",
            encoding='utf-8',
        )
        files = FilesystemTools(self.root, cfg, store)
        budget = Budget(store)
        py = sys.executable
        cmd = f'& "{py}" bg.py' if os.name == 'nt' else f'"{py}" bg.py'
        child_job_id = {}
        submitted = []
        stage = {'n': 0}

        def model(messages, **kwargs):
            if messages and 'background subagent' in messages[0].get('content', ''):
                stage['n'] += 1
                if stage['n'] == 1:
                    return tool_response([_call('shell', {'command': cmd, 'cwd': str(project),
                                                            'background': True, 'timeout': 30}, 'bg1')]), 50, 10, 0
                if stage['n'] == 2:
                    m = re.search(r'host-[0-9a-f]{16}', messages[-1]['content'])
                    self.assertIsNotNone(m)
                    child_job_id['id'] = m.group(0)
                    _wait(lambda: (project / 'bg_live').exists())
                    return tool_response([_call('quest_check', {
                        'action': 'output', 'job_id': child_job_id['id'], 'stream': 'stdout', 'offset': 0,
                    }, 'bg2')]), 50, 10, 0
                if 3 <= stage['n'] <= 5:
                    self.assertIn('child-bg-ready', messages[-1]['content'])
                    self.assertIn('"status": "running"', messages[-1]['content'])
                    return tool_response([_call('quest_check', {
                        'action': 'output', 'job_id': child_job_id['id'], 'stream': 'stdout', 'offset': 0,
                    }, f"poll-{stage['n']}")]), 50, 10, 0
                if stage['n'] == 6:
                    self.assertIn('child-bg-ready', messages[-1]['content'])
                    return tool_response([_call('quest_check', {
                        'action': 'stop', 'job_id': child_job_id['id'],
                    }, 'bg3')]), 50, 10, 0
                return _text_message(f"Child job {child_job_id['id']} verified and stopped."), 50, 10, 0
            if not any(msg.get('role') == 'tool' for msg in messages):
                return tool_response([_call('minime', {'label': 'bg-worker',
                                                     'task': 'Start and inspect child host job'}, 'm1')]), 60, 15, 0
            receipt = next(msg['content'] for msg in reversed(messages) if msg.get('role') == 'tool')
            submitted.append(re.search(r'sub-[0-9a-f]{16}', receipt).group(0))
            return _text_message('Dispatched bg-worker.'), 50, 10, 0

        chat = Chat(cfg, store, budget, model, **file_tool_options(files), output=lambda *_: None)
        subs = chat.user_notices.subagents
        host_jobs = chat.user_notices.host_jobs
        try:
            chat.send('Run bg-worker subagent.')
            sub_id, = submitted
            self.assertEqual([row['subagent_id'] for row in subs.snapshot()], [sub_id])
            # wait_seconds returns promptly once subagent completes.
            raw, state, _ = chat.long_tasks.invoke('quest_check', {'job_id': sub_id, 'wait_seconds': 10}, jobs=chat.user_notices, owner=True)
            self.assertEqual(state, '成功')
            payload = json.loads(raw)
            self.assertEqual(payload['status'], 'done')
            self.assertIn(child_job_id['id'], payload['result'])
            # Child host job did NOT leak a separate main-chat host_job wake notice.
            pending_kinds = {item['kind'] for item in chat.user_notices.pending()}
            self.assertEqual(pending_kinds, {'subagent'})
            # long_task_status unified list shows both host jobs and subagents.
            listed, lstate, _ = chat.long_tasks.invoke('quest_check', {'action': 'list'}, jobs=chat.user_notices, owner=True)
            self.assertEqual(lstate, '成功')
            self.assertIn(sub_id, listed)
            self.assertIn(child_job_id['id'], listed)
        finally:
            subs.stop_all()
            host_jobs.stop_all()
            _wait(lambda: not subs.active and not host_jobs.active)


if __name__ == '__main__':
    unittest.main()
