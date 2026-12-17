"""PR #460: isolated Learned Context persistence and migration regressions."""
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from veil.brain.learned_context import LearnedContext
from veil.core.agent_types import UserError
from veil.paths import atomic_write_bytes


class TestPR460Storage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lc = self.instance()

    def instance(self):
        return LearnedContext(self.root, 'fixture', {'file': 'learned-context.json'})

    @staticmethod
    def crash_code():
        return """
import os, sys
from veil.brain.learned_context import LearnedContext
lc = LearnedContext(sys.argv[1], 'fixture', {'file': 'learned-context.json'})
record = lc._record
def record_then_exit(*args, **kwargs):
    record(*args, **kwargs)
    os._exit(17)
lc._record = record_then_exit
lc.save_section('facts', 'crashed write')
"""

    def test_failed_history_append_restores_both_files(self):
        self.lc.save_section('facts', 'before')
        body_before = self.lc.path.read_bytes()
        versions_before = self.lc.versions.read_bytes()
        record = self.lc._record

        def append_then_fail(*args, **kwargs):
            record(*args, **kwargs)
            raise UserError('injected flush failure after the row reached disk')

        with patch.object(self.lc, '_record', side_effect=append_then_fail):
            with self.assertRaises(UserError):
                self.lc.save_section('facts', 'failed write')
        self.assertEqual(self.lc.path.read_bytes(), body_before)
        self.assertEqual(self.lc.versions.read_bytes(), versions_before)

    def test_crash_after_history_append_recovers_on_next_read(self):
        self.lc.save_section('facts', 'before')
        versions_before = self.lc.versions.read_bytes()
        proc = subprocess.run([sys.executable, '-c', self.crash_code(), str(self.root)],
                              capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 17, proc.stderr)
        reader = self.instance()
        rows = reader.read_version_history()
        self.assertEqual(json.loads(rows[0]['after'])['facts']['text'], 'before')
        self.assertEqual(reader.read()['facts']['text'], 'before')
        self.assertEqual(self.lc.versions.read_bytes(), versions_before)


    def test_old_committed_marker_is_not_mistaken_for_new_save(self):
        self.lc.save_section('facts', 'before')
        self.lc._journal.write_bytes(b'{"state":"committed"}')
        original_unlink = Path.unlink

        def keep_marker(path, *args, **kwargs):
            if path == self.lc._journal:
                raise PermissionError('injected cleanup failure')
            return original_unlink(path, *args, **kwargs)

        def fail_prepare(path, data):
            if path == self.lc._journal:
                raise OSError('injected prepare failure')
            atomic_write_bytes(path, data)

        with patch.object(Path, 'unlink', new=keep_marker), \
                patch('veil.brain.learned_context.atomic_write_bytes', side_effect=fail_prepare):
            with self.assertRaises(UserError):
                self.lc.save_section('facts', 'not saved')
            self.assertEqual(self.lc.read()['facts']['text'], 'before')
        self.lc.save_section('facts', 'subsequent save')
        self.assertEqual(self.lc.read()['facts']['text'], 'subsequent save')

    def test_failed_bootstrap_leaves_neither_file(self):
        def append_then_fail(*args, **kwargs):
            self.lc.versions.write_bytes(b'{"partial":')
            raise UserError('short append')

        with patch.object(self.lc, '_record', side_effect=append_then_fail):
            with self.assertRaises(UserError):
                self.lc.read()
        self.assertFalse(self.lc.path.exists())
        self.assertFalse(self.lc.versions.exists())
        self.instance().read()
        self.assertEqual(len(self.lc.versions.read_bytes().splitlines()), 1)

    def test_two_instances_serialize_read_modify_write(self):
        self.lc.read()
        other = self.instance()
        loaded = threading.Event()
        release = threading.Event()
        second_entered = threading.Event()
        second_loaded = threading.Event()
        first_load, second_load = self.lc._load, other._load

        def pause_after_load():
            data = first_load()
            loaded.set()
            if not release.wait(8):
                raise AssertionError('test did not release first writer')
            return data

        def observe_second_load():
            data = second_load()
            second_loaded.set()
            return data

        def second_write():
            second_entered.set()
            return other.save_section('growth', 'second update')

        with patch.object(self.lc, '_load', side_effect=pause_after_load), \
                patch.object(other, '_load', side_effect=observe_second_load), ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.lc.save_section, 'facts', 'first update')
            try:
                self.assertTrue(loaded.wait(4))
                second = pool.submit(second_write)
                self.assertTrue(second_entered.wait(4))
                self.assertFalse(second_loaded.wait(.3), 'second instance read an uncommitted snapshot')
            finally:
                release.set()
            first.result(timeout=5)
            second.result(timeout=5)
        data = self.instance().read()
        self.assertEqual(data['facts']['text'], 'first update')
        self.assertEqual(data['growth']['text'], 'second update')

if __name__ == '__main__':
    unittest.main()
