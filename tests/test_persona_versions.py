import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from veil.persona import persona_versions

ROOT = Path(__file__).resolve().parents[1]


def at(second):
    return datetime(2026, 11, 4, 1, 2, second, tzinfo=timezone.utc)


class PersonaVersionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.persona = Path(self.tmp.name) / 'persona' / 'peter.md'
        self.persona.parent.mkdir()

    def write(self, text):
        self.persona.write_bytes(text.encode('utf-8'))

    def test_going_back_to_an_old_text_is_not_duplicated(self):
        self.write('Fictional persona one\n')
        persona_versions.snapshot(self.persona, at(1))
        self.write('Fictional persona two\n')
        persona_versions.snapshot(self.persona, at(2))
        self.write('Fictional persona one\n')
        self.assertIsNone(persona_versions.snapshot(self.persona, at(3)))
        self.assertIsNone(persona_versions.snapshot(self.persona, at(4)))
        self.assertEqual(len(persona_versions.list_versions(self.persona)), 2)

    def test_same_second_does_not_overwrite(self):
        self.write('Fictional persona one\n')
        first = persona_versions.snapshot(self.persona, at(1))
        self.write('Fictional persona two\n')
        second = persona_versions.snapshot(self.persona, at(1))
        self.assertNotEqual(first, second)
        self.assertEqual(first.read_text(encoding='utf-8'), 'Fictional persona one\n')
        self.assertEqual(second.read_text(encoding='utf-8'), 'Fictional persona two\n')

    def test_unwritable_folder_allows_startup_but_not_overwrite(self):
        self.write('Fictional persona one\n')
        (self.persona.parent / 'versions').write_text('a file, not a folder')
        self.assertIsNone(persona_versions.snapshot(self.persona, at(1)))
        with self.assertRaises(persona_versions.UserError):
            persona_versions.write_page_file(self.persona, 'Replacement')
        self.assertEqual(self.persona.read_bytes(), b'Fictional persona one\n')


class RestorePersonaTests(unittest.TestCase):
    def test_restore_picks_old_text_and_keeps_current(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'persona').mkdir()
            role = root / 'characters/iris'
            role.mkdir(parents=True)
            (role / 'character.toml').write_text('persona = "persona/iris.md"', encoding='utf-8')
            persona = root / 'persona/iris.md'
            persona.write_bytes(b'Fictional one\n')
            persona_versions.snapshot(persona, at(1))
            persona.write_bytes(b'Fictional two\n')
            persona_versions.snapshot(persona, at(2))
            persona.write_bytes(b'Fictional three, unsaved\n')
            result = subprocess.run([sys.executable, '-m', 'scripts.windows.restore_persona', 'iris', '--pick', '2'],
                                    cwd=root, env={**os.environ, 'PYTHONPATH': str(ROOT), 'PYTHONIOENCODING': 'cp1252'},
                                    capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(persona.read_bytes(), b'Fictional one\n')
            self.assertEqual(len(persona_versions.list_versions(persona)), 3)
            self.assertIn(b'Fictional three, unsaved\n', [item.read_bytes() for item in persona_versions.list_versions(persona)])


if __name__ == '__main__':
    unittest.main()
