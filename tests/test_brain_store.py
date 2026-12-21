"""P2-A: legacy version/sidecar ledgers are redirected to Brain while the API stays intact."""
from test_brain_writer import seed_memory
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from veil.brain.storage import brain_writer
from veil.brain.storage import veil_brain


class FakeStore:
    def __init__(self, root):
        self.root = Path(root)
        self.appended = []

    def append(self, path, row):
        self.appended.append((path, row))

    def read(self, path):
        return []

    def read_tail(self, path, limit):
        return []


class BrainStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / 'fake' / 'brain.db'
        self.db.parent.mkdir(parents=True)
        connection = sqlite3.connect(self.db)
        connection.executescript(veil_brain.SCHEMA)
        brain_writer.ensure_schema(connection)
        connection.close()
        self.base = FakeStore(self.root)
        self.store = self.base

    def save_sidecar(self, row):
        from contextlib import closing
        with closing(sqlite3.connect(self.db)) as connection:
            brain_writer.save_sidecar(connection, row)

    def test_sidecar_link_and_lock_are_folded(self):
        self.save_sidecar( {'memory_id': 'm1', 'kind': 'link', 'to': 'm2'})
        self.save_sidecar( {'memory_id': 'm1', 'kind': 'locked'})
        from veil.brain.storage.brain_authority import Sidecar
        sidecar = Sidecar(self.store, 'fake', lambda: 't')
        self.assertEqual(sidecar.get('m1')['links'], ['m2'])
        self.assertTrue(sidecar.locked('m1'))
        self.save_sidecar({'memory_id': 'm1', 'kind': 'unlink', 'to': 'm2'})
        self.save_sidecar({'memory_id': 'm1', 'kind': 'unlocked'})
        self.assertEqual(sidecar.get('m1')['links'], [])
        self.assertFalse(sidecar.locked('m1'))

    def test_unlink_on_first_write_to_a_legacy_sidecar_does_not_resurrect_it(self):
        from contextlib import closing
        from veil.brain.storage.brain_authority import Sidecar
        side = Sidecar(self.store, 'fake', lambda: 't')
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO sidecar_state(memory_id,links_json,sources_json) VALUES('m1',?, '[]')",
                       ('["m2","keep"]',))
            brain_writer.apply_digest(db)
        self.assertEqual(side.get('m1')['links'], ['m2', 'keep'])
        self.save_sidecar({'memory_id': 'm1', 'kind': 'unlink', 'to': 'm2'})
        self.save_sidecar({'memory_id': 'm1', 'kind': 'link', 'to': 'added'})
        self.assertEqual(side.get('m1')['links'], ['keep', 'added'])
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT links_json FROM sidecar_state WHERE memory_id='m1'").fetchone(), ('[]',))

    def state(self, memory_id):
        connection = sqlite3.connect(self.db)
        try:
            return connection.execute(
                'SELECT lan_edited,peter_after_lan,merged_into,sources_json FROM sidecar_state '
                'WHERE memory_id=?', (memory_id,)).fetchone()
        finally:
            connection.close()

    def test_lan_edit_and_sources_reach_the_sidecar_state(self):
        memory_id = 'm1'
        self.save_sidecar( {'memory_id': memory_id, 'kind': 'lan_edit',
                                                        'time': '2026-10-01T10:00:00'})
        self.save_sidecar( {'memory_id': memory_id,
                                                        'kind': 'peter_after_lan',
                                                        'time': '2026-10-02T10:00:00'})
        self.save_sidecar( {'memory_id': memory_id, 'kind': 'source',
                                                        'via': 'hold', 'time': '2026-10-03T10:00:00'})
        lan_edited, peter_after_lan, _merged, sources = self.state(memory_id)
        self.assertEqual('2026-10-01T10:00:00', lan_edited)
        self.assertEqual('2026-10-02T10:00:00', peter_after_lan)
        self.assertEqual([{'time': '2026-10-03T10:00:00', 'via': 'hold'}], json.loads(sources))

    def test_unarchiving_clears_the_merge_target(self):
        memory_id = 'm2'
        connection = sqlite3.connect(self.db)
        try:
            connection.execute("INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json,"
                               "merged_into) VALUES(?,0,'[]','[]','target')", (memory_id,))
            connection.commit()
        finally:
            connection.close()
        self.save_sidecar( {'memory_id': memory_id, 'kind': 'unarchived'})
        self.assertIsNone(self.state(memory_id)[2])

    def test_a_legacy_merge_event_is_still_folded(self):
        from veil.brain.storage.brain_authority import Sidecar
        raw = json.dumps({'memory_id': 'a', 'kind': 'merged', 'merged_into': 'b'})
        connection = sqlite3.connect(self.db)
        try:
            connection.execute('INSERT INTO sidecar_events(memory_id,kind,time,raw_json) '
                               'VALUES(?,?,?,?)', ('a', 'merged', 't', raw))
            brain_writer.refresh_digest(connection)
            from veil.brain.storage.brain_migrate import reconcile_sidecar_state
            reconcile_sidecar_state(connection)
        finally:
            connection.close()
        self.assertEqual('b', Sidecar(self.store, 'fake', lambda: 't').get('a')['merged_into'])


    def test_sidecar_migration_never_rebases_unrelated_tampering(self):
        from contextlib import closing
        from veil.brain.storage.brain_migrate import reconcile_sidecar_state

        with closing(sqlite3.connect(self.db)) as connection:
            memory = seed_memory(connection, {'body': 'original'})['memory_id']
            connection.execute(
                "INSERT INTO sidecar_events(memory_id,kind,time,raw_json) VALUES(?,?,?,?)",
                ('a', 'link', 't', json.dumps({'to': 'b'})))
            brain_writer.refresh_digest(connection)
            original = connection.execute("SELECT value FROM meta WHERE key='digest'").fetchone()[0]
            connection.execute("UPDATE memories SET body='changed outside Brain' WHERE id=?", (memory,))
            connection.commit()
            self.assertFalse(veil_brain.check_db(self.db)['digest_ok'])
            reconcile_sidecar_state(connection)
            self.assertFalse(veil_brain.check_db(self.db)['digest_ok'])
            self.assertEqual(connection.execute(
                "SELECT value FROM meta WHERE key='digest'").fetchone()[0], original)
            connection.execute("DELETE FROM meta WHERE key='p7_sidecar_state_v1'")
            connection.execute(
                "INSERT INTO sidecar_events(memory_id,kind,time,raw_json) VALUES(?,?,?,?)",
                ('a', 'merged', 't', json.dumps({'merged_into': 'b'})))
            connection.commit()
            with self.assertRaises(sqlite3.DatabaseError):
                reconcile_sidecar_state(connection)
            self.assertFalse(veil_brain.check_db(self.db)['digest_ok'])
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM sidecar_state WHERE memory_id='a'").fetchone())


if __name__ == '__main__':
    unittest.main()
