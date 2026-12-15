import io
import json
import os
import re
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tests.test_user_notices import NoticeFixture
from veil.core.veil_agent import Chat
from veil.life.lab_job import LabJob
from veil.life.lab_sandbox import LabPythonSandbox
from veil.tools.tools_agent import FilesystemTools


class JobTests(NoticeFixture):
    def setUp(self):
        super().setUp()
        self.workspace = self.root / 'data/test/workspace'
        lab = self.workspace / 'lab'
        lab.mkdir(parents=True)
        self.sandbox = LabPythonSandbox(lab, enabled=True, docker_check_fn=lambda: (True, '29', 'linux'))
        self.tools = FilesystemTools.__new__(FilesystemTools)
        self.tools.lab_sandbox = self.sandbox
        self.tools.workspace = self.workspace.resolve()
        self.tools.client = self.tools.enabled = True
        self.tools.cfg = self.cfg
        self.tools.tools = self.sandbox.tools
        self.tools.description = 'Test Lab'
        self.tools.begin_request = lambda: None
        self.tools.capability_event = self.tools.capability_event_model = None
        self.cfg.tools = dict(enabled=True, max_steps=5, tool_groups=['lab'])
        self.cfg.tool_aliases = {'run_lab_python': 'tinker_in_lab'}
        self.cfg.provider['max_input_tokens'] = 65536
        self.chat = Chat(self.cfg, self.store, self.budget, self.model, tools=self.tools, output=Mock())
        self.chat.approval = Mock(side_effect=AssertionError('Offline workspace jobs must not ask for approval'))
        self.hub.chat = self.chat
        self.job = self.chat.lab_job
        self.addCleanup(self.job.close)

    def invoke(self, **args):
        if 'job_id' in args:
            result, state, _ = self.chat.long_tasks.invoke('long_task_status', args, files=self.tools)
        else:
            result, state, _ = self.tools.invoke('run_lab_python', args, self.chat.approval)
        self.assertEqual(state, '成功', result)
        return json.loads(result)

    def finish(self, job):
        self.job.worker.join(5)
        self.assertFalse(self.job.worker.is_alive())
        return self.invoke(job_id=job['job_id'])

    def test_direct_program_and_single_notice(self):
        (self.workspace / 'a.txt').write_text('12')
        (self.workspace / 'b.txt').write_text('private')
        code = "print(open('/input/a.txt').read())"
        started, resume = threading.Event(), threading.Event()
        calls = []

        def launch(cmd, **kwargs):
            calls.append(cmd)
            src, work = [Path(cmd[i+1].split(':/')[0]) for i, arg in enumerate(cmd) if arg == '-v']
            self.assertEqual(sorted(p.name for p in src.iterdir()), ['.main.py', 'a.txt'])
            self.assertEqual((src / '.main.py').read_text(), code)
            self.assertIn(str(src) + ':/input:ro', cmd)
            self.assertEqual(cmd[cmd.index('--network')+1], 'none')
            self.assertNotIn('FAKE_HOST_KEY', str(cmd))
            (work / 'result.csv').write_text('12')
            started.set()
            proc = Mock(stdout=io.StringIO('12\n'), stderr=io.StringIO(''), returncode=0)
            proc.poll.side_effect = lambda: 0 if resume.is_set() else None
            return proc

        with patch('subprocess.Popen', side_effect=launch), patch('subprocess.run') as cleanup:
            cleanup.return_value.returncode = 0
            job = self.invoke(goal='sum', code=code, project_files=['a.txt'])
            self.assertTrue(started.wait(3), self.job.snapshot())
            self.assertEqual(self.invoke(job_id=job['job_id'])['status'], 'running')
            self.assertFalse(self.job.stop('stale'))
            resume.set()
            done = self.finish(job)
        self.assertEqual(done['status'], 'done', done)
        self.assertEqual(len(calls), 1)
        self.assertEqual((self.workspace / done['files'][0]).read_text(), '12')
        self.assertEqual(Path(self.job.snapshot(desktop=True)['paths'][0]).read_text(), '12')
        self.assertEqual(self.tools.read_lab_attachment(done['files'][0])['data'], b'12')
        self.assertEqual(LabJob(self.tools, self.chat.user_notices).snapshot(), dict(done, can_retry=False))
        self.assertIn(job['job_id'], self.chat.user_notices.claim_wake()[0])
        self.model.return_value = SimpleNamespace(content='Ready.', tool_calls=[]), 10, 5, 0
        self.wake_once()
        self.assertEqual(self.chat.user_notices.claim_wake(), ('', ()))
        self.assertEqual(self.model.call_count, 1)
        self.assertEqual(str(self.model.call_args.args[0]).count('Python job ' + job['job_id']), 1)

    def test_chat_starts_job_takes_followup_and_reads_the_result(self):
        started, resume = threading.Event(), threading.Event()
        transcript = []
        totals_code = "open('summary.csv','w').write('total,12')"

        def launch(cmd, **kwargs):
            work = Path(cmd[cmd.index('-w')-1].split(':/')[0])
            if (work.parent / 'input' / '.main.py').read_text() == totals_code:
                (work / 'summary.csv').write_text('total,12')
            started.set()
            proc = Mock(stdout=io.StringIO('ready\\n'), stderr=io.StringIO(''), returncode=0)
            proc.poll.side_effect = lambda: 0 if resume.is_set() else None
            return proc

        def model(messages, **kwargs):
            offered = [t['function']['name'] for t in kwargs['tools']]
            text = str(messages)
            transcript.append(text)
            if len(transcript) == 1:
                self.assertIn('tinker_in_lab', offered)
                name, args = 'tinker_in_lab', {'goal': 'Count rows', 'code': 'print("ready")'}
            elif len(transcript) == 4:
                self.assertIn('include totals', text)
                self.assertIn('Python job', text)
                import re
                name, args = 'long_task_status', {'job_id': re.search(r'Python job ([0-9a-f]{12})', text)[1]}
            elif len(transcript) == 5:
                self.assertIn('Exit Code: 0', text)
                receipt = messages[-1]['content']
                import re
                task_id = re.search(r'task_id[^a-f0-9]+([a-f0-9]{12})', receipt)[1]
                name, args = 'tinker_in_lab', {'task_id': task_id, 'code': totals_code}
            else:
                return SimpleNamespace(content='Okay.', tool_calls=[]), 20, 5, 0
            self.assertIn(name, offered)
            func = dict(name=name, arguments=json.dumps(args))
            call = SimpleNamespace(id='call-' + str(len(transcript)), function=SimpleNamespace(**func))
            msg = SimpleNamespace(content='', tool_calls=[call], reasoning_content=None,
                                  model_dump=lambda **_: dict(role='assistant', tool_calls=[
                                      dict(id=call.id, type='function', function=func)]))
            return msg, 20, 5, 0

        self.model.side_effect = model
        with patch('subprocess.Popen', side_effect=launch), patch('subprocess.run') as cleanup:
            cleanup.return_value.returncode = 0
            try:
                self.chat.send('Count rows')
                self.assertTrue(started.wait(2), self.chat.output.call_args_list)
                self.chat.send('include totals')
                self.assertIn('Count rows', transcript[-1])
                self.assertIn(self.job.snapshot()['job_id'], transcript[-1])
                self.assertEqual(self.job.snapshot()['status'], 'running')
            finally:
                resume.set()
                if self.job.worker:
                    self.job.worker.join(3)
            self.assertEqual(self.job.snapshot()['status'], 'done')
            self.wake_once()
            self.job.worker.join(3)
        self.assertEqual(self.tools.read_lab_attachment(self.job.snapshot()['files'][0])['data'], b'total,12')
        self.chat.approval.assert_not_called()
        if self.chat.user_notices.due_wake():
            self.wake_once()
        self.assertFalse(self.chat.user_notices.due_wake())

    def test_workspace_job_and_desktop_approval_share_task_after_wake(self):
        from veil.tools.tool_access import current_execution_task
        from veil.tools.desktop_files import DesktopFileReadTools
        from veil.tools.desktop_tidy import DesktopTidyTools

        desktop = self.root / 'desktop-fixture'
        desktop.mkdir()
        (desktop / 'approved.txt').write_text('original')
        (desktop / 'keep.txt').write_text('keep')
        self.tools.desktop_file_reads = DesktopFileReadTools(True, folder_for=lambda _: desktop,
                                                            platform_enabled=True)
        self.tools.desktop_tidy = DesktopTidyTools(True, folder_for=lambda _: desktop,
                                                   runs_path=self.root / 'moves.jsonl',
                                                   trash_root=self.root / 'trash')
        self.tools.tools = [*self.tools.tools, *self.tools.desktop_file_reads.tools, *self.tools.desktop_tidy.tools]
        self.chat.tool_groups = ('lab', 'desktop_files')
        self.cfg.tools['max_steps'] = 10
        scopes = []
        def approve(prompt):
            self.assertIn('approved.txt', prompt)
            self.assertNotIn('keep.txt', prompt)
            scopes.append(current_execution_task())
            return 'y'
        self.chat.approval = approve
        release = threading.Event()
        def offline(**kwargs):
            release.wait(8)
            return 'verified', '成功', 'job'

        turn = 0
        def model(messages, **kwargs):
            nonlocal turn
            turn += 1
            tools = [item['function']['name'] for item in kwargs.get('tools') or []]
            text = str(messages)
            if turn == 1:
                name, args = 'tinker_in_lab', {'goal': 'Check fixture', 'code': 'print(1)'}
            elif turn == 3:
                self.assertIn('Background execution update', text)
                name, args = 'desktop_list', {'folder': 'desktop'}
            elif turn == 4:
                self.assertIn('approved.txt', text)
                name, args = 'expand_capability', {'groups': ['desktop_files']}
            elif turn == 5:
                name, args = 'desktop_tidy_apply', {'folder': 'desktop', 'moves': [
                    {'source': 'approved.txt', 'action': 'move', 'destination': 'filed/approved.txt'}]}
            elif turn == 6:
                name, args = 'long_task_status', {'job_id': re.search(r'Python job ([a-f0-9]{12})', text)[1]}
            elif turn == 7:
                name, args = 'long_task_status', {}
            else:
                if turn == 8:
                    self.assertIn('execution_task_id', text)
                    self.assertIn('desktop_tidy_apply', text)
                return SimpleNamespace(content='Done for this step.', tool_calls=[]), 30, 8, 0
            self.assertIn(name, tools)
            fun = {'name': name, 'arguments': json.dumps(args)}
            call = SimpleNamespace(id=f'call-{turn}', function=SimpleNamespace(**fun))
            msg = SimpleNamespace(content='', tool_calls=[call], reasoning_content=None,
                                  model_dump=lambda **_: {'role': 'assistant', 'tool_calls': [
                                      {'id': call.id, 'type': 'function', 'function': fun}]})
            return msg, 30, 8, 0

        self.model.side_effect = model
        with patch.object(self.sandbox, '_run_sandbox', side_effect=offline):
            try:
                self.chat.send('Check the sample, then file only approved.txt on my test desktop.')
                self.assertEqual(self.job.snapshot()['status'], 'running')
            finally:
                release.set()
                if self.job.worker:
                    self.job.worker.join(3)
            self.wake_once()
        first = self.job.snapshot()['execution_task_id']
        self.assertTrue(first)
        self.assertEqual(scopes, [first])
        self.assertEqual((desktop / 'filed' / 'approved.txt').read_text(), 'original')
        self.assertEqual((desktop / 'keep.txt').read_text(), 'keep')
        self.assertEqual(self.tools.desktop_tidy.list_runs()[0]['execution_task_id'], first)
        rows = self.store.read(f'{self.cfg.id}/tools.jsonl')
        work = [row for row in rows if row.get('canonical_name') in {'run_lab_python', 'desktop_tidy_apply'}]
        self.assertEqual({row['execution_task_id'] for row in work}, {first})
        self.assertGreater(len({row['request_id'] for row in work}), 1)

    def test_pending_status_answers_without_another_tool_poll(self):
        self._check_job_waiting_reply(completes_before_reply=False)

    def test_completion_during_text_only_step_stays_pending_for_next_wake(self):
        self._check_job_waiting_reply(completes_before_reply=True)

    def _check_job_waiting_reply(self, *, completes_before_reply):
        from veil.chat.tool_turn import ToolTurn
        started, resume = threading.Event(), threading.Event()
        request_step = ToolTurn._request_step

        def step(turn, index):
            if completes_before_reply and turn.waiting_for_job:
                self.assertTrue(started.wait(2))
                resume.set()
                self.job.worker.join(3)
                self.assertEqual(self.job.snapshot()['status'], 'done')
            return request_step(turn, index)

        def run(**kwargs):
            started.set()
            resume.wait(8)
            return 'done', '成功', 'test'

        calls = []

        def model(messages, **kwargs):
            calls.append(kwargs.get('tools'))
            if len(calls) == 3:
                self.assertIsNone(calls[-1])
                if completes_before_reply:
                    completed = 'Python job ' + self.job.snapshot()['job_id'] + ' done.'
                    self.assertNotIn(completed, str(messages))
                # A relay may emit another tool call despite receiving no tool schemas.
                # The already-running job is not a step-limit failure in that case.
                bogus = SimpleNamespace(id='extra', function=SimpleNamespace(name='long_task_status', arguments='{}'))
                return SimpleNamespace(content='', tool_calls=[bogus]), 20, 5, 0
            args = ({'goal': 'Prepare a file', 'code': 'print(1)'} if len(calls) == 1 else
                    {'job_id': re.search(r'job_id[^a-f0-9]+([a-f0-9]{12})', str(messages[-1]))[1]})
            function = {'name': 'tinker_in_lab' if len(calls) == 1 else 'long_task_status',
                        'arguments': json.dumps(args)}
            call = SimpleNamespace(id=f'call-{len(calls)}', function=SimpleNamespace(**function))
            msg = SimpleNamespace(content='', tool_calls=[call], reasoning_content=None,
                                  model_dump=lambda **_: {'role': 'assistant', 'tool_calls': [
                                      {'id': call.id, 'type': 'function', 'function': function}]})
            return msg, 20, 5, 0

        self.model.side_effect = model
        with (patch.object(self.sandbox, '_run_sandbox', side_effect=run),
              patch.object(ToolTurn, '_request_step', step)):
            try:
                self.assertEqual(self.chat.send('Prepare a file'), '')
                self.assertTrue(started.wait(2))
                self.assertEqual(len(calls), 3)
                expected = 'done' if completes_before_reply else 'running'
                self.assertEqual(self.job.snapshot()['status'], expected)
            finally:
                resume.set()
                if self.job.worker:
                    self.job.worker.join(3)
        self.assertEqual(self.job.snapshot()['status'], 'done')
        self.assertTrue(self.chat.user_notices.due_wake())
        self.assertIn(self.job.snapshot()['job_id'], self.chat.user_notices.chat_context())


    def test_failed_run_can_be_corrected_without_overwriting_original(self):
        original = self.workspace / 'result.csv'
        original.write_text('original')
        def launch(cmd, **kwargs):
            work = Path(cmd[cmd.index('-w')-1].split(':/')[0])
            source = (work.parent / 'input' / '.main.py').read_text()
            failed = source == '1/0'
            if not failed:
                (work / 'result.csv').write_text('corrected')
            return Mock(stdout=io.StringIO(''), stderr=io.StringIO('ZeroDivisionError' if failed else ''),
                        returncode=int(failed), poll=Mock(return_value=int(failed)))

        with patch('subprocess.Popen', side_effect=launch), patch('subprocess.run') as cleanup:
            cleanup.return_value.returncode = 0
            failed = self.finish(self.invoke(goal='calc', code='1/0'))
            self.assertIn('ZeroDivisionError', failed['tail'])
            self.assertEqual(failed['status'], 'failed')
            block = self.chat.user_notices.chat_context(jobs_only=True)
            self.chat.user_notices.confirm_delivery([{'content': block}])
            self.assertFalse(self.chat.user_notices.due_wake())
            done = self.finish(self.invoke(task_id=failed['task_id'], goal='calc with corrected totals',
                                           code="open('result.csv','w').write('corrected')"))
        self.assertEqual(done['task_id'], failed['task_id'])
        self.assertEqual(done['goal'], 'calc with corrected totals')
        self.chat.approval.assert_not_called()
        self.assertEqual(original.read_text(), 'original')
        self.assertEqual((self.workspace / done['files'][0]).read_text(), 'corrected')

    def test_output_checks_skip_oversize_before_hash_and_honor_stop(self):
        from veil.life.lab_sandbox import MAX_FILE_BYTES

        work = self.root / 'outputs'
        work.mkdir()
        (work / 'too-large.txt').write_bytes(b'x' * (MAX_FILE_BYTES + 1))
        (work / 'grown.txt').write_bytes(b'x' * (MAX_FILE_BYTES + 1))
        (work / 'ordinary.txt').write_text('keep')
        with patch.object(self.sandbox, '_file_hash', side_effect=AssertionError('unneeded hash')):
            saved, errors = self.sandbox._sync_output_files(work, {'grown.txt': (3, b'old')})
        self.assertEqual(len(errors), 2)
        self.assertIn('too-large.txt', str(errors))
        self.assertIn('grown.txt', str(errors))
        self.assertEqual(len(saved), 1)
        self.assertEqual(self.sandbox._sync_output_files(work, {}, should_stop=lambda: True), ([], []))

    def test_python_can_deliver_to_two_native_folders_without_approval(self):
        from veil.tools.desktop_files import DesktopFileTools
        from veil.life.lab_sandbox import check_docker_available

        if os.getenv('VEIL_TEST_LAB_DOCKER') != '1' or not check_docker_available()[0]:
            self.skipTest('local Docker required')
        self.sandbox._docker_check_fn = check_docker_available
        locations = {name: self.root / name for name in ('desktop', 'documents')}
        for path in locations.values():
            path.mkdir()
        self.tools.desktop_files = DesktopFileTools(True, folder_for=locations.get)
        (locations['desktop'] / 'existing.txt').write_text('keep me', encoding='utf-8')
        code = "open('a.csv','w').write('sku,total\\nS1,20\\n');open('b.txt','w').write('second');open('c.txt','w').write('untouched')"
        queued = self.invoke(goal='Deposit reports in two locations', code=code, outputs=[
            {'file': 'a.csv', 'folder': 'documents', 'path': 'Orders/orders.csv'},
            {'file': 'b.txt', 'folder': 'desktop', 'path': 'summary.txt'},
            {'file': 'c.txt', 'folder': 'desktop', 'path': 'existing.txt'}])
        self.job.worker.join(40)
        self.assertFalse(self.job.worker.is_alive())
        result = self.invoke(job_id=queued['job_id'])
        self.assertEqual(result['status'], 'partial', result)
        self.assertEqual(set(result['native_outputs']), {'documents/Orders/orders.csv', 'desktop/summary.txt'}, result)
        self.assertIn('S1,20', (locations['documents'] / 'Orders/orders.csv').read_text())
        self.assertEqual((locations['desktop'] / 'summary.txt').read_text(), 'second')
        self.assertEqual((locations['desktop'] / 'existing.txt').read_text(), 'keep me')
        self.chat.approval.assert_not_called()

    def test_budget_refusal_leaves_result_for_chat_without_retrying(self):
        from decimal import Decimal
        self.sandbox._docker_check_fn = lambda: (False, 'offline', '')
        job = self.finish(self.invoke(goal='budget check', code='pass'))
        self.budget.daily = Decimal('0')
        self.wake_once()
        self.model.assert_not_called()
        self.assertFalse(self.chat.user_notices.due_wake())
        self.assertIn(job['job_id'], self.chat.user_notices.chat_context())

    def test_scope_rejection_retry_and_revocation(self):
        (self.workspace / 'orders.csv').write_text('a')
        args = dict(goal='order count', code='pass', project_files=['orders.csv'])
        self.sandbox._docker_check_fn = lambda: (False, 'offline', '')
        first = self.finish(self.invoke(**args))
        retry = dict(task_id=first['task_id'], code='print(2)')
        for change in (dict(project_files=['outside']), dict(goal=''), dict(network=True),
                       dict(output='../elsewhere'), dict(task_id='fake')):
            self.assertEqual(self.tools.invoke('run_lab_python', retry | change, self.chat.approval)[1], '被拒绝')
        (self.workspace / 'orders.csv').write_text('b')
        second = self.finish(self.invoke(**retry))
        self.assertEqual(self.job.task.sources['orders.csv'], b'a')
        self.chat.approval.assert_not_called()
        self.invoke(job_id=second['job_id'], action='stop')
        self.assertEqual(self.tools.invoke('run_lab_python', retry, self.chat.approval)[1], '被拒绝')

    def test_same_status_entry_reads_a_desktop_scan_without_starting_python(self):
        from veil.tools.desktop_files import DesktopFileReadTools
        self.tools.desktop_file_reads = DesktopFileReadTools(
            True, folder_for=lambda _: self.workspace, platform_enabled=True)
        receipt, state, _ = self.tools.invoke('desktop_list', {'scan': 'start', 'folder': 'downloads'})
        self.assertEqual(state, '成功', receipt)
        self.tools.desktop_file_reads.scan.worker.join(3)
        self.assertEqual(self.invoke(job_id=json.loads(receipt)['job_id'])['status'], 'done')
        self.chat.approval.assert_not_called()

    def test_role_without_python_sandbox_cannot_start_existing_script(self):
        (self.sandbox.lab / 'test.py').write_text('print(1)')
        self.sandbox.enabled = False
        result = self.tools.invoke('run_lab_python', {'path': 'test.py'}, self.chat.approval)
        self.assertEqual(result[1], '被拒绝')
        self.assertIsNone(self.job.worker)
        self.chat.approval.assert_not_called()

    def test_stop_and_interruption(self):
        started = threading.Event()
        def launch(cmd, **kwargs):
            proc = Mock(stdout=io.StringIO('progress\n'), stderr=io.StringIO(''))
            proc.poll.return_value = None
            started.set()
            return proc

        with patch('subprocess.Popen', side_effect=launch), patch('subprocess.run') as cleanup:
            cleanup.return_value.returncode = 0
            job = self.invoke(goal='wait', code='import time; time.sleep(20)')
            self.assertTrue(started.wait(3))
            self.assertEqual(LabJob(self.tools, self.chat.user_notices).snapshot()['status'], 'interrupted')
            self.assertTrue(self.hub.stop_turn())
            self.assertEqual(self.finish(job)['status'], 'stopped')
            self.assertIn('kill', cleanup.call_args_list[0].args[0])
        self.assertEqual(list(self.sandbox.lab.iterdir()), [])
        self.assertFalse(self.chat.user_notices.pending())

    def test_boundaries_and_docker_unavailable(self):
        self.cfg.tools['persistent_append_file'] = 'journal.md'
        (self.workspace / 'journal.md').write_text('fictional')
        (self.workspace / '.env').write_text('fictional')
        for name in ['../private', '.env', 'journal.md', 'C:/file', '/outside']:
            self.assertEqual(self.sandbox.invoke(dict(goal='read', code='pass', project_files=[name]))[1], '被拒绝')
        self.sandbox._docker_check_fn = lambda: (False, 'offline', '')
        with patch('subprocess.Popen') as launch:
            failed = self.finish(self.invoke(goal='check', code='pass'))
            launch.assert_not_called()
        self.assertEqual(failed['status'], 'failed')
        block = self.chat.user_notices.chat_context()
        self.assertIn(failed['job_id'], block)
        self.chat.user_notices.confirm_delivery([{'content': block}])
        self.assertFalse(self.chat.user_notices.due_wake())

    @unittest.skipUnless(os.getenv('VEIL_TEST_LAB_DOCKER') == '1', 'requires a local Linux Docker engine')
    def test_real_child_and_read_only_input(self):
        from veil.life.lab_sandbox import check_docker_available
        self.sandbox._docker_check_fn = check_docker_available
        (self.workspace / 'a.txt').write_text('12')
        probe = """
import os, socket
from pathlib import Path
assert 'FAKE_HOST_KEY' not in os.environ
assert Path('/input/a.txt').read_text() == '12'
try: Path('/input/a.txt').write_text('bad')
except OSError: pass
else: raise AssertionError('writable input')
assert socket.socket().connect_ex(('192.0.2.1', 443)) != 0
"""
        with patch.dict(os.environ, FAKE_HOST_KEY='test'):
            code = f"import subprocess, sys\nexec({probe!r})\nsubprocess.check_call([sys.executable,'-c',{probe!r}])\nopen('ok.txt','w').write('ok')"
            result = self.finish(self.invoke(goal='probe', code=code, project_files=['a.txt']))
        self.assertEqual(result['status'], 'done', result)
        self.assertEqual((self.workspace / result['files'][0]).read_text(), 'ok')
