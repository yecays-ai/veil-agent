"""VEIL Brain schema, canonical digest, check_db, and inspect tests."""
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from veil.brain.storage import brain_events, brain_writer, veil_brain


class VeilBrainTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / 'brain.db'
        conn = sqlite3.connect(str(self.db))
        try:
            conn.executescript(veil_brain.SCHEMA)
            brain_writer.ensure_schema(conn)
            brain_events.ensure_schema(conn)
            conn.execute("INSERT INTO meta(key, value) VALUES('schema', ?)", (str(veil_brain.SCHEMA_VERSION),))
            conn.execute(
                "INSERT INTO memories(id,bucket,file_rel,title,name,body,body_sha256,"
                "raw_markdown,raw_sha256,frontmatter_raw,frontmatter_json,created,importance,extra_json) "
                "VALUES('m1','dynamic','dynamic/m1.md','First','First','Alpha body.',?,'raw',?,'','{}','2026-10-19',7,'{}')",
                (veil_brain.sha256_text('Alpha body.'), veil_brain.sha256_text('raw')))
            digest = veil_brain.canonical_digest(conn)
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('digest', ?)", (digest,))
            conn.commit()
        finally:
            conn.close()

    def test_check_db_and_portable_copy(self):
        res = veil_brain.check_db(self.db)
        self.assertEqual(res['integrity'], 'ok')
        self.assertTrue(res['digest_ok'])
        moved = self.root / 'other' / 'brain.db'
        moved.parent.mkdir()
        shutil.copy2(self.db, moved)
        res2 = veil_brain.check_db(moved)
        self.assertTrue(res2['digest_ok'])
        self.assertEqual(res2['digest'], res['digest'])

    def test_check_notices_changed_rows_and_experience_recoveries(self):
        conn = sqlite3.connect(str(self.db))
        try:
            conn.execute("UPDATE memories SET body='tampered' WHERE id='m1'")
            conn.commit()
        finally:
            conn.close()
        self.assertFalse(veil_brain.check_db(self.db)['digest_ok'])

        conn = sqlite3.connect(str(self.db))
        try:
            conn.execute("UPDATE memories SET body='Alpha body.' WHERE id='m1'")
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('digest', ?)",
                         (veil_brain.canonical_digest(conn),))
            conn.commit()
            self.assertTrue(veil_brain.check_db(self.db)['digest_ok'])
            conn.execute(
                "INSERT INTO experience_recoveries(source_key,memory_id,event_id,stage_id,created_at) "
                "VALUES('k1','m1','e1','s1','now')")
            conn.commit()
        finally:
            conn.close()
        self.assertFalse(veil_brain.check_db(self.db)['digest_ok'])

    def test_small_write_only_updates_its_table_and_check_keeps_other_baselines(self):
        from contextlib import closing

        with closing(brain_writer.connect_write(self.db)) as db:
            sql = []
            db.set_trace_callback(sql.append)
            brain_writer.save_delete_request(db, {
                'request_id': 'r1', 'memory_id': 'm1', 'status': 'pending'})
        scans = [line for line in sql if line.startswith('SELECT * FROM ')]
        self.assertEqual(len(scans), 2)  # trusted snapshot before, replacement after
        self.assertTrue(all(sql.startswith('SELECT * FROM delete_requests ') for sql in scans))
        self.assertTrue(veil_brain.check_db(self.db)['digest_ok'])

        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE memories SET body='out-of-band' WHERE id='m1'")
            db.commit()
        with closing(brain_writer.connect_write(self.db)) as db:
            brain_writer.save_delete_request(db, {
                'request_id': 'r1', 'memory_id': 'm1', 'status': 'rejected'})
        self.assertFalse(veil_brain.check_db(self.db)['digest_ok'])

    def test_tamper_in_touched_table_is_not_blessed_by_normal_write(self):
        from contextlib import closing

        with closing(brain_writer.connect_write(self.db)) as db:
            brain_writer.save_delete_request(db, {
                'request_id': 'r1', 'memory_id': 'm1', 'status': 'pending'})
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE delete_requests SET reason='out-of-band' WHERE request_id='r1'")
            db.commit()
        with closing(brain_writer.connect_write(self.db)) as db:
            with self.assertRaises(sqlite3.DatabaseError):
                brain_writer.save_delete_request(db, {
                    'request_id': 'r2', 'memory_id': 'm1', 'status': 'pending'})
            self.assertIsNone(db.execute("SELECT 1 FROM delete_requests WHERE request_id='r2'").fetchone())
        self.assertFalse(veil_brain.check_db(self.db)['digest_ok'])

    def test_streaming_preserves_existing_fingerprints_for_older_backups(self):
        from contextlib import closing

        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE memories(name TEXT, body BLOB, score REAL)')
            db.execute('CREATE TABLE vectors(id TEXT)')
            db.executemany('INSERT INTO memories VALUES(?,?,?)',
                           [('多行\n文本', b'\x00\xff', None), ('alpha', None, 1.25), ('alpha', None, 1.25)])
            self.assertEqual(veil_brain.canonical_digest(db), '64445dfa7349574cfac319c8916f61c313d0bf4fddf214de395e0290e9c73394')
            expected = {
                'memories': '6d4b57b7443eaa210dedfccee816bc58d3dd5bd11da30b4e5fb2680d4f4a486c',
                'vectors': 'eb34007dc01ea79ad4b09fedc3e0a3552878705dbb6e486214559822afe5820c',
                'absent': '74234e98afe7498fb5daf1f36ac2d78acc339464f950703b8c019892f982b90b',
            }
            self.assertEqual(veil_brain.table_fingerprints(db, expected), expected)

    def test_legacy_digest_must_verify_before_upgrade(self):
        from contextlib import closing

        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE memories SET body='out-of-band' WHERE id='m1'")
            db.commit()
        with self.assertRaises(sqlite3.DatabaseError):
            brain_writer.connect_write(self.db)
        self.assertFalse(veil_brain.check_db(self.db)['digest_ok'])

    def test_inspect_renders_memory_and_list(self):
        self.assertIn('First', veil_brain.inspect(self.db, 'm1'))
        self.assertIn('m1', veil_brain.inspect(self.db))
        self.assertEqual(veil_brain.main(['check', '--db', str(self.db)]), 0)


if __name__ == '__main__':
    unittest.main()
