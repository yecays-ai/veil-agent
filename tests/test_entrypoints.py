"""Command-line entry points and import behavior."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI_MODULES = ('veil', 'veil.server.web_agent', 'veil.server.web_launcher',
               'veil.system.backup_restore', 'veil.system.data_repair', 'veil.brain.storage.veil_brain')


class EntrypointTests(unittest.TestCase):
    def test_cli_help(self):
        for module in CLI_MODULES:
            args = ('-m', module)
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, '-B', '-X', 'utf8', *args, '--help'],
                    env={**os.environ, 'PYTHONIOENCODING': 'utf-8'},
                    cwd=ROOT, capture_output=True, text=True, encoding='utf-8', timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('usage:', result.stdout.lower())
                if module == 'veil':
                    self.assertIn('--cost', result.stdout)

    def test_web_launcher_imports_without_starting_the_service(self):
        result = subprocess.run(
            [sys.executable, '-B', '-c', 'from veil.server import web_launcher; assert web_launcher.main'],
            cwd=ROOT, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

if __name__ == '__main__':
    unittest.main()
