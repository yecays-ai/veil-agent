"""P3-2: event auxiliary ledgers live in brain.db and survive export/backup."""
import json
import sqlite3
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from veil.brain.storage import brain_events
from veil.brain.storage.brain_migrate import migrate_role
from veil.brain.storage.brain_authority_init import initialize
from veil.core.veil_agent import Store


class EventLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name + '/data')
        self.role_dir = self.store.root / 'fake'
        self.role_dir.mkdir(parents=True)
        self.db = self.role_dir / 'brain.db'
        initialize(self.db)
        (self.role_dir / 'stage-evidence.jsonl').write_text(
            json.dumps({'stage_id': 'S1', 'event_id': 'E1', 'kind': 'chat',
                        'text': 'proof'}, ensure_ascii=False) + '\n', encoding='utf-8')
        (self.role_dir / 'event-versions.jsonl').write_text(
            json.dumps({'event_id': 'E1', 'memory_id': 'M1', 'why': 'old story'}, ensure_ascii=False) + '\n',
            encoding='utf-8')
        (self.role_dir / 'event-ops.jsonl').write_text(
            json.dumps({'at': '2026-01-01', 'op': 'revise', 'event_id': 'E1'}, ensure_ascii=False) + '\n',
            encoding='utf-8')
        (self.role_dir / 'event-dream.json').write_text(
            json.dumps({'status': 'idle', 'last_outcome': 'succeeded'}, ensure_ascii=False), encoding='utf-8')

    def test_import_refuses_a_database_that_no_longer_matches_its_baseline(self):
        from contextlib import closing
        from veil.brain.storage import brain_writer, veil_brain

        with closing(brain_writer.connect_write(self.db)) as db:
            key = brain_writer.create_memory(db, {'body': 'original'})['memory_id']
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('UPDATE memories SET body=? WHERE id=?', ('unexpected change', key))
        with self.assertRaisesRegex(sqlite3.DatabaseError, 'trusted fingerprint'):
            migrate_role(self.store, 'fake')
        self.assertFalse(veil_brain.check_db(self.db)['digest_ok'])
        self.assertTrue((self.role_dir / 'stage-evidence.jsonl').exists())
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM event_ledger').fetchone()[0], 0)




class StartupMigrationTests(unittest.TestCase):
    def test_memory_startup_migrates_legacy_event_files(self):
        from veil.brain.memory_agent import Memory
        from veil.core.veil_agent import Budget, Character
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = Store(temp.name + '/data')
        role_dir = store.root / 'peter'
        role_dir.mkdir(parents=True)
        db = role_dir / 'brain.db'
        initialize(db)
        (role_dir / 'stage-evidence.jsonl').write_text(
            json.dumps({'stage_id': 'S1', 'event_id': 'E1', 'kind': 'chat', 'text': 'proof'}) + '\n',
            encoding='utf-8')
        provider = {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': 1,
                    'output_cny_per_million': 2, 'cached_input_cny_per_million': 1}
        cfg = Character('peter', 'Peter', 'persona', 20, 1024, provider, 'peter',
                        {'model': 'fake-embedding', 'input_cny_per_million': '0',
                         'mode': 'native', 'events': {'enabled': False}})
        memory = Memory(cfg, store, Budget(store), object())
        self.addCleanup(memory.__exit__, None, None, None)
        self.assertFalse((role_dir / 'stage-evidence.jsonl').exists())
        connection = sqlite3.connect(str(db))
        try:
            self.assertEqual(len(brain_events.read_ledger(connection, 'stage-evidence')), 1)
        finally:
            connection.close()


class LosslessMigrationTests(unittest.TestCase):
    LEDGERS = (
        ('stage-evidence.jsonl', {'stage_id': 'S1', 'event_id': 'E1', 'text': 'proof'}),
        ('event-versions.jsonl', {'event_id': 'E1', 'memory_id': 'M1', 'why': 'v1'}),
        ('event-review.jsonl', {'event_id': 'E1', 'why': 'review'}),
        ('event-ops.jsonl', {'event_id': 'E1', 'op': 'revise'}),
        ('event-projections.jsonl', {'event_id': 'E1', 'memory_id': 'M1'}),
        ('event-revisions.jsonl', {'event_id': 'E1', 'state': 'done'}),
        ('event-dream-report.jsonl', {'event_id': 'E1', 'outcome': 'succeeded'}),
    )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name + '/data')
        self.role_dir = self.store.root / 'fake'
        self.role_dir.mkdir(parents=True)
        self.db = self.role_dir / 'brain.db'
        initialize(self.db)
        self.expected = {}
        for name, row in self.LEDGERS:
            # A legal duplicate row plus a distinct row: order and duplicates both matter.
            rows = [row, dict(row), {**row, 'text': 'different'}]
            self.expected[name] = rows
            (self.role_dir / name).write_text(
                ''.join(json.dumps(item, ensure_ascii=False) + '\n' for item in rows),
                encoding='utf-8')
        self.expected['event-dream.json'] = {'status': 'idle', 'last_outcome': 'succeeded'}
        (self.role_dir / 'event-dream.json').write_text(
            json.dumps(self.expected['event-dream.json'], ensure_ascii=False), encoding='utf-8')

    def _rows(self, kind):
        connection = sqlite3.connect(str(self.db))
        try:
            return brain_events.read_ledger(connection, kind)
        finally:
            connection.close()

    def test_all_ledgers_keep_order_duplicates_and_state(self):
        (self.role_dir / 'events.jsonl').write_text(json.dumps({
            'event_id': 'V01', 'memory_id': 'M1', 'title': 'A day',
            'story': 'The whole story.', 'status': 'closed', 'first_at': 't1', 'last_at': 't2',
            'sources': [{'memory_id': 'M1'}], 'a_field_from_the_future': {'kept': True},
        }, ensure_ascii=False) + '\n', encoding='utf-8')
        (self.role_dir / 'event-stages.jsonl').write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in (
            {'stage_id': 'S1', 'event_id': 'V01', 'at': 't1', 'state': 'open', 'text': 'first stage', 'event_row': {'kept': True}},
            {'stage_id': 'S2', 'event_id': 'V01', 'at': 't2', 'state': 'closed', 'text': 'second stage'},
        )) + '\n', encoding='utf-8')
        result = migrate_role(self.store, 'fake')
        self.assertEqual(result['migrated_files'], 10)
        archive = Path(result['archive'])
        self.assertTrue((archive / 'manifest.json').is_file())
        self.assertEqual((archive / 'stage-evidence.jsonl').stat().st_mode & 0o444, 0o444)
        from contextlib import closing
        with closing(sqlite3.connect(str(self.db))) as conn:
            item = brain_events.read_event(conn, 'V01')
            self.assertEqual(brain_events.read_rows(conn, 'event-stages')[0]['event_row'], {'kept': True})
            self.assertEqual(item['payload']['a_field_from_the_future'], {'kept': True})
            self.assertEqual([stage['stage_id'] for stage in item['stages']], ['S1', 'S2'])
        for name, kind in brain_events.EVENT_LEDGER_FILES.items():
            rows = self._rows(kind)
            self.assertEqual(rows, [json.loads(json.dumps(row)) for row in self.expected[name]],
                             name)
        connection = sqlite3.connect(str(self.db))
        try:
            self.assertEqual(brain_events.read_state(connection, 'event-dream'),
                             self.expected['event-dream.json'])
            self.assertEqual(connection.execute(
                'SELECT COUNT(*) FROM event_ledger_imports').fetchone()[0], 8)
        finally:
            connection.close()
        self.assertEqual(migrate_role(self.store, 'fake')['migrated_files'], 0)
        self.assertEqual(self._rows('stage-evidence'), self.expected['stage-evidence.jsonl'])

    def test_interrupted_transaction_rolls_back_and_retries_cleanly(self):
        original = brain_events.append_ledger
        calls = {'n': 0}

        def interrupt(*args, **kwargs):
            calls['n'] += 1
            if calls['n'] == 2:
                raise RuntimeError('fictional crash before commit')
            return original(*args, **kwargs)

        with mock.patch.object(brain_events, 'append_ledger', side_effect=interrupt):
            with self.assertRaises(RuntimeError):
                migrate_role(self.store, 'fake')
        connection = sqlite3.connect(str(self.db))
        try:
            self.assertEqual(connection.execute(
                'SELECT COUNT(*) FROM event_ledger').fetchone()[0], 0)
            self.assertEqual(connection.execute(
                'SELECT COUNT(*) FROM event_ledger_imports').fetchone()[0], 0)
        finally:
            connection.close()
        self.assertTrue((self.role_dir / 'stage-evidence.jsonl').exists())
        migrate_role(self.store, 'fake')
        self.assertEqual(self._rows('stage-evidence'), self.expected['stage-evidence.jsonl'])

    def test_retry_after_database_commit_but_before_archive(self):
        with mock.patch.object(Path, 'unlink', side_effect=OSError('fictional unlink failure')):
            with self.assertRaises(OSError):
                migrate_role(self.store, 'fake')
        self.assertTrue((self.role_dir / 'stage-evidence.jsonl').exists())
        migrate_role(self.store, 'fake')
        self.assertFalse((self.role_dir / 'stage-evidence.jsonl').exists())
        self.assertEqual(self._rows('stage-evidence'), self.expected['stage-evidence.jsonl'])


if __name__ == '__main__':
    unittest.main()
