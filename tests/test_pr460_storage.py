"""PR #460: isolated Learned Context persistence regressions."""
import json
import sqlite3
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


class TestPR460Storage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lc = self.instance()

    def instance(self):
        return LearnedContext(self.root, 'fixture', {'file': 'learned-context.json'})

    def test_history_uses_adjacent_bodies_without_duplicating_current_edits(self):
        for i in range(1, 22):
            self.lc.save_section('facts', f'edit {i}')
        with self.lc._storage() as db:
            edits = db.execute('SELECT change FROM revisions WHERE change IS NOT NULL').fetchall()
            self.assertFalse(any('edit ' in change for change, in edits))
        rows = self.instance().read_version_history()
        self.assertEqual(len(rows), 20)
        self.assertEqual(json.loads(rows[-1]['before'])['facts']['text'], 'edit 1')
        self.assertEqual(json.loads(rows[0]['after'])['facts']['text'], 'edit 21')

    def test_crash_before_commit_keeps_body_and_history(self):
        self.lc.save_section('facts', 'before')
        history = self.lc.read_version_history()
        script = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("INSERT INTO revisions(body, change) VALUES('not committed', '{}')")
os._exit(17)
"""
        proc = subprocess.run([sys.executable, '-c', script, str(self.lc.path)],
                              capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 17, proc.stderr)
        self.assertEqual(self.instance().read()['facts']['text'], 'before')
        self.assertEqual(self.instance().read_version_history(), history)

    def test_failed_revision_insert_does_not_change_body_or_history(self):
        from contextlib import closing

        self.lc.save_section('facts', 'before')
        before = self.lc.read_version_history()
        with closing(sqlite3.connect(self.lc.path)) as db, db:
            db.execute("""CREATE TRIGGER interrupted BEFORE INSERT ON revisions
                BEGIN SELECT RAISE(ABORT, 'out of space'); END""")
        with self.assertRaises(UserError):
            self.lc.save_section('facts', 'not saved')
        self.assertEqual(self.instance().read()['facts']['text'], 'before')
        self.assertEqual(self.instance().read_version_history(), before)

    def test_new_profile_has_no_edit_until_first_write(self):
        self.assertEqual(self.lc.read()['facts']['text'], '')
        self.assertEqual(self.lc.read_version_history(), [])
        self.lc.save_section('facts', 'current')
        self.assertEqual(len(self.instance().read_version_history()), 1)

    def test_two_instances_serialize_read_modify_write(self):
        self.lc.read()
        other = self.instance()
        loaded = threading.Event()
        release = threading.Event()
        second_entered = threading.Event()
        second_loaded = threading.Event()
        first_load, second_load = self.lc.read, other.read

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

        with patch.object(self.lc, 'read', side_effect=pause_after_load), \
                patch.object(other, 'read', side_effect=observe_second_load), ThreadPoolExecutor(2) as pool:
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
