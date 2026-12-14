import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from veil.tools.desktop_files import DesktopFileReadTools
from veil.tools.desktop_tidy import DesktopTidyTools
from veil.tools.tools_agent import FilesystemTools


class ScanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'Downloads'
        self.root.mkdir()
        self.root = self.root.resolve(strict=True)
        self.reader = DesktopFileReadTools(True, folder_for=lambda _: self.root, platform_enabled=True)
        self.tools = FilesystemTools.__new__(FilesystemTools)
        self.tools.desktop_file_reads = self.reader

    def scan(self, action='start', **args):
        text, state, _ = self.tools.invoke('desktop_list', dict(scan=action, **args))
        self.assertEqual(state, '成功', text)
        return json.loads(text)

    def finish(self, **args):
        job = self.scan(folder='downloads', **args)
        self.reader.scan.worker.join(5)
        return self.scan('status', folder='downloads', job_id=job['job_id'])

    def test_partial_empty_and_boundaries(self):
        self.assertEqual(self.finish()['count'], 0)
        for path in ('../outside', 'C:/', '//server/share', '.hidden'):
            self.assertEqual(self.tools.invoke('desktop_list', dict(scan='start', path=path))[1], '被拒绝')
        (self.root / '.hidden').mkdir()
        (self.root / '.hidden/secret').write_bytes(b'never')
        (self.root / 'blocked').mkdir()
        (self.root / 'ok').write_bytes(b'123')
        scandir = os.scandir

        def restricted(path):
            if path == self.root / 'blocked':
                raise PermissionError()
            return scandir(path)

        with patch('os.scandir', restricted), patch('builtins.open', side_effect=AssertionError), \
                patch('io.open', side_effect=AssertionError):
            result = self.finish()
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['skipped'], 2)
        self.assertEqual({path for _, path in result['skipped_examples']}, {'.hidden', 'blocked'})
        self.assertEqual(result['files'], [[3, 'ok']])

    def test_unavailable_root_and_wrong_folder(self):
        with patch.object(self.reader, 'folder_for', return_value=None):
            self.assertEqual(self.tools.invoke('desktop_list', dict(scan='start'))[1], '被拒绝')
        result = self.finish()
        for action in ('status', 'stop'):
            args = dict(scan=action, job_id=result['job_id'], folder='pictures')
            self.assertEqual(self.tools.invoke('desktop_list', args)[1], '被拒绝')

    def test_reparse_and_failed_root(self):
        from veil.tools.desktop_files import _is_link
        (self.root / 'link').mkdir()
        (self.root / 'link/excluded').write_bytes(b'never')
        with patch('veil.tools.desktop_files._is_link', lambda p: p.name == 'link' or _is_link(p)):
            result = self.finish()
            self.assertEqual((result['status'], result['bytes']), ('partial', 0))
            self.assertEqual(result['skipped_examples'][0][1], 'link')
        with patch('os.scandir', side_effect=PermissionError):
            job = self.scan(folder='downloads')
            self.reader.scan.worker.join(2)
        text, state, _ = self.tools.invoke('desktop_list', dict(scan='status', job_id=job['job_id']))
        self.assertEqual(state, '出错')
        self.assertEqual(json.loads(text)['status'], 'failed')

    @unittest.skipUnless(os.name == 'nt', 'Windows junction')
    def test_junction(self):
        import _winapi
        outside = self.root.parent / 'outside'
        outside.mkdir()
        (outside / 'excluded').write_bytes(b'never')
        try:
            _winapi.CreateJunction(str(outside), str(self.root / 'link'))
        except PermissionError:
            self.skipTest('junction creation denied')
        result = self.finish()
        self.assertEqual((result['status'], result['bytes']), ('partial', 0))
        self.assertEqual(result['skipped_examples'][0][1], 'link')

    def test_stop_during_chat(self):
        from tests.test_chat import ChatTests
        chat = ChatTests()
        self.addCleanup(chat.doCleanups)
        chat.setUp()
        from dataclasses import replace
        from types import SimpleNamespace
        from veil.core.veil_agent import Chat
        cfg = replace(chat.cfg, tools={'enabled': True, 'max_steps': 3},
                      desktop_file_read={'enabled': True})
        with patch('veil.tools.desktop_tidy.DesktopFileReadTools', return_value=self.reader):
            files = FilesystemTools(chat.root, replace(cfg, tools={'enabled': False}), chat.store)
        args = json.dumps(dict(folder='downloads', scan='start'))
        function = dict(name='desktop_list', arguments=args)
        call = SimpleNamespace(id='scan', function=SimpleNamespace(**function))
        first = SimpleNamespace(content=None, tool_calls=[call], model_dump=lambda **kw: dict(
            role='assistant', content=None, tool_calls=[dict(id='scan', type='function', function=function)]))
        final = SimpleNamespace(content='OK', tool_calls=[], model_dump=lambda **kw: dict(role='assistant', content='OK'))
        chat.model.side_effect = [(item, 100, 10, 0) for item in (first, final, final)]
        session = Chat(cfg, chat.store, chat.budget, chat.model, tools=files, output=lambda _: None)
        entered, release = threading.Event(), threading.Event()
        scandir = os.scandir

        def busy(path):
            if path == self.root:
                entered.set()
                release.wait(5)
            return scandir(path)

        with patch('os.scandir', busy):
            session.send('看看下载目录什么最占空间')
            messages = chat.model.call_args.args[0]
            receipt = next(m['content'] for m in messages if m['role'] == 'tool')
            job = json.loads(next(line for line in receipt.splitlines() if line.startswith('{')))
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(session.send('还在吗？'), 'OK')
                self.assertEqual(self.scan('stop', folder='downloads', job_id=job['job_id'])['status'], 'stopping')
            finally:
                release.set()
            self.reader.scan.worker.join(2)
        self.assertFalse(self.reader.scan.worker.is_alive())
        result = self.scan('status', job_id=job['job_id'])
        self.assertEqual(result['status'], 'stopped')
        self.assertNotIn('files', result)

    def test_scan_then_decline_approve_reopen_revert(self):
        def reopen():
            self.tools.desktop_tidy = DesktopTidyTools(
                folder_for=lambda _: self.root, runs_path=self.root.parent / 'runs.jsonl',
                trash_root=self.root.parent / 'trash')

        reopen()
        (self.root / 'inbox').mkdir()
        source = self.root / 'inbox/movie.bin'
        source.write_bytes(b'x' * 2**21)
        (self.root / 'keep').write_bytes(b'keep')
        result = self.finish(top=1)
        self.assertEqual(result['directories'], [[2**21, 'inbox']])
        self.assertEqual(result['bytes'], 2**21 + 4)
        destination = 'archive/movie.bin'
        plan = dict(folder=result['folder'], moves=[dict(source=result['files'][0][1], destination=destination)])
        prompts = []
        for decision, expected in [('n', '被拒绝'), ('y', '成功')]:
            text, state, _ = self.tools.invoke('desktop_tidy_apply', plan, lambda p: prompts.append(p) or decision)
            self.assertEqual(state, expected, text)
            self.assertEqual(source.exists(), decision == 'n')
            self.assertEqual((self.root / destination).exists(), decision == 'y')
            self.assertEqual((self.root / 'keep').read_bytes(), b'keep')
        self.assertEqual(len(prompts), 2)
        self.assertIn(str(self.root), prompts[1])
        self.assertIn('inbox/movie.bin -> archive/movie.bin', prompts[1])
        self.assertIn('撤回', prompts[1])
        reopen()
        self.assertEqual(self.tools.invoke('desktop_tidy_revert', {})[1], '成功')
        self.assertEqual(source.stat().st_size, 2**21)
        self.assertFalse((self.root / destination).exists())

    def test_change_during_approval(self):
        source = self.root / 'sample'
        source.write_bytes(b'old')
        result = self.finish()
        plan = dict(folder=result['folder'], moves=[dict(source=result['files'][0][1], destination='other')])
        self.tools.desktop_tidy = DesktopTidyTools(
            folder_for=lambda _: self.root, runs_path=self.root.parent / 'runs.jsonl')

        def approve(prompt):
            source.write_bytes(b'updated')
            return 'y'

        text, state, _ = self.tools.invoke('desktop_tidy_apply', plan, approve)
        self.assertIn('跳过', text)
        self.assertEqual(source.read_bytes(), b'updated')
        self.assertFalse((self.root / 'other').exists())
