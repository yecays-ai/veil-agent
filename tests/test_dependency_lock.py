import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


class DependencyLockTests(unittest.TestCase):
    def test_every_direct_requirement_is_exactly_present_in_lock(self):
        direct = {}
        for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            match = re.match(r"^\s*([A-Za-z0-9_.-]+)==([^\s;]+)", line)
            self.assertIsNotNone(match, f"Direct dependency is not exactly pinned: {line}")
            direct[normalize(match.group(1))] = match.group(2)

        locked = {}
        for line in (ROOT / "requirements.lock.txt").read_text(encoding="utf-8").splitlines():
            match = re.match(r"^\s*([A-Za-z0-9_.-]+)==([^\s;]+)", line)
            if match:
                locked[normalize(match.group(1))] = match.group(2)

        self.assertTrue(direct)
        for name, version in direct.items():
            self.assertEqual(locked.get(name), version, f"{name} is missing or differs in requirements.lock.txt")

    def test_installers_use_locked_requirements_and_supported_python(self):
        setup = (ROOT / "setup.bat").read_text(encoding="utf-8")
        workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        self.assertIn("requirements.lock.txt", setup)
        self.assertIn("-m playwright install chromium", setup)
        self.assertIn("requirements.lock.txt", workflow)
        update = (ROOT / "update.bat").read_text(encoding="utf-8")
        self.assertIn("call setup.bat --update", update)
        self.assertIn("(3, 11) <= sys.version_info[:2] < (3, 13)", setup)

    @unittest.skipUnless(os.name == 'nt', 'Windows batch selection')
    def test_setup_selects_supported_python_and_preserves_existing_environment(self):
        setup = (ROOT / 'setup.bat').read_text(encoding='utf-8').split('\n:install\n')[0]
        # Batch stubs return through CALL just as the real launcher executable returns.
        setup = setup.replace('py -', 'call py.cmd -').replace('".venv\\Scripts\\python.exe" -c', 'call existing.cmd -c')
        setup += '\n:install\nexit /b 0\n:no_python\nexit /b 2\n:failed\nexit /b 3\n'
        cases = [(True, True, None, 0, 0, ['-3.12 -c', '-3.12 -m venv']),
                 (False, True, None, 0, 0, ['-3.12 -c', '-3.11 -c', '-3.11 -m venv']),
                 (False, False, None, 0, 2, ['-3.12 -c', '-3.11 -c']),
                 (True, True, 0, 0, 0, ['existing']),
                 (True, True, 1, 0, 2, ['existing']),
                 (True, True, None, 1, 3, ['-3.12 -c', '-3.12 -m venv'])]
        for has312, has311, existing, creation, code, expected in cases:
            with self.subTest(expected=expected, code=code), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / 'setup.bat').write_text(setup, encoding='utf-8')
                (root / 'py.cmd').write_text(
                    '@echo off\necho %*>>calls.txt\n'
                    f'if "%~2"=="-m" exit /b {creation}\n'
                    f'if "%~1"=="-3.12" exit /b {0 if has312 else 1}\n'
                    f'if "%~1"=="-3.11" exit /b {0 if has311 else 1}\nexit /b 1\n')
                if existing is not None:
                    python = root / '.venv/Scripts/python.exe'
                    python.parent.mkdir(parents=True)
                    python.write_bytes(b'existing environment')
                    (root / 'existing.cmd').write_text(f'@echo off\necho existing>>calls.txt\nexit /b {existing}\n')
                result = subprocess.run(['cmd.exe', '/d', '/c', 'setup.bat', '--update'], cwd=root,
                                        capture_output=True, timeout=15)
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                calls = (root / 'calls.txt').read_text().splitlines()
                self.assertEqual(len(calls), len(expected), calls)
                for actual, prefix in zip(calls, expected):
                    self.assertTrue(actual.startswith(prefix), actual)
                if existing is not None:
                    self.assertEqual(python.read_bytes(), b'existing environment')

if __name__ == "__main__":
    unittest.main()
