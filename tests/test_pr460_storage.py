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

    def test_history_uses_adjacent_bodies_and_keeps_old_inline_snapshots(self):
        self.lc.save_section('facts', 'original')
        with self.lc._storage(writing=True) as db:
            old = self.lc._current(db)
            inline = json.dumps({'tool': 'save_facts', 'before': None, 'after': old})
            db.execute('UPDATE revisions SET change=? WHERE seq=(SELECT MAX(seq) FROM revisions)', (inline,))
        for i in range(1, 22):
            self.lc.save_section('facts', f'edit {i}')
            if i == 1:
                self.assertEqual(self.instance().read_version_history()[1], json.loads(inline))
        with self.lc._storage() as db:
            self.assertFalse(any('edit ' in change for change, in db.execute('SELECT change FROM revisions')))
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

    def test_concurrent_first_open_imports_legacy_once(self):
        from veil.brain.storage.brain_migrate import profile_revisions

        self.lc.root.mkdir()
        self.lc._legacy_body.write_text(json.dumps(self.lc._empty('old body')), encoding='utf-8')
        self.lc.versions.write_text('{"tool":"legacy"}', encoding='utf-8')
        start = threading.Barrier(2)

        def open_profile(writing):
            start.wait(timeout=5)
            with profile_revisions(self.lc.path, self.lc._legacy_body, self.lc.versions,
                                   self.lc._journal, writing=writing) as db:
                return db.execute('SELECT COUNT(*) FROM revisions').fetchone()[0]

        with ThreadPoolExecutor(2) as pool:
            first, second = pool.submit(open_profile, False), pool.submit(open_profile, True)
            self.assertEqual((first.result(timeout=8), second.result(timeout=8)), (2, 2))
        self.assertEqual(self.lc.read()['facts']['text'], 'old body')
        self.assertEqual(self.lc.read_version_history(), [{'tool': 'legacy'}])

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
