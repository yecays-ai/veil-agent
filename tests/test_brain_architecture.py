"""Static architecture and standalone-import gates for the VEIL memory system (VEIL-03)."""
import ast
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
    root = ROOT / 'veil'
    mods = {}
    for p in sorted(root.rglob('*.py')):
        rel = p.relative_to(root).with_suffix('')
        parts = list(rel.parts)
        if parts[-1] == '__init__':
            parts = parts[:-1]
        name = 'veil' + ('.' + '.'.join(parts) if parts else '')
        mods[name] = p
    edges = {m: set() for m in mods}
    for m, p in mods.items():
        rel = p.relative_to(ROOT).as_posix()
        for target in arch._imported_modules(rel, p.read_text(encoding='utf-8-sig')):
            probe = target
            while probe:
                if probe in mods and probe != m:
                    edges[m].add(probe)
                    break
                probe = probe.rpartition('.')[0]
    index_c = [0]
    stack, on_stack, indices, low, sccs = [], set(), {}, {}, []

    def strongconnect(v):
        indices[v] = low[v] = index_c[0]
        index_c[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(edges[v]):
            if w not in indices:
                strongconnect(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], indices[w])
        if low[v] == indices[v]:
            comp = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    for m in sorted(mods):
        if m not in indices:
            strongconnect(m)
    return sccs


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

    def test_brain_package_has_zero_sccs_across_entire_repo(self):
        brain_sccs = [comp for comp in _all_veil_sccs()
                      if any(m.startswith('veil.brain') for m in comp)]
        self.assertEqual(brain_sccs, [])

    def test_gate_rejects_storage_importing_recall_or_server_or_learned(self):
        # Top-level import, in-function import, relative import, and alias must all fail.
        bad_cases = [
            "from veil.brain.recall import brain_retrieval\n",
            "def f():\n    import veil.brain.recall.recall_rotation as rr\n",
            "from .. import learned_evidence\n",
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

    def test_gate_rejects_brain_attribute_proxies_and_memory_mixins_and_api_sqlite(self):
        proxy = "class BrainAuthority:\n    def __getattr__(self, name):\n        return None\n"
        self.assertTrue(list(arch.ticket03_memory_violations('veil/brain/storage/brain_authority.py', proxy)))

        mixin = "class Memory(SomeMixin):\n    pass\n"
        self.assertTrue(list(arch.ticket03_memory_violations('veil/brain/memory_agent.py', mixin)))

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

    def test_storage_files_stay_within_file_and_function_limits(self):
        for path, source in _all_brain_sources().items():
            self.assertLessEqual(len(source.splitlines()), arch.FILE_LIMIT, path)
            for fn, sizes in arch.python_functions(source).items():
                for size in sizes:
                    self.assertLessEqual(size, arch.PYTHON_FUNCTION_LIMIT, f'{path}:{fn}')


if __name__ == '__main__':
    unittest.main()
