"""P2-A: authority adapter routes hold/trace to Brain and never calls Ombre."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from test_brain_writer import seed_memory
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace

from veil.brain.storage import brain_authority
from veil.brain.storage import brain_writer
from veil.brain.storage import veil_brain


class AuthorityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = self.temp.name
        self.db = self.root + '/fake/brain.db'
        import os
        os.makedirs(self.root + '/fake')
        connection = sqlite3.connect(self.db)
        connection.executescript(veil_brain.SCHEMA)
        brain_writer.refresh_digest(connection)
        connection.close()
        self.cfg = SimpleNamespace(id='fake', memory={'brain': {'write_authority': True, 'shadow': False}})
        self.store = SimpleNamespace(root=self.root)
        self.authority = brain_authority.BrainAuthority(self.cfg, self.store)

    def test_overlapping_replay_reuses_the_receipt_without_paying_for_a_second_vector(self):
        entered, release, replay_started, duplicate = (Event() for _ in range(4))
        sends, args = [], {'content': 'One receipt only.', 'title': 'Replay'}
        peer = brain_authority.BrainAuthority(self.cfg, self.store)

        def embed(text):
            sends.append(text)
            (entered if len(sends) == 1 else duplicate).set()
            self.assertTrue(release.wait(5))
            return [0.25]

        def replay():
            replay_started.set()
            return peer.call('hold', args, embed, claim=('replay', 'same-fingerprint', None))

        with ThreadPoolExecutor(2) as pool:
            original = pool.submit(self.authority.call, 'hold', args, embed, claim=('original', 'same-fingerprint', None))
            try:
                self.assertTrue(entered.wait(5))
                retry = pool.submit(replay)
                self.assertTrue(replay_started.wait(5))
                self.assertFalse(duplicate.wait(0.2))
            finally:
                release.set()
            self.assertEqual(original.result(5), retry.result(5))
        self.assertEqual(sends, [args['content']])
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM memories').fetchone()[0], 1)

    def test_index_failure_is_reported_and_retried_on_next_write(self):
        """P2-A: a failed embedding is saved_index_pending, never reported as fully saved, and is
        retried once an embedder works again."""
        class Broken:
            def embed(self, _text):
                raise RuntimeError('embedding down')

        text = self.authority.call('hold', {'content': 'pending body', 'title': 'P'}, embedder=Broken())
        self.assertIn('检索索引待重试', text)
        memory_id = text.split('→')[1].split('（')[0]
        connection = sqlite3.connect(self.db)
        try:
            self.assertEqual(connection.execute(
                'SELECT vector_state FROM memories WHERE id=?', (memory_id,)).fetchone()[0], 'pending')
        finally:
            connection.close()
        self.authority._last_pending_retry = float('-inf')
        self.authority.call('hold', {'content': 'second body', 'title': 'S'},
                            embedder=lambda _text: [0.3] * 1024)
        connection = sqlite3.connect(self.db)
        try:
            self.assertEqual(connection.execute(
                'SELECT vector_state FROM memories WHERE id=?', (memory_id,)).fetchone()[0], 'ready')
            self.assertIsNotNone(connection.execute(
                'SELECT vector FROM vectors WHERE memory_id=?', (memory_id,)).fetchone())
        finally:
            connection.close()

    def test_trace_merge_into_archives_the_source(self):
        """P2-B merge must archive the duplicate, not treat it as a normal delete."""
        connection = sqlite3.connect(self.db)
        try:
            target = seed_memory(connection, {'body': 'merge target'}, embedder=None)
            source = seed_memory(connection, {'body': 'merge source'}, embedder=None)
        finally:
            connection.close()
        from veil.brain.storage.primitives import card_revision
        revisions = {row['memory_id']: card_revision({'body': b}) for row, b in ((target, 'merge target'), (source, 'merge source'))}
        text = self.authority.call('trace_mem', {'bucket_id': target['memory_id'], 'content': 'combined memories',
                                                  '_seen_revisions': revisions})
        self.assertIn('Merged and archived', text)
        connection = sqlite3.connect(self.db)
        try:
            bucket = connection.execute('SELECT bucket,type FROM memories WHERE id=?',
                                        (source['memory_id'],)).fetchone()
            raw = connection.execute('SELECT raw_json FROM sidecar_events WHERE memory_id=? AND kind=?',
                                     (source['memory_id'], 'merged_into')).fetchone()[0]
            state = connection.execute('SELECT merged_into FROM sidecar_state WHERE memory_id=?',
                                       (source['memory_id'],)).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(bucket, ('archive', 'archived'))
        self.assertEqual(state, target['memory_id'])
        self.assertIn('"memory_id"', raw)
        self.assertIn('"kind"', raw)
        # One canonical target field, so the folded sidecar log sees the merge too.
        self.assertIn('"to": "%s"' % target['memory_id'], raw)


    def test_trace_content_and_archive_commits_or_rolls_back_atomically(self):
        from unittest.mock import patch
        connection = sqlite3.connect(self.db)
        try:
            created = seed_memory(connection, {'body': 'original body'}, embedder=None)
        finally:
            connection.close()
        memory_id = created['memory_id']
        with patch.object(brain_writer, 'apply_set_state', side_effect=RuntimeError('state boom')):
            with self.assertRaisesRegex(RuntimeError, 'state boom'):
                self.authority.call('trace_mem', {'bucket_id': memory_id, 'content': 'updated body', 'archive': True})
        connection = sqlite3.connect(self.db)
        try:
            row = connection.execute('SELECT body, bucket, type FROM memories WHERE id=?', (memory_id,)).fetchone()
        finally:
            connection.close()
        self.assertEqual(row, ('original body', 'dynamic', 'dynamic'))

        self.authority.call('trace_mem', {'bucket_id': memory_id, 'content': 'updated body', 'archive': True})
        connection = sqlite3.connect(self.db)
        try:
            row = connection.execute('SELECT body, bucket, type FROM memories WHERE id=?', (memory_id,)).fetchone()
        finally:
            connection.close()
        self.assertEqual(row, ('updated body', 'archive', 'archived'))

    def test_commit_event_bundle_does_not_swallow_lock_check_failure(self):
        connection = sqlite3.connect(self.db)
        try:
            created = seed_memory(connection, {'body': 'protected body'}, embedder=None)
            connection.execute('DROP TABLE sidecar_state')
            brain_writer.refresh_digest(connection)
        finally:
            connection.close()
        memory_id = created['memory_id']
        with self.assertRaises(sqlite3.OperationalError):
            self.authority.commit_event_bundle(
                event={'event_id': 'e-lock-err', 'memory_id': memory_id, 'status': 'open'},
                body='overwrite',
            )
        connection = sqlite3.connect(self.db)
        try:
            body = connection.execute('SELECT body FROM memories WHERE id=?', (memory_id,)).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(body, 'protected body')

    def test_trace_rejects_locked_merge_target_and_concurrent_lock_or_edit_during_embedding(self):
        from veil.brain.storage.brain_authority import ProjectionLocked, Sidecar
        connection = sqlite3.connect(self.db)
        try:
            target = seed_memory(connection, {'body': 'merge target'}, embedder=None)
            source = seed_memory(connection, {'body': 'merge source'}, embedder=None)
            raced = seed_memory(connection, {'body': 'before embed'}, embedder=None)
        finally:
            connection.close()
        sidecar = Sidecar(self.store, self.cfg.id)
        sidecar.set_locked(target['memory_id'], True)
        with self.assertRaises(ProjectionLocked):
            self.authority.call('trace_mem', {'bucket_id': target['memory_id'], 'content': 'combined',
                                              '_seen_revisions': {target['memory_id']: 'checked', source['memory_id']: 'checked'}})
        sidecar.set_locked(target['memory_id'], False)

        def lock_during_embed(_text):
            sidecar.set_locked(raced['memory_id'], True)
            return [0.25, 0.75]

        with self.assertRaises(ProjectionLocked):
            self.authority.call('trace_mem', {'bucket_id': raced['memory_id'], 'content': 'after embed'}, embedder=lock_during_embed)
        sidecar.set_locked(raced['memory_id'], False)

        def edit_during_embed(_text):
            self.authority.call('trace_mem', {'bucket_id': raced['memory_id'], 'content': 'concurrent edit', '_panel_edit': True})
            return [0.25, 0.75]

        with self.assertRaises(brain_writer.WriteConflict):
            self.authority.call('trace_mem', {'bucket_id': raced['memory_id'], 'content': 'stale embed edit'}, embedder=edit_during_embed)


if __name__ == '__main__':
    unittest.main()
