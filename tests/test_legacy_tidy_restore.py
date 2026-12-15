import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from scripts import restore_legacy_tidy as recovery


class LegacyTidyRestoreTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runs = self.root / 'desktop_tidy_runs.jsonl'

    def record(self, source, destination):
        return {'source': source, 'destination': destination,
                'fingerprint': recovery._fingerprint(self.root / source)}

    def save(self, moves):
        recovery.save_runs(self.runs, [{'tidy_id': 'tidy-test', 'folder_root': str(self.root),
                                        'status': 'complete', 'moved': moves}])

    def test_preview_releases_paths_in_reverse_order_without_touching_disk(self):
        a, b, c = (self.root / name for name in ('A.txt', 'B.txt', 'C.txt'))
        a.write_text('First', encoding='utf-8')
        b.write_text('Second', encoding='utf-8')
        first = self.record(b.name, c.name)
        b.rename(c)
        second = self.record(a.name, b.name)
        a.rename(b)
        self.save([first, second])

        original_log = self.runs.read_bytes()
        preview = recovery.restore_run(self.runs)
        self.assertTrue(preview['ok'], preview)
        self.assertFalse(a.exists())
        self.assertEqual(b.read_text(encoding='utf-8'), 'First')
        self.assertEqual(c.read_text(encoding='utf-8'), 'Second')
        self.assertEqual(self.runs.read_bytes(), original_log)

        applied = recovery.restore_run(self.runs, apply=True)
        self.assertTrue(applied['ok'], applied)
        self.assertEqual(applied['restored'], preview['restored'])
        self.assertEqual(a.read_text(encoding='utf-8'), 'First')
        self.assertEqual(b.read_text(encoding='utf-8'), 'Second')
        self.assertFalse(c.exists())

    def test_posix_restore_retries_after_link_but_failed_unlink(self):
        original = self.root / 'original.txt'
        moved = self.root / 'moved.txt'
        original.write_text('Keep this', encoding='utf-8')
        entry = self.record(original.name, moved.name)
        original.rename(moved)
        self.save([entry])

        # Use real hard links on both platforms, and inject a failed source unlink.
        posix = Mock(wraps=os, name='posix_module')
        posix.name = 'posix'
        with patch.object(recovery, 'os', posix):
            with patch.object(Path, 'unlink', side_effect=PermissionError('source is not writable')):
                failed = recovery.restore_run(self.runs, apply=True)
            self.assertFalse(failed['ok'])
            self.assertTrue(original.samefile(moved))
            self.assertTrue(recovery.restore_run(self.runs)['ok'])
            self.assertTrue(recovery.restore_run(self.runs, apply=True)['ok'])
        self.assertEqual(original.read_text(encoding='utf-8'), 'Keep this')
        self.assertFalse(moved.exists())
