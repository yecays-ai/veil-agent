"""Static architecture and standalone-import gates for the VEIL memory system (VEIL-03)."""
import pathlib
import subprocess
import sys
import unittest

import check_architecture_growth as arch


ROOT = pathlib.Path(__file__).resolve().parent.parent
BRAIN_DIR = ROOT / 'veil' / 'brain'
STORAGE_DIR = BRAIN_DIR / 'storage'


def _all_brain_sources():
    return {
        p.relative_to(ROOT).as_posix(): p.read_text(encoding='utf-8-sig')
        for p in sorted(BRAIN_DIR.rglob('*.py'))
    }


def _all_veil_sccs():
    return arch.import_cycles({
        p.relative_to(ROOT).as_posix(): p.read_text(encoding='utf-8-sig')
        for p in sorted((ROOT / 'veil').rglob('*.py'))
    })


class BrainArchitectureGateTests(unittest.TestCase):
    def test_storage_has_no_forbidden_outward_dependencies(self):
        violations = []
        for path, source in _all_brain_sources().items():
            violations.extend(arch.ticket03_memory_violations(path, source))
        self.assertEqual(violations, [])

    def test_storage_internal_import_graph_is_acyclic(self):
        sources = {
            path: src for path, src in _all_brain_sources().items()
            if path.startswith('veil/brain/storage/')
        }
        self.assertEqual(list(arch.storage_cycle_violations(sources)), [])

    def test_veil_package_has_zero_import_cycles(self):
        self.assertEqual(_all_veil_sccs(), [])

    def test_gate_rejects_storage_importing_recall_or_server_or_learned(self):
        # Top-level import, in-function import, relative import, and alias must all fail.
        bad_cases = [
            "from veil.brain.recall import brain_retrieval\n",
            "def f():\n    import veil.brain.recall.recall_rotation as rr\n",
            "from .. import learned_evidence\n",
            "from .. import dream_batch\n",
            "from ..experience_batch import next_batch\n",
            "from ..event_story import story_projection\n",
            "from veil.server import http_routes\n",
            "from veil.core.veil_agent import Chat\n",
        ]
        for code in bad_cases:
            with self.subTest(code=code.strip()):
                hits = list(arch.ticket03_memory_violations('veil/brain/storage/brain_read.py', code))
                self.assertTrue(hits, f'Expected violation for: {code!r}')

    def test_gate_rejects_storage_internal_cycles_even_inside_functions(self):
        cyclic = {
            'veil/brain/storage/a.py': 'def f():\n    from . import b\n',
            'veil/brain/storage/b.py': 'from veil.brain.storage import a\n',
        }
        hits = list(arch.storage_cycle_violations(cyclic))
        self.assertEqual(len(hits), 1)
        self.assertIn('veil.brain.storage.a', hits[0])
        self.assertIn('veil.brain.storage.b', hits[0])
        self.assertEqual(arch.import_cycles(cyclic), [['veil.brain.storage.a', 'veil.brain.storage.b']])

    def test_gate_resolves_relative_imports_from_package_initializers(self):
        initializer = 'veil/brain/storage/__init__.py'
        child = 'veil/brain/storage/a.py'
        for import_line in ('from . import a', 'from .a import name'):
            with self.subTest(import_line=import_line):
                sources = {initializer: import_line + '\n', child: 'name = 1\n'}
                self.assertEqual(arch.import_cycles(sources), [])
                self.assertEqual(list(arch.storage_cycle_violations(sources)), [])
                sources[child] = 'def f():\n    from . import exported\n'
                expected = [['veil.brain.storage', 'veil.brain.storage.a']]
                self.assertEqual(arch.import_cycles(sources), expected)
                self.assertEqual(list(arch.storage_cycle_violations(sources)), [
                    'veil/brain/storage: internal import cycle detected: veil.brain.storage <-> veil.brain.storage.a'
                ])
        self.assertTrue(list(arch.storage_cycle_violations({initializer: 'from . import *\n'})))

    def test_gate_rejects_management_api_sqlite(self):
        api_sql = "import sqlite3\ndef f():\n    return sqlite3.connect(':memory:')\n"
        self.assertTrue(list(arch.ticket03_memory_violations('veil/brain/brain_p4_api.py', api_sql)))

    def test_every_brain_module_imports_in_fresh_standalone_process(self):
        mods = [
            '.'.join(p.relative_to(ROOT).with_suffix('').parts)
            for p in sorted(BRAIN_DIR.rglob('*.py'))
            if p.name != '__init__.py'
        ]
        self.assertGreaterEqual(len(mods), 30)
        for mod in mods:
            res = subprocess.run(
                [sys.executable, '-c', f'import {mod}'],
                cwd=str(ROOT), capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, f'Standalone import failed for {mod}:\n{res.stderr}')



if __name__ == '__main__':
    unittest.main()
