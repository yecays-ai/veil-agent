"""P2-A: transaction, three-state feedback, tombstones and versioning. Fictional data only."""
import json
from contextlib import closing
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from veil.brain.storage import brain_writer
from veil.brain.storage import veil_brain


def vector(value=0.1):
    return [value] * 1024


def seed_memory(db, record, *, vector=None, embedder=None):
    brain_writer.ensure_schema(db)
    vector, state = brain_writer._vector(record['body'], vector, embedder)
    with brain_writer._write_tx(db):
        return brain_writer.apply_create_memory(
            db, record, vector=vector, state=state, embedder_model=brain_writer.embedding_model_of(embedder))


def edit_seed(db, key, changes, *, vector=None, embedder=None, expected_sha256='', **kwargs):
    brain_writer.ensure_schema(db)
    vector, state = brain_writer._vector(changes['body'], vector, embedder) if 'body' in changes else (None, None)
    with brain_writer._write_tx(db):
        brain_writer._check_expected_sha(db, key, expected_sha256)
        return brain_writer.apply_update_memory(
            db, key, changes, vector=vector, state=state, embedder_model=brain_writer.embedding_model_of(embedder),
            **kwargs)


class WriterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = self.temp.name + '/brain.db'
        connection = sqlite3.connect(self.db)
        connection.executescript(veil_brain.SCHEMA)
        connection.commit()
        connection.close()

    def connect(self):
        return sqlite3.connect(self.db)

    def test_create_saved_and_pending_are_distinct(self):
        with closing(self.connect()) as connection:
            first = seed_memory(connection, {'body': 'one', 'title': 'One'},
                                               embedder=lambda _: vector())
            self.assertEqual(first['status'], 'saved')
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM vectors').fetchone()[0], 1)
            second = seed_memory(connection, {'body': 'two', 'title': 'Two'},
                                                embedder=lambda _: (_ for _ in ()).throw(RuntimeError('down')))
            self.assertEqual(second['status'], 'saved_index_pending')
            self.assertEqual(connection.execute('SELECT vector_state FROM memories WHERE id=?',
                                                (second['memory_id'],)).fetchone()[0], 'pending')
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM vectors').fetchone()[0], 1)

    def test_update_rejects_a_stale_hash_inside_the_write_transaction(self):
        with closing(self.connect()) as connection:
            created = seed_memory(connection, {'body': 'one', 'title': 'One'},
                                                 embedder=lambda _: vector())
            memory_id = created['memory_id']
            row = connection.execute('SELECT body, body_sha256 FROM memories WHERE id=?',
                                     (memory_id,)).fetchone()
            current = row[1] or brain_writer._sha(row[0] or '')
            with self.assertRaises(brain_writer.WriteConflict):
                edit_seed(connection, memory_id, {'body': 'two'},
                                           embedder=lambda _: vector(),
                                           expected_sha256='0' * 64)
            self.assertEqual('one', connection.execute(
                'SELECT body FROM memories WHERE id=?', (memory_id,)).fetchone()[0])
            result = edit_seed(connection, memory_id, {'body': 'two'},
                                                embedder=lambda _: vector(),
                                                expected_sha256=current)
            self.assertEqual('saved', result['status'])
            self.assertEqual('two', connection.execute(
                'SELECT body FROM memories WHERE id=?', (memory_id,)).fetchone()[0])

    def test_hard_delete_keeps_only_a_minimal_tombstone(self):
        with closing(self.connect()) as connection:
            created = seed_memory(connection, {'body': 'secret body', 'title': 'S'},
                                                 embedder=lambda _: vector())
            # Trigger a state change so a sidecar_event row exists before hard delete.
            brain_writer.save_sidecar(connection, {'memory_id': created['memory_id'], 'kind': 'lock'})
            self.assertGreater(
                connection.execute('SELECT COUNT(*) FROM sidecar_events').fetchone()[0], 0)
            brain_writer.hard_delete(connection, created['memory_id'], 'test reason')
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM memories').fetchone()[0], 0)
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM vectors').fetchone()[0], 0)
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM versions').fetchone()[0], 0)
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM sidecar_events').fetchone()[0], 0)
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM event_sources').fetchone()[0], 0)
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM events').fetchone()[0], 0)
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM event_stages').fetchone()[0], 0)
            # P2-A review: sidecar_events must also be cleared.
            self.assertEqual(
                connection.execute('SELECT COUNT(*) FROM sidecar_events').fetchone()[0], 0,
                'hard_delete must erase sidecar_events rows for the deleted memory')
            row = connection.execute('SELECT memory_id,deleted_at,reason_hash FROM tombstones').fetchone()
            self.assertEqual(row[0], created['memory_id'])
            self.assertNotIn('secret', json.dumps(row, ensure_ascii=False))

    def test_hard_delete_old_schema_without_event_tables(self):
        with closing(self.connect()) as connection:
            created = seed_memory(connection, {'body': 'old schema'}, embedder=None)
            for table in ('sidecar_events', 'event_sources', 'event_stages', 'events'):
                connection.execute('DROP TABLE IF EXISTS %s' % table)
            connection.commit()
            brain_writer.hard_delete(connection, created['memory_id'], 'old schema')
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM memories').fetchone()[0], 0)

    def test_hard_delete_keeps_shared_event_and_counts_real_sources(self):
        from veil.brain.storage import brain_events

        with closing(self.connect()) as connection:
            brain_events.ensure_schema(connection)
            first = seed_memory(connection, {'body': 'one'}, embedder=None)
            second = seed_memory(connection, {'body': 'two'}, embedder=None)
            connection.execute("INSERT INTO events(event_id,memory_id,source_count,story,story_source,payload_json) "
                               """VALUES('e1',?,2,'Owner only','final-import','{"source_memory_ids":["frag"]}')""",
                               (first['memory_id'],))
            connection.execute("INSERT INTO event_sources(event_id,ord,memory_id) VALUES('e1',0,?)",
                               (first['memory_id'],))
            connection.execute("INSERT INTO event_sources(event_id,ord,memory_id) VALUES('e1',1,?)",
                               (second['memory_id'],))
            brain_events.upsert_stage(connection, {'stage_id': 's1', 'event_id': 'e1', 'state': 'committed', 'text': 'Owner only'})
            brain_events.append_ledger(connection, 'stage-evidence', {'stage_id': 's1', 'text': 'Owner only'})
            connection.commit()
            brain_writer.hard_delete(connection, first['memory_id'], 'shared')
            self.assertFalse(brain_events.read_ledger(connection, 'stage-evidence'))
            kept = brain_events.read_event(connection, 'e1')
            self.assertEqual(kept['source_count'], 1)
            self.assertNotIn('Owner only', str(kept))
            self.assertEqual(kept['payload']['closed_reason'], 'owner_deleted')
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM event_sources WHERE event_id="e1"').fetchone()[0], 1)

    def test_hard_delete_scrubs_delete_requests_and_event_ledger_text(self):
        with closing(self.connect()) as connection:
            from veil.brain.storage import brain_events
            brain_events.ensure_schema(connection)
            created = seed_memory(connection, {'body': 'secret body'}, embedder=None)
            memory_id = created['memory_id']
            connection.execute("INSERT INTO delete_requests(request_id,memory_id,reason,status,created_at,"
                               "raw_json) VALUES('r1',?,'she said secret words','pending','t','{}')",
                               (memory_id,))
            connection.execute('INSERT INTO experience_recoveries(source_key,memory_id,event_id,stage_id,'
                               'created_at) VALUES(?,?,?,?,?)',
                               ('k', memory_id, 'e1', 's1', 't'))
            connection.execute("INSERT INTO event_ledger(ledger_seq,kind,source_file,event_id,memory_id,"
                               "payload_json) VALUES(0,'stage-evidence','live','e1',?,?)",
                               (memory_id, json.dumps({'text': 'secret body'})))
            connection.commit()
            brain_writer.hard_delete(connection, memory_id, 'erase')
            self.assertEqual(0, connection.execute(
                'SELECT COUNT(*) FROM experience_recoveries').fetchone()[0])
            self.assertEqual(0, connection.execute(
                'SELECT COUNT(*) FROM event_ledger WHERE memory_id=?', (memory_id,)).fetchone()[0])
            reason, raw = connection.execute('SELECT reason,raw_json FROM delete_requests').fetchone()
            self.assertEqual('', reason)
            self.assertNotIn('secret', raw)

    def test_updating_the_body_leaves_the_frontmatter_untouched(self):
        with closing(self.connect()) as connection:
            created = seed_memory(connection, {'body': 'old body', 'title': 'One'},
                                                 embedder=None)
            memory_id = created['memory_id']
            from veil.brain.storage.brain_read import BrainRead
            with BrainRead(self.db) as reader:
                old_raw = reader.raw(memory_id)
            self.assertIn('old body', old_raw)
            # The old body text also appears in a frontmatter value: the raw replace used to hit it.
            connection.execute("UPDATE memories SET raw_markdown=? WHERE id=?",
                               (old_raw.replace('title: One', 'title: old body title'), memory_id))
            connection.commit()
            edit_seed(connection, memory_id, {'body': 'new body'},
                                       embedder=None)
            with BrainRead(self.db) as reader:
                raw = reader.raw(memory_id)
            self.assertIn('title: old body title', raw)
            self.assertIn('new body', raw)
            self.assertNotIn('\nold body\n', raw)
            edit_seed(connection, memory_id, {'why_remembered': 'Another\nreason'})
            with BrainRead(self.db) as reader:
                self.assertIn('why_remembered: "Another\\nreason"', reader.raw(memory_id))

    def test_native_card_is_rendered_from_sqlite_only_at_the_read_and_version_boundary(self):
        from veil.brain.storage.brain_read import BrainRead

        with closing(self.connect()) as db:
            with patch.object(brain_writer, '_with_metadata', side_effect=AssertionError('parsed native card')), \
                 patch.object(brain_writer, 'card_storage', side_effect=AssertionError('stored native card')):
                seed_memory(db, {'id': 'native', 'body': 'first', 'title': 'One'})
                edit_seed(db, 'native', {'body': 'second', 'title': 'Two'})
                with BrainRead(self.db) as reader:
                    before = reader.raw('native')
                edit_seed(db, 'native', {'title': 'Three'}, archive_raw=True)
            self.assertEqual(db.execute('SELECT raw_markdown,raw_sha256 FROM memories').fetchone(), (b'', ''))
            with BrainRead(self.db) as reader:
                self.assertEqual(reader.versions('native')[0]['old_content'], before)
                self.assertEqual(reader.raw('native'), before.replace('title: Two', 'title: Three'))
                self.assertTrue(before.endswith('---\nsecond'))
            self.assertTrue(veil_brain.check_db(self.db)['digest_ok'])

    def test_native_card_multiline_metadata_round_trips_in_saved_version(self):
        from veil.brain.storage.brain_read import BrainRead

        title = 'First line\n---\nSecond line'
        why = '["First line",\n"Second line"]'
        with closing(self.connect()) as db:
            seed_memory(db, {'id': 'native', 'body': 'original body',
                                            'title': title, 'why_remembered': why})
            edit_seed(db, 'native', {'title': 'Updated'}, archive_raw=True)
            with BrainRead(self.db) as reader:
                meta, body = veil_brain.parse_frontmatter(reader.versions('native')[0]['old_content'])
            self.assertEqual((title, why, 'original body'), (meta['title'], meta['why_remembered'], body))

    def test_compaction_preserves_bytes_history_and_exceptional_legacy_cards(self):
        from veil.brain.storage import brain_events
        from veil.brain.storage.brain_migrate import compact_cards
        from veil.brain.storage.brain_read import BrainRead

        body = '正文\r\n第二行\n\n'
        header = '\ufeff---\r\nid: sample\r\ncustom: 原文\ntitle: Old\r\n---\r\n'
        raw = header + body
        with closing(self.connect()) as db:
            brain_events.ensure_schema(db)
            db.commit()
            for key, default_body in (('sample', body), ('separate', 'normalized body')):
                seed_memory(db, {'id': key, 'body': default_body, 'title': 'Old'})
            db.execute('UPDATE memories SET raw_markdown=?, raw_sha256=?',
                       (raw, brain_writer._sha(raw)))
            brain_writer.refresh_digest(db)
            compact_cards(db)
            self.assertEqual(db.execute(
                'SELECT id,raw_markdown FROM memories ORDER BY id').fetchall(),
                [('sample', header.encode('utf8')), ('separate', raw)])
            self.assertTrue(veil_brain.check_db(self.db)['digest_ok'])
        with BrainRead(self.db) as reader:
            self.assertEqual(reader.raw('sample'), raw)
            self.assertEqual(reader.raw('separate'), raw)
            self.assertEqual(reader.catalog_snapshot()[0]['sample'][2], len(raw.encode('utf8')))
        revision = brain_writer.memory_edit_revision(body, 'Old', '')
        with closing(brain_writer.connect_write(self.db)) as stale, closing(brain_writer.connect_write(self.db)) as winner:
            edit_seed(winner, 'sample', {'title': 'New', 'body': body + '末尾'},
                                       archive_raw=True, expected_sha256=revision)
            with self.assertRaises(brain_writer.WriteConflict):
                edit_seed(stale, 'sample', {'title': 'Stale edit'}, expected_sha256=revision)
        with BrainRead(self.db) as reader:
            self.assertEqual(reader.versions('sample')[0]['old_content'], raw)
            self.assertEqual(reader.raw('sample'), header.replace('title: Old', 'title: New') + body + '末尾')
        self.assertTrue(veil_brain.check_db(self.db)['digest_ok'])

    def test_pending_vector_retry_is_idempotent(self):
        with closing(self.connect()) as connection:
            created = seed_memory(connection, {'body': 'retry me'}, embedder=None)
            self.assertEqual(created['status'], 'saved_index_pending')
            first = brain_writer.retry_pending_vectors(lambda: closing(self.connect()), lambda _: vector())
            second = brain_writer.retry_pending_vectors(lambda: closing(self.connect()), lambda _: vector())
            self.assertEqual(first['saved'], 1)
            self.assertEqual(second['retried'], 0)
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM vectors').fetchone()[0], 1)

    def test_vector_retry_skips_a_card_archived_during_the_batch_until_restored(self):
        sent = []
        with closing(self.connect()) as db:
            seed_memory(db, {'body': 'first'})
            mid = seed_memory(db, {'body': 'second'})['memory_id']

            def embed(body):
                sent.append(body)
                if body == 'first':
                    with brain_writer._write_tx(db):
                        brain_writer.apply_set_state(db, mid, archived=True)
                return vector()

            def retry():
                return brain_writer.retry_pending_vectors(lambda: closing(self.connect()), embed)

            self.assertEqual(retry()['saved'], 1)
            self.assertEqual(retry()['retried'], 0)
            self.assertEqual(sent, ['first'])
            with brain_writer._write_tx(db):
                brain_writer.apply_set_state(db, mid, archived=False)
            self.assertEqual(retry()['saved'], 1)
            self.assertEqual(sent, ['first', 'second'])

    def test_failed_insert_rolls_back_without_journal(self):
        with closing(self.connect()) as connection:
            seed_memory(connection, {'body': 'one'}, embedder=lambda _: vector())
            before = connection.execute('SELECT COUNT(*) FROM write_journal').fetchone()[0]
            with self.assertRaises(sqlite3.IntegrityError):
                seed_memory(connection, {'id': 'dup', 'body': 'a'}, embedder=lambda _: vector())
                seed_memory(connection, {'id': 'dup', 'body': 'b'}, embedder=lambda _: vector())
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM write_journal').fetchone()[0], before + 1)


if __name__ == '__main__':
    unittest.main()
