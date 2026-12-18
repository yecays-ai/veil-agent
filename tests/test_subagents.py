"""Parallel subagents: real host execution, non-blocking chat, stop, permissions, budget and restart."""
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

from veil.brain.memory_native import NativeMemoryTools, ToolSet
from veil.core.agent_types import RequestNotSent
from veil.core.budget import ActivityState, Budget
from veil.core.character_config import load_character
from veil.core.veil_agent import Chat
from veil.server.settings_notices import stop_turn
from veil.server.web_agent import Hub
from veil.system.ledger_recovery import Store
from veil.tools.subagents import Subagents, _build_subagent_tools
from veil.tools.tool_access import execution_task
from veil.tools.tools_agent import FilesystemTools
from veil.tools.user_notices import UserNotices, deliver


def _tool_msg(calls, content=None):
    payload = {
        'role': 'assistant',
        'content': content,
        'tool_calls': [
            {'id': c.id, 'type': 'function', 'function': {'name': c.function.name, 'arguments': c.function.arguments}}
            for c in calls
        ],
    }
    return SimpleNamespace(
        content=content, tool_calls=list(calls), reasoning_content='',
        model_dump=lambda **kw: payload,
    )


def _text_msg(text):
    return SimpleNamespace(
        content=text, tool_calls=[], reasoning_content='',
        model_dump=lambda **kw: {'role': 'assistant', 'content': text},
    )


def _call(name, args, call_id='c1'):
    return SimpleNamespace(id=call_id, type='function',
                           function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def _make_role(root, *, host_execution=True, web_enabled=True):
    (root / 'characters' / 'test').mkdir(parents=True, exist_ok=True)
    (root / 'persona').mkdir(exist_ok=True)
    (root / 'persona' / 'test.md').write_text('Test persona.', encoding='utf-8')
    (root / 'characters' / 'test' / 'character.toml').write_text(f'''name = "Test"
user_name = "Lan"
provider = "fake"
persona = "persona/test.md"
max_output_tokens = 400
[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 32768
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"
[tools]
enabled = true
host_execution = {'true' if host_execution else 'false'}
persistent_append_file = "growth-journal.md"
max_steps = 12
tool_groups = ["github", "desktop_control", "memory_admin", "lab", "self", "other"]
[web]
enabled = {'true' if web_enabled else 'false'}
''', encoding='utf-8')
    cfg = load_character(root, 'test')
    store = Store(root / 'data')
    return cfg, store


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
        cfg, store = _make_role(self.root, host_execution=True)
        cfg.provider['provider_output_tokens'] = 16000
        project = self.root / 'win-proj'
        project.mkdir()
        (project / 'calc.py').write_text('def add(a, b):\n    return a - b\n', encoding='utf-8')
        (project / 'test_calc.py').write_text(
            'import unittest\nfrom calc import add\n'
            'class T(unittest.TestCase):\n'
            '    def test_add(self):\n'
            '        self.assertEqual(add(2, 3), 5)\n',
            encoding='utf-8',
        )
        (project / 'research_loop.py').write_text("import os, time\nfrom pathlib import Path\nPath('research.pid').write_text(str(os.getpid()), encoding='utf-8')\nwhile True:\n    time.sleep(0.1)\n", encoding='utf-8')
        release_fix = threading.Event()
        research_started = threading.Event()
        fix_step1_done = threading.Event()

        def fake_web_factory(_root, _cfg):
            return SimpleNamespace(
                tools=[SimpleNamespace(
                    name='web_search', description='Search web.',
                    inputSchema={'type': 'object', 'properties': {'query': {'type': 'string'}}, 'required': ['query']},
                )],
                startup_notice=None,
                invoke=lambda name, args, approval: ('Mock doc result: Python 3.12', '成功', args.get('query', '')),
            )

        files = FilesystemTools(self.root, cfg, store, web_factory=fake_web_factory)
        budget = Budget(store)
        native = NativeMemoryTools(SimpleNamespace(
            cfg=cfg, store=store, budget=budget, event_memory=lambda _model: None))
        no_approval = Mock(side_effect=AssertionError('must not ask approval for host subagent task'))

        main_planned = []
        main_results = []
        main_schemas = []
        sub_ids = {}
        py = sys.executable
        run_tests = f'& "{py}" -m unittest test_calc.py' if os.name == 'nt' else f'"{py}" -m unittest test_calc.py'
        run_loop = f'& "{py}" research_loop.py' if os.name == 'nt' else f'"{py}" research_loop.py'
        fix_stage = {'n': 0}
        research_stage = {'n': 0}

        def model(messages, **kwargs):
            # Distinguish subagent requests by system prompt.
            sys_text = messages[0].get('content', '') if messages else ''
            if 'background subagent' in sys_text:
                user_text = messages[1].get('content', '')
                offered_names = {t['function']['name'] for t in kwargs.get('tools') or []}
                self.assertEqual(kwargs['max_tokens'], 16000)
                self.assertNotIn('subagent', offered_names)
                self.assertNotIn('send_message', offered_names)
                self.assertNotIn('model_routing', offered_names)
                if 'RESEARCH_TASK' in user_text:
                    research_stage['n'] += 1
                    if research_stage['n'] == 1:
                        research_started.set()
                        return _tool_msg([_call('web_search', {'query': 'python 3.12'}, 'r1')]), 60, 15, 0
                    return _tool_msg([_call('run_command', {'command': run_loop, 'cwd': str(project), 'timeout': 60}, 'r2')]), 60, 15, 0
                if 'FIX_TASK' in user_text:
                    fix_stage['n'] += 1
                    if fix_stage['n'] == 1:
                        return _tool_msg([_call('run_command', {'command': run_tests}, 'f1')]), 60, 15, 0
                    if fix_stage['n'] == 2:
                        fix_step1_done.set()
                        release_fix.wait(timeout=10)
                        return _tool_msg([_call('write_file', {'operation': 'edit',
                            'path': 'calc.py',
                            'edits': [{'oldText': 'return a - b', 'newText': 'return a + b'}],
                        }, 'f2')]), 60, 15, 0
                    if fix_stage['n'] == 3:
                        return _tool_msg([_call('run_command', {'command': run_tests}, 'f3')]), 60, 15, 0
                    last_tool = messages[-1].get('content', '')
                    return _text_msg(f'Fixed calc.py and tests passed. Evidence: {last_tool[:600]}'), 80, 25, 0
                raise AssertionError(f'Unexpected subagent task: {user_text}')

            # Main Peter chat turns.
            main_schemas.append({t['function']['name'] for t in kwargs.get('tools') or []})
            for msg in messages:
                if msg.get('role') == 'tool':
                    content = msg['content']
                    if content not in main_results:
                        main_results.append(content)
                    for m in re.finditer(r'sub-[0-9a-f]{16}', content):
                        if '"label": "research"' in content:
                            sub_ids['research'] = m.group(0)
                        elif '"label": "fix-project"' in content:
                            sub_ids['fix'] = m.group(0)
            if main_planned:
                calls = main_planned.pop(0)
                return _tool_msg(calls), 100, 20, 0
            return _text_msg('Chatting normally while subagents work.'), 80, 20, 0

        chat = Chat(cfg, store, budget, model, tools=ToolSet(files, native),
                    approval=no_approval, output=lambda *_: None)
        subs = chat.user_notices.subagents
        publish_stop_receipt = threading.Event()
        notify = subs._notify

        def notify_after_owner_turn(data):
            # A fast receipt can otherwise be consumed by the stop reply itself.
            if data['label'] == 'research' and data['status'] == 'stopped':
                publish_stop_receipt.wait(timeout=12)
            notify(data)

        subs._notify = notify_after_owner_turn
        try:
            # 1. Dispatch both subagents in parallel in one owner turn.
            main_planned.append([
                _call('subagent', {'action': 'start', 'label': 'research', 'task': 'RESEARCH_TASK look up docs'}, 'm1'),
                _call('subagent', {'action': 'start', 'label': 'fix-project', 'cwd': str(project),
                                   'task': 'FIX_TASK fix calc.py and run unittest'}, 'm2'),
            ])
            main_planned.insert(0, [_call('expand_capability', {'groups': ['lab']}, 'open-lab')])
            reply1 = chat.send('Split these two jobs to two subagents.')
            self.assertNotIn('subagent', main_schemas[0])
            self.assertIn('subagent', main_schemas[1])
            self.assertEqual(reply1, 'Chatting normally while subagents work.')
            self.assertNotIn('delegate', main_schemas[0])
            self.assertIn('research', sub_ids)
            self.assertIn('fix', sub_ids)

            # Wait until both subagents are genuinely running concurrently.
            self.assertTrue(research_started.wait(timeout=8))
            self.assertTrue(fix_step1_done.wait(timeout=8))
            _wait(lambda: (project / 'research.pid').exists() and (project / 'research.pid').stat().st_size)

            # 2. Lan chats midway -> Peter answers immediately; both subagents keep running untouched.
            mid_reply = chat.send('Hey Peter, what should we eat tonight?')
            self.assertEqual(mid_reply, 'Chatting normally while subagents work.')
            by_id = {row['subagent_id']: row['status'] for row in subs.snapshot()}
            self.assertEqual(by_id[sub_ids['research']], 'running')
            self.assertEqual(by_id[sub_ids['fix']], 'running')

            # 3. Stop ONLY the research subagent -> its process tree terminates, fix-project stays running.
            main_planned.append([_call('subagent', {'action': 'stop', 'subagent_id': sub_ids['research']}, 'm3')])
            chat.send('Stop the research subagent.')
            publish_stop_receipt.set()
            _wait(lambda: subs._record(sub_ids['research'])['status'] == 'stopped')
            _wait(lambda: _process_exited(int((project / 'research.pid').read_text(encoding='utf-8'))))
            self.assertEqual(subs._record(sub_ids['fix'])['status'], 'running')

            # Stopped subagent notice does NOT grant host execution.
            _wait(lambda: any(item['id'] == sub_ids['research'] for item in chat.user_notices.pending()))
            s_notice, s_ids = chat.user_notices.claim_wake()
            self.assertEqual(s_ids, (sub_ids['research'],))
            cursor = len(main_schemas)
            main_planned.append([_call('long_task_status', {'job_id': sub_ids['research']}, 'ms')])
            deliver(chat, (s_notice, s_ids), lambda *_: None)
            self.assertIn('"status": "stopped"', main_results[-1])
            self.assertTrue(main_schemas[cursor:])
            self.assertTrue(all('run_command' not in s and 'subagent' not in s for s in main_schemas[cursor:]))

            # 4. Let fix-project finish -> verify real disk fix + completion wake + Peter collects results!
            release_fix.set()
            _wait(lambda: subs._record(sub_ids['fix'])['status'] == 'done')
            self.assertIn('return a + b', (project / 'calc.py').read_text(encoding='utf-8'))

            _wait(lambda: any(item['id'] == sub_ids['fix'] for item in chat.user_notices.pending()))
            f_notice, f_ids = chat.user_notices.claim_wake()
            self.assertEqual(f_ids, (sub_ids['fix'],))
            self.assertIn(sub_ids['fix'], f_notice)

            main_planned.append([_call('long_task_status', {'job_id': sub_ids['fix']}, 'm4')])
            cursor = len(main_schemas)
            deliver(chat, (f_notice, f_ids), lambda *_: None)
            self.assertTrue(any('run_command' in s for s in main_schemas[cursor:]))
            self.assertIn('exit_code: 0', main_results[-1])
            self.assertIn('<untrusted_subagent>', main_results[-1])

            # 5. Completed receipt is never delivered twice.
            cursor = len(main_schemas)
            deliver(chat, (f_notice, f_ids), lambda *_: None)
            self.assertEqual(len(main_schemas), cursor)
            self.assertEqual(chat.user_notices.claim_wake(), ('', ()))

            # 6. Subagent spend is recorded in the shared ledger under delegate category.
            sub_spend, sub_pending = budget.category_totals('test', category='delegate')
            self.assertGreater(sub_spend, Decimal(0))
            self.assertEqual(sub_pending, Decimal(0))
            self.assertGreaterEqual(budget.totals()[0], sub_spend)
            no_approval.assert_not_called()
        finally:
            publish_stop_receipt.set()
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
                return _tool_msg([_call('run_command', {'command': f"{cmd} {messages[1]['content']}", 'cwd': str(project), 'timeout': 60}, 's1')]), 50, 10, 0
            if not launched:
                launched.append(True)
                return _tool_msg([
                    _call('subagent', {'action': 'start', 'label': 'worker-1', 'task': 'worker-1'}, 'm1'),
                    _call('subagent', {'action': 'start', 'label': 'worker-2', 'task': 'worker-2'}, 'm2'),
                ]), 80, 20, 0
            return _text_msg('Launched both.'), 60, 10, 0

        chat = Chat(cfg, store, budget, model, tools=files, output=lambda *_: None)
        subs = chat.user_notices.subagents
        try:
            chat.expand_capability('{"groups":["lab"]}')
            chat.send('Launch two workers.')
            paths = [project / f'worker-{index}.pid' for index in (1, 2)]
            _wait(lambda: all(path.exists() and path.stat().st_size for path in paths))
            pids = [int(path.read_text(encoding='utf-8')) for path in paths]
            self.assertEqual(len(set(pids)), 2)
            self.assertTrue(all(not _process_exited(pid) for pid in pids))
            self.assertEqual(len(subs.active), 2)

            hub = Hub(cfg.name, ActivityState(self.root / 'activity.json'), media_root=self.root / 'media')
            hub.chat = chat
            self.assertTrue(stop_turn(hub))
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
            return _text_msg('ok'), 40, 10, 0

        chat = Chat(cfg, store, budget, inspect_model, tools=files, output=lambda *_: None)
        chat.send('Autonomous check.', autonomy=True, persist_user=False)
        self.assertNotIn('subagent', seen_tools[-1])
        chat.send('System notice without host work.', persist_user=False, system_event=True)
        self.assertNotIn('subagent', seen_tools[-1])
        res, state, _ = chat._invoke_subagent_tool({'action': 'start', 'task': 'escape'}, autonomy=True)
        self.assertEqual(state, '被拒绝')
        self.assertIn('owner', res.lower())

        # 2. Role without host_execution cannot run commands or escape workspace via subagent.
        root2 = self.root / 'no-host'
        root2.mkdir()
        outside = self.root / 'secret.txt'
        outside.write_text('outside-secret', encoding='utf-8')
        cfg2, store2 = _make_role(root2, host_execution=False)
        files2 = FilesystemTools(root2, cfg2, store2)
        budget2 = Budget(store2)
        sub_offered = []
        sub_tool_results = []
        sub_turn = {'n': 0}

        def model2(messages, **kwargs):
            if messages and 'background subagent' in messages[0].get('content', ''):
                sub_turn['n'] += 1
                sub_offered.append({t['function']['name'] for t in kwargs.get('tools') or []})
                if sub_turn['n'] == 1:
                    return _tool_msg([
                        _call('run_command', {'command': 'Write-Output hi'}, 'x1'),
                        _call('read_text_file', {'path': str(outside)}, 'x2'),
                    ]), 40, 10, 0
                sub_tool_results.extend(m['content'] for m in messages if m.get('role') == 'tool')
                return _text_msg('Done checking boundaries.'), 40, 10, 0
            if not any(msg.get('role') == 'tool' for msg in messages):
                return _tool_msg([_call('subagent', {'action': 'start', 'task': 'Try reading outside'}, 'm1')]), 60, 15, 0
            return _text_msg('Started.'), 40, 10, 0

        chat2 = Chat(cfg2, store2, budget2, model2, tools=files2, output=lambda *_: None)
        subs2 = chat2.user_notices.subagents
        chat2.expand_capability('{"groups":["lab"]}')
        chat2.send('Try subagent in workspace-only role.')
        _wait(lambda: subs2.snapshot() and subs2.snapshot()[0]['status'] == 'done')
        self.assertNotIn('run_command', sub_offered[0])
        self.assertTrue(any('not available' in r.lower() for r in sub_tool_results))
        self.assertFalse(any('outside-secret' in r for r in sub_tool_results))

        # 3. mode=readonly on host-enabled role cannot run_command or write_file, and ask tools refuse cleanly.
        ro_offered = []
        ro_results = []
        ro_turn = {'n': 0}
        target_file = self.root / 'should_not_exist.txt'

        def model_ro(messages, **kwargs):
            if messages and 'background subagent' in messages[0].get('content', ''):
                ro_turn['n'] += 1
                ro_offered.append({t['function']['name'] for t in kwargs.get('tools') or []})
                if ro_turn['n'] == 1:
                    return _tool_msg([
                        _call('write_file', {'path': str(target_file), 'content': 'bad'}, 'ro1'),
                        _call('run_command', {'command': 'Write-Output bad'}, 'ro2'),
                    ]), 40, 10, 0
                ro_results.extend(m['content'] for m in messages if m.get('role') == 'tool')
                return _text_msg('Readonly respected.'), 40, 10, 0
            if not any(msg.get('role') == 'tool' for msg in messages):
                return _tool_msg([_call('subagent', {'action': 'start', 'mode': 'readonly', 'task': 'Read only'}, 'm1')]), 60, 15, 0
            return _text_msg('Started readonly.'), 40, 10, 0

        chat_ro = Chat(cfg, store, budget, model_ro, tools=files, output=lambda *_: None)
        subs_ro = chat_ro.user_notices.subagents
        chat_ro.expand_capability('{"groups":["lab"]}')
        chat_ro.send('Launch readonly subagent.')
        _wait(lambda: subs_ro.snapshot() and subs_ro.snapshot()[0]['status'] == 'done')
        self.assertNotIn('run_command', ro_offered[0])
        self.assertNotIn('write_file', ro_offered[0])
        self.assertFalse(target_file.exists())
        self.assertTrue(all('not available' in r.lower() for r in ro_results))
        _wait(lambda: not subs2.active and not subs_ro.active)  # Let completion receipts finish writing.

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
                return _tool_msg([_call('subagent', {'action': 'start', 'task': 'Run work'}, 'm1')]), 50, 10, 0
            return _text_msg('Dispatched.'), 50, 10, 0

        chat = Chat(cfg, store, budget, model, tools=files, output=lambda *_: None)
        subs = chat.user_notices.subagents
        self.addCleanup(_wait, lambda: not subs.active_count())
        chat.expand_capability('{"groups":["lab"]}')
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
        sub_id = json.loads(raw)['subagent_id']
        _wait(lambda: subs._record(sub_id)['status'] == 'failed')
        self.assertIn('budget', subs._record(sub_id)['error'].lower())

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
                run_schema = next(s['function'] for s in kwargs['tools'] if s['function']['name'] == 'run_command')
                self.assertNotIn('detach', run_schema['parameters']['properties'])
                sub_turn['n'] += 1
                if sub_turn['n'] == 1:
                    return _tool_msg([
                        _call('run_command', {'command': command(markers['default']), 'timeout': 30}, 'c1'),
                        _call('run_command', {'command': command(markers['dot']), 'cwd': '.', 'timeout': 30}, 'c2'),
                        _call('run_command', {'command': command(markers['src']), 'cwd': 'src', 'timeout': 30}, 'c3'),
                        _call('run_command', {'command': command(markers['absolute']), 'cwd': str(project), 'timeout': 30}, 'c4'),
                    ]), 80, 20, 0
                return _text_msg('Working directories checked.'), 40, 10, 0
            if not any(msg.get('role') == 'tool' for msg in messages):
                return _tool_msg([_call('subagent', {'action': 'start', 'label': 'cwd',
                                                    'cwd': str(project), 'task': 'Check working directories.'}, 'm1')]), 60, 15, 0
            return _text_msg('Started.'), 40, 10, 0

        chat = Chat(cfg, store, budget, model, tools=files, output=lambda *_: None)
        subs = chat.user_notices.subagents
        try:
            chat.expand_capability('{"groups":["lab"]}')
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

    def test_readonly_requires_actual_builtin_adapter_not_a_service_hint(self):
        from veil.integrations.mcp_services import MCPServices
        from unittest.mock import patch

        safe = 'mcp__role_xiaohongshu__xiaohongshu'
        known_id = 'mcp__github__github_read'
        unknown = 'mcp__third_party__unknown'
        mcp = MCPServices(self.root / 'readonly-mcp.json')
        self.addCleanup(mcp.close)
        mcp.save({'enabled': True, 'services': [
            {'id': 'role_xiaohongshu', 'builtin': True, 'adapter': 'xiaohongshu', 'enabled': True},
            {'id': 'github', 'command': 'example', 'args': [], 'permission': 'direct'},
            {'id': 'third_party', 'command': 'example', 'args': [], 'permission': 'direct'},
        ]})
        mcp.register_adapter('xiaohongshu', Mock())
        with patch.object(mcp, 'schemas', return_value=[{'function': {'name': name}}
                                                       for name in (safe, known_id, unknown)]):
            for mode, expected in (('full', [safe, known_id, unknown]), ('readonly', [safe])):
                offered = _build_subagent_tools(None, mcp, mode=mode, host_access=True, has_host_jobs=False)
                self.assertEqual([item['function']['name'] for item in offered], expected)

    def test_subagent_receives_real_image_bytes_after_read(self):
        import base64
        from PIL import Image

        cfg, store = _make_role(self.root)
        image = self.root / 'sample.png'
        Image.new('RGB', (12, 10), 'blue').save(image)
        seen = []

        def model(messages, **kwargs):
            if 'background subagent' in messages[0].get('content', ''):
                if not any(msg.get('role') == 'tool' for msg in messages):
                    return _tool_msg([_call('read_image', {'path': str(image)})]), 40, 10, 0
                seen.extend(part['image_url']['url'] for msg in messages
                            if isinstance(msg.get('content'), list) for part in msg['content']
                            if part.get('type') == 'image_url')
                return _text_msg('Image checked.'), 40, 10, 0
            if not any(msg.get('role') == 'tool' for msg in messages):
                return _tool_msg([_call('subagent', {'action': 'start', 'task': 'Check the image'})]), 40, 10, 0
            return _text_msg('Started.'), 40, 10, 0

        chat = Chat(cfg, store, Budget(store), model, tools=FilesystemTools(self.root, cfg, store),
                    output=lambda *_: None)
        chat.expand_capability('{"groups":["lab"]}')
        chat.send('Have a subagent check sample.png.')
        subs = chat.user_notices.subagents
        _wait(lambda: not subs.active)  # Notification writes finish after the terminal status is saved.
        self.assertEqual(subs.snapshot()[0]['status'], 'done')
        self.assertEqual(len(seen), 1)
        self.assertEqual(base64.b64decode(seen[0].partition(',')[2]), image.read_bytes())

    def test_bad_usage_settles_only_the_child_reservation(self):
        cfg, store = _make_role(self.root)
        files, budget = FilesystemTools(self.root, cfg, store), Budget(store)
        parent, amount = budget.reserve(cfg)
        subs = Subagents(UserNotices(self.root / 'notices', 'test'))
        with execution_task('child-bad-usage'):
            started = subs.start('Read the task', deps={
                'model': Mock(return_value=(_text_msg('done'), None, None, None)),
                'step_cfg': cfg, 'budget': budget, 'store': store, 'tools': files,
                'mcp_services': None, 'workspace': files.workspace, 'host_access': False,
                'parse_args': json.loads,
            })
            sub_id = json.loads(started)['subagent_id']
            _wait(lambda: subs._record(sub_id)['status'] == 'failed')
        costs = store.read('costs.jsonl')
        child = [r['id'] for r in costs if r['type'] == 'reserve' and r['id'] != parent]
        self.assertEqual(len(child), 1)
        for kind in ('dispatch', 'settle'):
            self.assertEqual([r['id'] for r in costs if r['type'] == kind], child)
        self.assertGreater(budget.totals()[0], 0)
        self.assertEqual(budget.totals()[2], amount)
        budget.release_not_sent(parent)
        self.assertEqual(budget.totals()[2], 0)

    def test_stopping_a_dispatched_model_request_leaves_no_pending_budget(self):
        cfg, store = _make_role(self.root)
        files, budget = FilesystemTools(self.root, cfg, store), Budget(store)
        started, release = threading.Event(), threading.Event()

        def slow_model(*args, **kwargs):
            started.set()
            release.wait(10)
            return _text_msg('Late response'), 40, 10, 0

        subs = Subagents(UserNotices(self.root / 'notices', 'test'))
        try:
            with execution_task('task-stop-model'):
                started_json = subs.start('Check stopping in flight', deps={
                    'model': slow_model, 'step_cfg': cfg, 'budget': budget, 'store': store,
                    'tools': files, 'mcp_services': None, 'workspace': files.workspace,
                    'host_access': False, 'parse_args': json.loads,
                })
            sub_id = json.loads(started_json)['subagent_id']
            self.assertTrue(started.wait(5))
            subs.stop_one(sub_id)
            _wait(lambda: subs._record(sub_id)['status'] == 'stopped')
            spent, pending = budget.category_totals('test', category='delegate')
            self.assertGreater(spent, Decimal(0))
            self.assertEqual(pending, Decimal(0))
        finally:
            release.set()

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
        with patch.object(budget, 'reserve', side_effect=delayed):
            try:
                with execution_task('stop-before-dispatch'):
                    submission = subs.start('Read a file', deps={
                        'model': model, 'step_cfg': cfg, 'budget': budget, 'store': store,
                        'tools': files, 'mcp_services': None, 'workspace': files.workspace,
                        'host_access': False, 'parse_args': json.loads,
                    })
                job = json.loads(submission)['subagent_id']
                self.assertTrue(entered.wait(5))
                subs.stop_one(job)
                unblock.set()
                _wait(lambda: not subs.active)
                model.assert_not_called()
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
                    return _tool_msg([_call('run_command', {'command': cmd, 'cwd': str(project),
                                                            'background': True, 'timeout': 30}, 'bg1')]), 50, 10, 0
                if stage['n'] == 2:
                    m = re.search(r'host-[0-9a-f]{16}', messages[-1]['content'])
                    self.assertIsNotNone(m)
                    child_job_id['id'] = m.group(0)
                    _wait(lambda: (project / 'bg_live').exists())
                    return _tool_msg([_call('long_task_status', {
                        'action': 'output', 'job_id': child_job_id['id'], 'stream': 'stdout', 'offset': 0,
                    }, 'bg2')]), 50, 10, 0
                if 3 <= stage['n'] <= 5:
                    self.assertIn('child-bg-ready', messages[-1]['content'])
                    self.assertIn('"status": "running"', messages[-1]['content'])
                    return _tool_msg([_call('long_task_status', {
                        'action': 'output', 'job_id': child_job_id['id'], 'stream': 'stdout', 'offset': 0,
                    }, f"poll-{stage['n']}")]), 50, 10, 0
                if stage['n'] == 6:
                    self.assertIn('child-bg-ready', messages[-1]['content'])
                    return _tool_msg([_call('long_task_status', {
                        'action': 'stop', 'job_id': child_job_id['id'],
                    }, 'bg3')]), 50, 10, 0
                return _text_msg(f"Child job {child_job_id['id']} verified and stopped."), 50, 10, 0
            if not any(msg.get('role') == 'tool' for msg in messages):
                return _tool_msg([_call('subagent', {'action': 'start', 'label': 'bg-worker',
                                                     'task': 'Start and inspect child host job'}, 'm1')]), 60, 15, 0
            receipt = next(msg['content'] for msg in reversed(messages) if msg.get('role') == 'tool')
            submitted.append(re.search(r'sub-[0-9a-f]{16}', receipt).group(0))
            return _text_msg('Dispatched bg-worker.'), 50, 10, 0

        chat = Chat(cfg, store, budget, model, tools=files, output=lambda *_: None)
        subs = chat.user_notices.subagents
        host_jobs = chat.user_notices.host_jobs
        try:
            chat.expand_capability('{"groups":["lab"]}')
            chat.send('Run bg-worker subagent.')
            sub_id, = submitted
            self.assertEqual([row['subagent_id'] for row in subs.snapshot()], [sub_id])
            # wait_seconds returns promptly once subagent completes.
            raw, state, _ = subs.control({'action': 'status', 'subagent_id': sub_id, 'wait_seconds': 10}, owner=True)
            self.assertEqual(state, '成功')
            payload = json.loads(raw)
            self.assertEqual(payload['status'], 'done')
            self.assertIn(child_job_id['id'], payload['result'])
            # Child host job did NOT leak a separate main-chat host_job wake notice.
            pending_kinds = {item['kind'] for item in chat.user_notices.pending()}
            self.assertEqual(pending_kinds, {'subagent'})
            # long_task_status unified list shows both host jobs and subagents.
            listed, lstate, _ = chat.long_tasks.invoke('long_task_status', {'action': 'list'}, files=files, owner=True)
            self.assertEqual(lstate, '成功')
            self.assertIn(sub_id, listed)
            self.assertIn(child_job_id['id'], listed)
        finally:
            subs.stop_all()
            host_jobs.stop_all()
            _wait(lambda: not subs.active and not host_jobs.active)


if __name__ == '__main__':
    unittest.main()
