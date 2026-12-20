"""PR #460: isolated Learned Context persistence and migration regressions."""
import base64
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

    def test_legacy_prepared_and_committed_backups_reopen(self):
        for marker, expected in (('prepared', 'before'), ('committed', 'after')):
            with self.subTest(marker=marker):
                profile = LearnedContext(self.root, marker, {'file': 'learned-context.json'})
                profile.root.mkdir()
                first, last = [profile._empty(text) for text in ('before', 'after')]
                rows = [json.dumps({'time': data['updated_at'], 'tool': 'migrate',
                                    'after': json.dumps(data)}) + '\n' for data in (first, last)]
                size = len(rows[0].encode('utf-8'))
                profile._legacy_body.write_text(json.dumps(last), encoding='utf-8')
                profile.versions.write_bytes(''.join(rows).encode('utf-8'))
                profile._journal.write_text(json.dumps({
                    'state': marker, 'versions_size': size,
                    'body': base64.b64encode(json.dumps(first).encode('utf-8')).decode('ascii')
                }), encoding='utf-8')
                self.assertEqual(profile.read()['facts']['text'], expected)
                self.assertEqual(len(profile.read_version_history()), 1 if marker == 'prepared' else 2)
                profile.save_section('facts', 'new')
                reader = LearnedContext(self.root, marker, {'file': 'learned-context.json'})
                self.assertEqual(reader.read()['facts']['text'], 'new')
                self.assertEqual(json.loads(profile._legacy_body.read_text(encoding='utf-8')), last)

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
