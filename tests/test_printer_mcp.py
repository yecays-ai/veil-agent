"""Printer transport tests use fake subprocesses and a temporary Lab; never print."""
import base64
import json
import os
import runpy
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

RENDERED = {
    'png': 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg==',
    'spec': 'fixture|203', 'width_mm': 58, 'height_mm': 80, 'font_pt': 10,
}


class PrinterMcpTests(unittest.TestCase):
    def setUp(self):
        self.printer = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts' / 'veil_printer_mcp.py'))
        self.enterContext(patch.object(subprocess, 'CREATE_NO_WINDOW', 0, create=True))

    def test_tool_content_cannot_change_executable_or_encoded_script(self):
        payloads = (
            {'text': "中文 '; Start-Process calc; # $(Get-Process) ` \" & | <>"},
            {'picture': 'iVBORw0KGgo; calc.exe', 'spec': "'; & whoami; #",
             'SystemRoot': r'X:\untrusted & calc'},
        )
        reply = subprocess.CompletedProcess([], 0, b'{}')
        for script in (self.printer['RENDER'], self.printer['SPOOL']):
            with self.subTest(script=script[:40]), patch('subprocess.run', return_value=reply) as execute:
                self.printer['_powershell'](script, {'text': 'ordinary'})
                fixed_argv = execute.call_args.args[0]
                for payload in payloads:
                    self.printer['_powershell'](script, payload)
                    argv = execute.call_args.args[0]
                    options = execute.call_args.kwargs
                    self.assertEqual(argv, fixed_argv)
                    self.assertEqual(argv[0], str(Path(os.environ.get('SystemRoot', r'C:\Windows')) /
                                                'System32/WindowsPowerShell/v1.0/powershell.exe'))
                    self.assertEqual(base64.b64decode(argv[-1]).decode('utf-16-le'),
                                     self.printer['SETUP'] + script)
                    self.assertEqual(json.loads(options['input'].decode('utf-8')), payload)
                    self.assertFalse(options.get('shell', False))
                    self.assertNotIn('env', options)

    def test_preview_submit_and_original_keep_text_as_data_and_do_not_repeat_print(self):
        text = "纸条 '; Start-Process calc; # $(Get-Process)"
        replies = [subprocess.CompletedProcess([], 0, json.dumps(RENDERED).encode()),
                   subprocess.CompletedProcess([], 0, b'')]
        with TemporaryDirectory() as folder, patch('sys.argv', ['printer', folder]), \
                patch('subprocess.run', side_effect=replies) as execute:
            preview = self.printer['preview_note'](text)
            self.assertIn('10 pt to fit', preview[0])
            proof = preview[0].split()[2]
            result = self.printer['submit_print'](proof)
            self.assertIn(proof, result)
            self.assertEqual((Path(folder) / (proof + '.txt')).read_text(encoding='utf-8'), text)
            self.assertEqual((Path(folder) / (proof + '.png')).read_bytes(), base64.b64decode(RENDERED['png']))
            self.assertEqual(json.loads(execute.call_args_list[0].kwargs['input']),
                             {'text': text, 'picture': '', 'margin_mm': 3, 'font_pt': 0, 'width_mm': 0})
            self.assertEqual(json.loads(execute.call_args_list[1].kwargs['input']),
                             {'picture': RENDERED['png'], 'spec': RENDERED['spec']})
            rejected = self.printer['submit_print'](proof)
            self.assertTrue(rejected.isError)
            self.assertIs(rejected.meta['veil/printSubmitted'], False)
            self.assertIn('already submitted', rejected.content[0].text)
            self.assertEqual(execute.call_count, 2)

    def test_print_can_retry_unsent_proof_but_spool_timeout_needs_verification(self):
        from veil.integrations.mcp_services import MCPServices

        folder = Path(self.enterContext(TemporaryDirectory()))
        manager = MCPServices(folder / 'mcp.json')
        self.addCleanup(manager.close)
        launcher = """import runpy, subprocess, sys
from unittest.mock import Mock
subprocess.CREATE_NO_WINDOW = 0
subprocess.run = Mock(side_effect=[subprocess.CompletedProcess([], 0, sys.argv[3].encode()),
                                   subprocess.TimeoutExpired('fake spool', 12)])
runpy.run_path(sys.argv[2], run_name='__main__')
"""
        args = ['-c', launcher, str(folder), self.printer['__file__'], json.dumps(RENDERED)]
        service = dict(id='printer', command=sys.executable, args=args, enabled=True, permission='direct')
        manager.save({'enabled': True, 'services': [service]})
        manager.schemas()
        manager._link('printer').worker.wait_ready(None)
        preview, state, _ = manager.invoke('mcp__printer__preview_note', {'text': 'fixture'}, None)
        self.assertEqual(state, '成功', preview)
        proof = preview.split()[2]
        original = folder / (proof + '.png')
        original.touch()
        submit = 'mcp__printer__submit_print'
        rejected, state, _ = manager.invoke(submit, {'proof': proof}, None)
        self.assertEqual(state, '出错')
        self.assertIn('nothing was sent', rejected)
        original.unlink()
        result, state, _ = manager.invoke(submit, {'proof': proof}, None)
        self.assertEqual(state, '结果未知')
        self.assertIn('AY-D33', result)
        self.assertTrue(original.read_bytes())
