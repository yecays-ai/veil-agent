"""Repository layout guard tests for Ticket 458."""
from __future__ import annotations

import ast
import json
import subprocess
import unittest
from pathlib import Path

from veil.paths import PROJECT_ROOT, repo_path

ROOT = Path(__file__).resolve().parents[1]
MAP_PATH = ROOT / 'scripts' / 'dev' / 'module_map.json'

def _tracked_files() -> list[str]:
    out = subprocess.run(
        ['git', '-c', 'safe.directory=*', 'ls-files'],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=True,
    ).stdout
    return [line for line in out.splitlines() if line]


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

        def fake_git(*args):
            if args[0] == 'diff':
                return (path + '\0').encode()
            return dense.encode() if args[-1].startswith('head:') else b''

        summary = StringIO()
        with (patch.object(gate, 'git', side_effect=fake_git),
              patch.object(gate.subprocess, 'run', return_value=Mock(returncode=0)),
              redirect_stdout(summary)):
            self.assertEqual(gate.main('base', 'head'), 0)
        self.assertIn(f'max line 0 → {len(dense)}', summary.getvalue())
        self.assertIn('statements 0 → 1201', summary.getvalue())

        sqlite = 'from sqlite3 import connect as open_db\nopen_db("temporary.db")\n'
        self.assertTrue(list(gate.boundary_violations(path, '', sqlite)))
        cross_layer = 'from veil.server.settings_notices import publish\n'
        self.assertEqual(ast.parse(cross_layer).body[0].module, 'veil.server.settings_notices')
        self.assertFalse(list(gate.boundary_violations(path, '', cross_layer)),
                         'this reverse dependency is reviewed manually, not a new CI restriction')
        self.assertFalse(list(gate.oversized(path, 'x=[\n1,2,\n]\n', 'x=[1, 2]\n')))

    def test_project_root_matches_repository_root(self):
        self.assertEqual(PROJECT_ROOT, ROOT)
        self.assertEqual(repo_path('data'), ROOT / 'data')
        self.assertEqual(repo_path('characters', 'peter'), ROOT / 'characters' / 'peter')

    def test_module_map_has_no_duplicates(self):
        data = json.loads(MAP_PATH.read_text(encoding='utf-8'))
        seen = {}
        for batch, dirs in data['batches'].items():
            for target_dir, mods in dirs.items():
                for mod in mods:
                    self.assertNotIn(mod, seen, f'Duplicate module {mod} in {batch} and {seen.get(mod)}')
                    seen[mod] = (batch, target_dir)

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

    def test_root_python_files_and_legacy_imports(self):
        data = json.loads(MAP_PATH.read_text(encoding='utf-8'))
        allowed_shims = set(data['root_shims'])
        tracked = _tracked_files()
        root_py = {f for f in tracked if '/' not in f and f.endswith('.py')}
        self.assertEqual(root_py, allowed_shims, f'Unexpected root .py files: {sorted(root_py - allowed_shims)}')

        legacy_names = set()
        for dirs in data['batches'].values():
            for target_dir, mods in dirs.items():
                if target_dir.startswith('veil'):
                    legacy_names.update(mods)
        legacy_names.update(data.get('packages', {}).keys())

        offenders = []
        for rel in tracked:
            if not rel.endswith('.py') or rel in allowed_shims:
                continue
            if rel in ('scripts/dev/migrate_layout.py', 'tests/test_repo_layout.py'):
                continue
            if not (ROOT / rel).is_file():
                continue
            tree = ast.parse((ROOT / rel).read_text(encoding='utf-8'), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split('.', 1)[0]
                        if top in legacy_names:
                            offenders.append(f'{rel}:{node.lineno}: import {alias.name}')
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split('.', 1)[0]
                    if top in legacy_names:
                        offenders.append(f'{rel}:{node.lineno}: from {node.module} import ...')
        self.assertEqual(offenders, [], 'Legacy top-level imports remain:\n' + '\n'.join(offenders[:30]))


if __name__ == '__main__':
    unittest.main()
