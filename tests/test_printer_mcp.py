"""Printer transport tests use fake subprocesses and a temporary Lab; never print."""
import base64
import json
import os
from pathlib import Path
import runpy
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class PrinterMcpTests(unittest.TestCase):
    def setUp(self):
        self.printer = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts' / 'veil_printer_mcp.py'))
        self.flags = patch.object(subprocess, 'CREATE_NO_WINDOW', 0, create=True)
        self.flags.start()
        self.addCleanup(self.flags.stop)

    def test_tool_content_cannot_change_executable_or_encoded_script(self):
        payloads = (
            {'text': "中文 '; Start-Process calc; # $(Get-Process) ` \" & | <>"},
            {'picture': 'iVBORw0KGgo; calc.exe', 'spec': "'; & whoami; #",
             'SystemRoot': r'X:\untrusted & calc'},
        )
        reply = SimpleNamespace(returncode=0, stdout=b'{}', stderr=b'')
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
        png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg==')
        rendered = {'png': base64.b64encode(png).decode('ascii'), 'spec': 'fixture|203',
                    'width_mm': 58, 'height_mm': 80, 'font_pt': 10}
        replies = [SimpleNamespace(returncode=0, stdout=json.dumps(rendered).encode(), stderr=b''),
                   SimpleNamespace(returncode=0, stdout=b'', stderr=b'')]
        with TemporaryDirectory() as folder, patch('sys.argv', ['printer', folder]), \
                patch('subprocess.run', side_effect=replies) as execute:
            preview = self.printer['preview_note'](text)
            self.assertIn('10 pt to fit', preview[0])
            proof = next(iter(self.printer['pending']))
            result = self.printer['submit_print'](proof)
            self.assertIn(proof, result)
            self.assertEqual((Path(folder) / (proof + '.txt')).read_text(encoding='utf-8'), text)
            self.assertEqual((Path(folder) / (proof + '.png')).read_bytes(), png)
            self.assertEqual(json.loads(execute.call_args_list[0].kwargs['input']),
                             {'text': text, 'picture': '', 'margin_mm': 3, 'font_pt': 0, 'width_mm': 0})
            self.assertEqual(json.loads(execute.call_args_list[1].kwargs['input']),
                             {'picture': rendered['png'], 'spec': rendered['spec']})
            rejected = self.printer['submit_print'](proof)
            self.assertTrue(rejected.isError)
            self.assertIs(rejected.meta['veil/printSubmitted'], False)
            self.assertIn('already submitted', rejected.content[0].text)
            self.assertEqual(execute.call_count, 2)
