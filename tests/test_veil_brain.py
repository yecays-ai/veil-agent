"""VEIL Brain schema, canonical digest, check_db, and inspect tests."""
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from veil.brain.storage import brain_writer, veil_brain


class VeilBrainTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / 'brain.db'
        with closing(sqlite3.connect(str(self.db))) as conn:
            conn.executescript(veil_brain.SCHEMA)
            brain_writer.refresh_digest(conn)
            conn.execute("INSERT INTO meta(key, value) VALUES('schema', ?)", (str(veil_brain.SCHEMA_VERSION),))
            conn.execute(
                "INSERT INTO memories(id,bucket,file_rel,title,name,body,body_sha256,"
                "raw_markdown,raw_sha256,frontmatter_raw,frontmatter_json,created,importance,extra_json) "
                "VALUES('m1','dynamic','dynamic/m1.md','First','First','Alpha body.',?,'raw',?,'','{}','2026-10-19',7,'{}')",
                (brain_writer._sha('Alpha body.'), brain_writer._sha('raw')))
            brain_writer.refresh_digest(conn)

    def test_reindex_preview_is_read_only_and_refuses_missing_current_tables(self):
        from contextlib import redirect_stdout
        from io import StringIO

        from scripts.embedding_reindex import main
        from veil.brain.storage.brain_authority import initialize

        db = self.root / 'reindex.db'
        initialize(db)
        before = db.read_bytes()
        with redirect_stdout(StringIO()):
            self.assertEqual(main(['--db', str(db), '--model', 'fictional']), 0)
        self.assertEqual(db.read_bytes(), before)
        with redirect_stdout(StringIO()):
            self.assertEqual(main(['--db', str(db), '--model', 'fictional', '--apply']), 0)
        self.assertTrue(veil_brain.check_db(db)['digest_ok'])
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute('DROP TABLE delete_requests')
        before = db.read_bytes()
        with self.assertRaises(ValueError):
            main(['--db', str(db), '--model', 'fictional'])
        self.assertEqual(db.read_bytes(), before)

    def test_current_schema_gate_rejects_missing_columns_and_tables_without_editing(self):
        from types import SimpleNamespace

        from veil.brain.storage.brain_authority import initialize
        from veil.brain.storage.brain_migrate import migrate_role

        for i, ddl in enumerate(('ALTER TABLE versions DROP COLUMN why_remembered',
                                 'ALTER TABLE sources DROP COLUMN ranges_json',
                                 'DROP TABLE versions')):
            with self.subTest(ddl=ddl):
                role = f'schema-{i}'
                path = self.root / role / 'brain.db'
                initialize(path)
                with closing(sqlite3.connect(path)) as conn, conn:
                    conn.execute(ddl)
                before = path.read_bytes()
                with self.assertRaises(ValueError):
                    migrate_role(SimpleNamespace(root=self.root), role)
                self.assertEqual(path.read_bytes(), before)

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
        with closing(sqlite3.connect(str(self.db))) as conn:
            conn.execute("UPDATE memories SET body='tampered' WHERE id='m1'")
            conn.commit()
        self.assertFalse(veil_brain.check_db(self.db)['digest_ok'])

        with closing(sqlite3.connect(str(self.db))) as conn:
            conn.execute("UPDATE memories SET body='Alpha body.' WHERE id='m1'")
            conn.execute(
                'CREATE TABLE IF NOT EXISTS experience_recoveries('
                'source_key TEXT PRIMARY KEY, memory_id TEXT NOT NULL, event_id TEXT NOT NULL, '
                'stage_id TEXT NOT NULL, created_at TEXT NOT NULL)')
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('digest', ?)",
                         (veil_brain.canonical_digest(conn),))
            conn.commit()
            self.assertTrue(veil_brain.check_db(self.db)['digest_ok'])
            conn.execute(
                "INSERT INTO experience_recoveries(source_key,memory_id,event_id,stage_id,created_at) "
                "VALUES('k1','m1','e1','s1','now')")
            conn.commit()
        self.assertFalse(veil_brain.check_db(self.db)['digest_ok'])

    def test_small_write_only_updates_its_table_and_check_keeps_other_baselines(self):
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

    def test_legacy_digest_requires_the_previous_release(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            legacy = veil_brain.canonical_digest(db)
            db.execute("UPDATE meta SET value=? WHERE key='digest'", (legacy,))
        before = self.db.read_bytes()
        self.assertTrue(veil_brain.check_db(self.db)['digest_ok'])
        with self.assertRaisesRegex(sqlite3.DatabaseError, '55d371f5'):
            brain_writer.connect_write(self.db)
        self.assertEqual(self.db.read_bytes(), before)

    def test_receipt_write_does_not_resave_or_scan_canonical_digest(self):
        with closing(brain_writer.connect_write(self.db)) as db:
            sql = []
            db.set_trace_callback(sql.append)
            with brain_writer._write_tx(db):
                brain_writer._journal(db, 'receipt', None, {}, 'saved')
            self.assertEqual(db.execute('SELECT count(*) FROM write_journal').fetchone()[0], 1)
        self.assertFalse(any('INTO meta' in query or query.startswith('SELECT * FROM ') for query in sql))
        self.assertTrue(veil_brain.check_db(self.db)['digest_ok'])

    def test_integrity_check_uses_one_snapshot_even_when_external_edit_commits_mid_check(self):
        from veil.brain.storage.brain_read import connect_readonly

        with closing(sqlite3.connect(self.db)) as writer:
            self.assertEqual(writer.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
            committed = []
            def traced_readonly(path):
                db = connect_readonly(path)
                def trace(query):
                    if query == "SELECT value FROM meta WHERE key='digest'" and not committed:
                        with writer:
                            writer.execute("UPDATE memories SET body='external change' WHERE id='m1'")
                        committed.append(True)
                db.set_trace_callback(trace)
                return db
            with patch('veil.brain.storage.brain_read.connect_readonly', traced_readonly):
                self.assertTrue(veil_brain.check_db(self.db)['digest_ok'])
        self.assertEqual(committed, [True])
        self.assertFalse(veil_brain.check_db(self.db)['digest_ok'])

    def test_legacy_digest_must_never_rebase_tampering(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE meta SET value=? WHERE key='digest'", (veil_brain.canonical_digest(db),))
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
