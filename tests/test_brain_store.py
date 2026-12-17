"""P2-A: legacy version/sidecar ledgers are redirected to Brain while the API stays intact."""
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
        connection = sqlite3.connect(self.db)
        try:
            links, locked = connection.execute(
                'SELECT links_json,locked FROM sidecar_state WHERE memory_id=?', ('m1',)).fetchone()
        finally:
            connection.close()
        self.assertEqual(json.loads(links), ['m2'])
        self.assertEqual(locked, 1)
        from veil.brain.memory_sidecar import Sidecar
        sidecar = Sidecar(self.store, 'fake', lambda: 't')
        self.assertTrue(sidecar.locked('m1'))
        self.save_sidecar({'memory_id': 'm1', 'kind': 'unlink', 'to': 'm2'})
        self.save_sidecar({'memory_id': 'm1', 'kind': 'unlocked'})
        self.assertEqual(sidecar.get('m1')['links'], [])
        self.assertFalse(sidecar.locked('m1'))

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
        from veil.brain.memory_sidecar import Sidecar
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
        self.assertEqual('b', Sidecar(self.store, 'fake', lambda: 't').all()['a']['merged_into'])


    def test_sidecar_migration_never_rebases_unrelated_tampering(self):
        from contextlib import closing
        from veil.brain.storage.brain_migrate import reconcile_sidecar_state

        with closing(sqlite3.connect(self.db)) as connection:
            memory = brain_writer.create_memory(connection, {'body': 'original'})['memory_id']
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
