"""P3-2: event auxiliary ledgers live in brain.db and survive export/backup."""
from test_brain_writer import seed_memory
import json
from contextlib import closing
import sqlite3
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from veil.brain.storage import brain_events
from veil.brain.storage.brain_migrate import migrate_role
from veil.brain.storage.brain_authority import initialize
from veil.core.veil_agent import Store


class LedgerFixture(unittest.TestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()) + '/data')
        self.role_dir = self.store.root / 'fake'
        self.role_dir.mkdir(parents=True)
        self.db = self.role_dir / 'brain.db'
        initialize(self.db)

    def _rows(self, kind):
        with closing(sqlite3.connect(self.db)) as db:
            return brain_events.read_ledger(db, kind)


class EventLedgerTests(LedgerFixture):
    def setUp(self):
        super().setUp()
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

    def test_state_import_never_commits_half_a_migration(self):
        from veil.brain.storage import brain_writer

        with mock.patch.object(brain_writer, 'apply_digest', side_effect=RuntimeError('after state import')):
            with self.assertRaisesRegex(RuntimeError, 'after state import'):
                migrate_role(self.store, 'fake')
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(brain_events.read_state(db, 'event-dream'), {})
            self.assertEqual(db.execute('SELECT COUNT(*) FROM event_ledger').fetchone()[0], 0)
        self.assertTrue((self.role_dir / 'event-dream.json').is_file())
        self.assertEqual(migrate_role(self.store, 'fake')['migrated_files'], 4)

    def test_missing_identity_cannot_retire_unimported_event_or_stage(self):
        for name, valid, incomplete in (
            ('events.jsonl', {'event_id': 'E1', 'story': 'First'}, {'story': 'Unidentified'}),
            ('event-stages.jsonl', {'event_id': 'E1', 'stage_id': 'S1'}, {'event_id': 'E1', 'text': 'Lost stage'}),
        ):
            with self.subTest(name=name):
                path = self.role_dir / name
                original = ('\n'.join(json.dumps(r) for r in [valid, incomplete]) + '\n').encode()
                path.write_bytes(original)
                with self.assertRaisesRegex(RuntimeError, name + ' 第 2 行'):
                    migrate_role(self.store, 'fake')
                self.assertEqual(path.read_bytes(), original)
                with closing(sqlite3.connect(self.db)) as db:
                    for table in ('events', 'event_stages', 'event_ledger_imports'):
                        self.assertEqual(db.execute('SELECT count(*) FROM ' + table).fetchone()[0], 0)
                path.unlink()

    def test_failed_archive_retry_keeps_later_story_edits_and_exact_original_bytes(self):
        from veil.brain.storage import brain_writer, veil_brain

        source = self.role_dir / 'events.jsonl'
        original = b'{"event_id":"E1","story":"The initial draft","status":"open"}\n'
        evidence_path = self.role_dir / 'stage-evidence.jsonl'
        before_evidence = json.loads(evidence_path.read_text(encoding='utf-8'))
        source.write_bytes(original)
        unlink = Path.unlink

        def fail_original(path, *args, **kwargs):
            if path == source:
                raise OSError('simulated failure retiring the original source')
            return unlink(path, *args, **kwargs)

        with mock.patch.object(Path, 'unlink', fail_original):
            with self.assertRaisesRegex(OSError, 'retiring the original source'):
                migrate_role(self.store, 'fake')
        self.assertEqual(source.read_bytes(), original)

        with closing(brain_writer.connect_write(self.db)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            event = brain_events.read_rows(db, 'events', 'E1')[0]
            brain_events.upsert_event(db, {**event, 'story': 'Lan changed the current story.'},
                                     commit=False, ensure=False)
            brain_writer.apply_digest(db)

        result = migrate_role(self.store, 'fake')
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(brain_events.read_event(db, 'E1')['story'], 'Lan changed the current story.')
        self.assertTrue(veil_brain.check_db(self.db)['digest_ok'])
        self.assertFalse(source.exists())
        self.assertFalse(evidence_path.exists())
        self.assertEqual(self._rows('stage-evidence'), [before_evidence])
        self.assertEqual((Path(result['archive']) / 'events.jsonl').read_bytes(), original)

    def test_old_file_with_changed_bytes_cannot_overwrite_a_later_brain_edit(self):
        from veil.brain.storage import brain_writer

        source = self.role_dir / 'events.jsonl'
        original = b'{"event_id":"E1","story":"Old","status":"open"}\n'
        source.write_bytes(original)
        first = migrate_role(self.store, 'fake')
        with closing(brain_writer.connect_write(self.db)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            brain_events.upsert_event(db, {'event_id': 'E1', 'status': 'open', 'story': 'New'},
                                      commit=False, ensure=False)
            brain_writer.apply_digest(db)
        changed = original.replace(b'\n', b'\r\n')
        source.write_bytes(changed)
        with self.assertRaisesRegex(RuntimeError, 'events.jsonl.*不能覆盖现有记忆'):
            migrate_role(self.store, 'fake')
        self.assertEqual(source.read_bytes(), changed)
        self.assertEqual((Path(first['archive']) / source.name).read_bytes(), original)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(brain_events.read_event(db, 'E1')['story'], 'New')

    def test_import_refuses_a_database_that_no_longer_matches_its_baseline(self):
        from veil.brain.storage import brain_writer, veil_brain

        with closing(brain_writer.connect_write(self.db)) as db:
            key = seed_memory(db, {'body': 'original'})['memory_id']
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
        with closing(sqlite3.connect(str(db))) as connection:
            self.assertEqual(len(brain_events.read_ledger(connection, 'stage-evidence')), 1)


class LosslessMigrationTests(LedgerFixture):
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
        super().setUp()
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
        with closing(sqlite3.connect(str(self.db))) as conn:
            item = brain_events.read_event(conn, 'V01')
            self.assertEqual(brain_events.read_rows(conn, 'event-stages')[0]['event_row'], {'kept': True})
            self.assertEqual(item['payload']['a_field_from_the_future'], {'kept': True})
            self.assertEqual([stage['stage_id'] for stage in item['stages']], ['S1', 'S2'])
        for name, kind in brain_events.EVENT_LEDGER_FILES.items():
            rows = self._rows(kind)
            self.assertEqual(rows, [json.loads(json.dumps(row)) for row in self.expected[name]],
                             name)
        with closing(sqlite3.connect(str(self.db))) as connection:
            self.assertEqual(brain_events.read_state(connection, 'event-dream'),
                             self.expected['event-dream.json'])
            self.assertEqual({row[0] for row in connection.execute('SELECT source_file FROM event_ledger_imports')},
                             set(brain_events.EVENT_LEDGER_FILES) | {
                                 'events.jsonl', 'event-stages.jsonl', brain_events.EVENT_STATE_FILE})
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
        with closing(sqlite3.connect(str(self.db))) as connection:
            self.assertEqual(connection.execute(
                'SELECT COUNT(*) FROM event_ledger').fetchone()[0], 0)
            self.assertEqual(connection.execute(
                'SELECT COUNT(*) FROM event_ledger_imports').fetchone()[0], 0)
        self.assertTrue((self.role_dir / 'stage-evidence.jsonl').exists())
        migrate_role(self.store, 'fake')
        self.assertEqual(self._rows('stage-evidence'), self.expected['stage-evidence.jsonl'])


if __name__ == '__main__':
    unittest.main()
