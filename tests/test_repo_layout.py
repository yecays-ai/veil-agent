"""Repository layout guard tests for Ticket 458."""
from __future__ import annotations

import unittest
from pathlib import Path

from veil.paths import PROJECT_ROOT

ROOT = Path(__file__).resolve().parents[1]


class RepoLayoutGuardTests(unittest.TestCase):
    def test_p7_architecture_gate_diagnostics_and_legitimate_reformatting(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import Mock, patch
        from tests import check_architecture_growth as gate

        path = 'veil/core/sample.py'
        physical = ''.join(f'x{i}=0\n' for i in range(1201))
        self.assertTrue(list(gate.oversized(path, '', physical)))
        dense = physical.strip().replace('\n', ';')

        source = dense

        def fake_git(*args):
            if args[0] == 'diff':
                return (path + '\0').encode()
            return source.encode() if args[-1].startswith('head:') else b''

        summary = StringIO()
        with (patch.object(gate, 'git', side_effect=fake_git),
              patch.object(gate.subprocess, 'run', return_value=Mock(returncode=0)),
              redirect_stdout(summary)):
            self.assertEqual(gate.main('base', 'head'), 0)
        self.assertIn(f'max line 0 → {len(dense)}', summary.getvalue())
        self.assertIn('statements 0 → 1201', summary.getvalue())

        source = physical + 'def long_function():\n' + '    pass\n' * 250
        summary = StringIO()
        with (patch.object(gate, 'git', side_effect=fake_git),
              patch.object(gate.subprocess, 'run', return_value=Mock(returncode=0)),
              redirect_stdout(summary)):
            self.assertEqual(gate.main('base', 'head'), 0)
        self.assertIn('Warning:', summary.getvalue())
        self.assertIn('1452 lines', summary.getvalue())
        self.assertIn('long_function: 251 lines', summary.getvalue())

        sqlite = 'from sqlite3 import connect as open_db\nopen_db("temporary.db")\n'
        self.assertFalse(list(gate.boundary_violations(path, '', sqlite * 2)))
        self.assertTrue(list(gate.boundary_violations('veil/brain/memory_agent.py', '', sqlite)))
        brain_db = 'import sqlite3\nsqlite3.connect("brain.db")\n'
        self.assertTrue(list(gate.boundary_violations(path, '', brain_db)))
        imported_authority = 'from veil.brain.storage import brain_authority\n' + sqlite
        self.assertTrue(list(gate.boundary_violations(path, '', imported_authority)))
        self.assertFalse(list(gate.boundary_violations('veil/brain/storage/brain_read.py', '', brain_db)))
        source = brain_db
        with (patch.object(gate, 'git', side_effect=fake_git),
              patch.object(gate.subprocess, 'run', return_value=Mock(returncode=0)),
              redirect_stdout(StringIO())):
            self.assertEqual(gate.main('base', 'head'), 1)
        cross_layer = 'from veil.server.settings_notices import publish\n'
        self.assertFalse(list(gate.boundary_violations(path, '', cross_layer)),
                         'this reverse dependency is reviewed manually, not a new CI restriction')
        self.assertFalse(list(gate.oversized(path, 'x=[\n1,2,\n]\n', 'x=[1, 2]\n')))

    def test_project_root_matches_repository_root(self):
        self.assertEqual(PROJECT_ROOT, ROOT)

    def test_rollback_script_never_fetches_or_pulls(self):
        ps1 = (ROOT / 'scripts' / 'rollback_version.ps1').read_text(encoding='utf-8')
        cmd = (ROOT / 'scripts' / 'windows' / 'rollback-version.cmd').read_text(encoding='utf-8')
        for label, content in (('rollback_version.ps1', ps1), ('rollback-version.cmd', cmd)):
            lowered = content.lower()
            for line in lowered.splitlines():
                stripped = line.strip()
                if stripped.startswith(('#', 'rem ', 'echo ')):
                    continue
                self.assertNotIn('git fetch', stripped, f'{label} must never run git fetch')
                self.assertNotIn('git pull', stripped, f'{label} must never run git pull')

    def test_rollback_script_guards_local_paths_and_offline_dependencies(self):
        ps1 = (ROOT / 'scripts' / 'rollback_version.ps1').read_text(encoding='utf-8')
        for marker in ('--untracked-files=all', '--ignored=matching',
                       'local untracked/ignored paths conflict',
                       'AllowOnlineDeps', 'rollback-dist-', 'Move-Item'):
            with self.subTest(marker=marker):
                self.assertIn(marker, ps1)
        # Dependency installation is only reachable after explicit online consent.
        self.assertIn('if (-not $AllowOnlineDeps)', ps1)
        self.assertIn('if ($needsPythonSync)', ps1)
        self.assertNotIn('Write-Warning "Python dependency sync failed', ps1)
        self.assertIn('if ($switched)', ps1)
        self.assertIn('previous code restored', ps1)



if __name__ == '__main__':
    unittest.main()
