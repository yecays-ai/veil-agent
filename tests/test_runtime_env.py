"""P2-B: an isolated instance reads only its own config root .env, never the repository one."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from veil.core import runtime_env
from veil.brain.memory_agent import Memory
from veil.brain.recall.recall_judge import RecallJudge


class RuntimeEnvTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'win32', 'Windows byte-range lock compatibility')
    def test_native_lock_matches_old_client_in_both_directions(self):
        import msvcrt

        probe = (
            "import sys, msvcrt; from veil.core.runtime_env import lock_file; "
            "f=open(sys.argv[1], 'r+b'); f.seek(int(sys.argv[3])); "
            "lock_file(f) if sys.argv[2]=='new' else msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)"
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'session.lock'
            path.write_bytes(b'00')

            def try_lock(kind, offset=0):
                return subprocess.run(
                    [sys.executable, '-c', probe, str(path), kind, str(offset)],
                    capture_output=True, timeout=10,
                )

            for old_holder, contender in ((True, 'new'), (False, 'old')):
                with path.open('r+b') as handle:
                    if old_holder:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        runtime_env.lock_file(handle)
                    result = try_lock(contender)
                    self.assertIn(
                        b'TimeoutError' if contender == 'new' else b'PermissionError',
                        result.stderr,
                    )
                    self.assertEqual(try_lock('old', offset=1).returncode, 0)
                self.assertEqual(try_lock(contender).returncode, 0)

    def test_legacy_config_without_root_keeps_repository_env(self):
        self.assertEqual(runtime_env.env_file(SimpleNamespace()), runtime_env.ROOT / '.env')

    def test_missing_isolated_env_does_not_fall_back_to_production_key(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            # The repository .env has a real key; the isolated root deliberately has none.
            cfg = SimpleNamespace(id='fake', root=str(root), memory={
                'base_url': 'https://example.invalid/v1', 'model': 'fake-embedding'})
            memory = Memory.__new__(Memory)
            memory.cfg = cfg
            memory.budget = None
            memory._embedder = None
            with self.assertRaises(Exception) as raised:
                memory.embedder()
            self.assertIn('EMBED_API_KEY', str(raised.exception))

    def test_embedder_uses_the_isolated_key(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / '.env').write_text('EMBED_API_KEY=isolated-sentinel\n', encoding='utf-8')
            cfg = SimpleNamespace(id='fake', root=str(root), memory={
                'base_url': 'https://example.invalid/v1', 'model': 'fake-embedding'})
            memory = Memory.__new__(Memory)
            memory.cfg = cfg
            memory.budget = None
            memory._embedder = None
            self.assertEqual(memory.embedder().api_key, 'isolated-sentinel')

    def test_recall_judge_uses_the_isolated_key(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / '.env').write_text('EMBED_API_KEY=judge-sentinel\n', encoding='utf-8')
            cfg = SimpleNamespace(id='fake', root=str(root), memory={
                'base_url': 'https://example.invalid/v1', 'model': 'judge-embedding'})
            judge = RecallJudge.__new__(RecallJudge)
            judge.memory = SimpleNamespace(cfg=cfg, budget=None)
            judge.settings = {'timeout_seconds': 5}
            self.assertEqual(judge.make_embedder().api_key, 'judge-sentinel')

if __name__ == '__main__':
    unittest.main()
