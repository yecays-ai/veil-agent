from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
from shutil import which
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch
from uuid import UUID

from tests.test_subagents import _call, _make_role, _text_msg, _tool_msg
from veil.core.veil_agent import Budget, Chat
from veil.tools.tools_agent import FilesystemTools, open_tool_services


class LabPythonTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg, self.store = _make_role(self.root, web_enabled=False)
        self.cfg.tools['python_sandbox'] = True
        self.cfg.tool_aliases = {'run_lab_python': 'tinker_in_lab'}

    def files(self):
        files = FilesystemTools(self.root, self.cfg, self.store)
        (files.lab / 'sum.py').write_text(
            'from pathlib import Path\n'
            'assert not __import__("os").environ.get("FAKE_KEY")\n'
            'total = sum(map(int, Path("fixture.txt").read_text().split()))\n'
            'Path("answer.txt").write_text(str(total), encoding="utf8")\n'
            'print("fixture total", total)\n', encoding='utf8')
        (files.lab / 'fixture.txt').write_text('5 7 9', encoding='utf8')
        stack = self.enterContext(ExitStack())
        directory, *_ = open_tool_services(stack, files, None, None, None)
        return files, directory

    def test_unavailable_lab_does_not_offer_host_fallback(self):
        with patch('veil.life.lab_python.LabPython.ready', return_value=False):
            files, directory = self.files()
            seen = []
            def model(_messages, **kwargs):
                seen.append({row['function']['name'] for row in kwargs['tools']})
                return _text_msg('No offline run available.'), 10, 2, 0
            chat = Chat(self.cfg, self.store, Budget(self.store), model, tools=directory, files=files, output=lambda *_: None)
            self.addCleanup(chat.mcp_services.close)
            chat.send('A harmless isolated calculation.', autonomy=True)
        self.assertFalse({'run_command', 'tinker_in_lab'} & seen[0])

    def test_lab_refuses_existing_output_and_outside_lab_input_before_launch(self):
        with patch('veil.life.lab_python.LabPython.ready', return_value=True):
            files, directory = self.files()
            (files.lab / 'answer.txt').write_text('keep', encoding='utf8')
            (files.workspace / 'outside.txt').write_text('not in Lab', encoding='utf8')
            with patch('veil.life.lab_python.LabPython._run') as run:
                for extra in ({'outputs': ['answer.txt']}, {'inputs': ['outside.txt']}):
                    result = directory.invoke('run_lab_python', {'path': 'lab/sum.py', **extra})
                    self.assertEqual(result[1], '被拒绝', result)
                run.assert_not_called()
        self.assertEqual((files.lab / 'answer.txt').read_text(encoding='utf8'), 'keep')

    @unittest.skipUnless(os.environ.get('VEIL_LAB_PYTHON_TEST') == '1', 'requires local Docker image')
    def test_real_autonomous_chat_calculates_offline_and_returns_saved_output(self):
        files, directory = self.files()
        (files.lab / 'game').mkdir()
        (files.lab / 'inputs').mkdir()
        (files.lab / 'inputs' / 'fixture.txt').write_text('5 7 9', encoding='utf8')
        (files.lab / 'game' / 'math_helper.py').write_text(
            'def total(data): return sum(map(int, data.split()))', encoding='utf8')
        (files.lab / 'game' / 'sum.py').write_text(
            'from pathlib import Path\nfrom math_helper import total\n'
            'value = total(Path("inputs/fixture.txt").read_text())\n'
            'Path("answer.txt").write_text(str(value), encoding="utf8")\n'
            'print("fixture total", value)\n', encoding='utf8')
        seen = []
        def model(messages, **kwargs):
            names = {row['function']['name'] for row in kwargs['tools']}
            seen.append(names)
            self.assertIn('tinker_in_lab', names)
            self.assertNotIn('run_command', names)
            if len(seen) == 1:
                return _tool_msg([_call('tinker_in_lab', {'path': 'game/sum.py',
                    'project_files': ['inputs/fixture.txt', 'lab/game/math_helper.py'],
                    'outputs': ['answer.txt']})]), 10, 2, 0
            receipts = '\n'.join(row['content'] for row in messages if row['role'] == 'tool')
            self.assertIn('fixture total 21', receipts)
            self.assertIn('Saved: lab/game/answer.txt', receipts)
            self.assertIn('</untrusted_host_output>', receipts)
            return _text_msg('Calculated 21.'), 10, 2, 0
        chat = Chat(self.cfg, self.store, Budget(self.store), model, tools=directory, files=files, output=lambda *_: None)
        self.addCleanup(chat.mcp_services.close)
        chat.send('Calculate the sum from the selected Lab file.', autonomy=True)
        self.assertEqual(len(seen), 2)
        self.assertEqual((files.lab / 'game' / 'answer.txt').read_text(encoding='utf8'), '21')

    @unittest.skipUnless(os.environ.get('VEIL_LAB_PYTHON_TEST') == '1', 'requires local Docker image')
    def test_real_lab_uses_historical_staging_script_and_artifact_capacity(self):
        files, directory = self.files()
        mib = 1024 * 1024
        names = [f'part-{index:02d}.bin' for index in range(20)]
        code = (
            'from pathlib import Path\n'
            'source = Path("bulk.bin")\n'
            'assert source.stat().st_size == 18 * 1024 * 1024\n'
            f'names = {names!r}\n'
            'with source.open("rb") as stream:\n'
            '    for name in names:\n'
            '        data = stream.read(1024 * 1024)\n'
            '        if not data: stream.seek(0); data = stream.read(1024 * 1024)\n'
            '        Path(name).write_bytes(data)\n'
            'print("processed staged data")\n'
        ).encode('ascii')
        (files.lab / 'bulk.py').write_bytes(code + b'#' * (2 * mib - len(code)))
        with (files.lab / 'bulk.bin').open('wb') as stream:
            block = b'B' * mib
            for _ in range(18):
                stream.write(block)
        value, state, _ = directory.invoke('run_lab_python', {'path': 'lab/bulk.py',
            'inputs': ['lab/bulk.bin'], 'outputs': names, 'timeout': 30})
        self.assertEqual(state, '成功', value)
        self.assertIn('processed staged data', value)
        self.assertEqual(sum((files.lab / name).stat().st_size for name in names), 20 * mib)
        self.assertEqual((files.lab / names[-1]).read_bytes()[-1:], b'B')

    @unittest.skipUnless(os.environ.get('VEIL_LAB_PYTHON_TEST') == '1', 'requires local Docker image')
    def test_real_container_stop_leaves_no_late_output(self):
        files, directory = self.files()
        (files.lab / 'wait.py').write_text(
            'import time\nfrom pathlib import Path\ntime.sleep(22)\nPath("late.txt").write_text("late")\n',
            encoding='utf8')
        stop = Event()
        uid = UUID('7d181ec2-a3a2-476a-9291-ce38f53af661')
        name = f'veil-lab-{uid.hex}'
        started = []
        docker = which('docker')
        def watch():
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                result = subprocess.run([docker, 'inspect', '--format',
                                         '{{.State.Running}}|{{.HostConfig.NetworkMode}}', name],
                                        capture_output=True, timeout=2)
                if result.stdout.strip() == b'true|none':
                    started.append(True)
                    stop.set()
                    return
                time.sleep(0.10)
        watcher = Thread(target=watch, daemon=True)
        watcher.start()
        with patch('veil.life.lab_python.uuid4', return_value=uid):
            receipt = directory.invoke('run_lab_python', {'path': 'lab/wait.py', 'outputs': ['late.txt'],
                                                       'timeout': 25}, should_stop=stop.is_set)
        watcher.join(12)
        self.assertEqual(started, [True])
        self.assertEqual(receipt[1], '已停止', receipt)
        self.assertFalse((files.lab / 'late.txt').exists())
        remaining = subprocess.run([docker, 'inspect', name], capture_output=True, timeout=3)
        self.assertNotEqual(remaining.returncode, 0)
