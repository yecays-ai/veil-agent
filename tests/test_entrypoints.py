"""Command-line entry points and import behavior."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from runpy import run_path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SHIMS = {
    'web_agent.py': 'veil.server.web_agent',
    'web_launcher.py': 'veil.server.web_launcher',
    'backup_restore.py': 'veil.system.backup_restore',
    'veil_agent.py': 'veil.__main__',
    'data_repair.py': 'veil.system.data_repair',
    'veil_brain.py': 'veil.brain.storage.veil_brain',
    'setup_fetch.py': 'veil.integrations.setup_fetch',
}


class EntrypointTests(unittest.TestCase):
    def test_cli_help(self):
        # The launcher and installer do not have a help mode.
        commands = [(name,) for name in SHIMS if name not in ('web_launcher.py', 'setup_fetch.py')]
        for args in [*commands, ('-m', 'veil')]:
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, '-B', '-X', 'utf8', *args, '--help'],
                    env={**os.environ, 'PYTHONIOENCODING': 'utf-8'},
                    cwd=ROOT, capture_output=True, text=True, encoding='utf-8', timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('usage:', result.stdout.lower())
                if args in (('veil_agent.py',), ('-m', 'veil')):
                    self.assertIn('--cost', result.stdout)

    def test_web_launcher_shim_imports_without_starting_the_service(self):
        result = subprocess.run(
            [sys.executable, '-B', '-c', 'import web_launcher; assert web_launcher.web_launcher.main'],
            cwd=ROOT, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_shims_only_call_the_package_entrypoint_when_executed(self):
        # Reloading under __main__ would bypass the patched launcher or installer.
        self.enterContext(patch('runpy.run_module', side_effect=AssertionError('module reloaded')))
        mains = {name: self.enterContext(patch(f'{module}.main', side_effect=SystemExit(0)))
                 for name, module in SHIMS.items()}
        for name, main in mains.items():
            with self.subTest(name=name):
                path = str(ROOT / name)
                run_path(path)
                main.assert_not_called()
                with self.assertRaises(SystemExit):
                    run_path(path, run_name='__main__')
                main.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
