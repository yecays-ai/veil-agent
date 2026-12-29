"""Regression checks for the #662 Dream and library review."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from veil.brain.brain_p4_api import library
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.brain.storage import brain_events, brain_writer, veil_brain
from veil.brain.storage.brain_read import BrainRead, read_dream_memories
from veil.core.veil_agent import Budget, Character, Store


class DreamLibraryReviewTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name))
        self.cfg = Character('sample', 'Sample', 'fixture', 20, 1024, {}, 'test',
                             {'events': {'enabled': True}})
        self.memory = self.open_memory()
        self.db = self.memory.brain_authority.db_path
        self.hub = SimpleNamespace(chat=SimpleNamespace(
            store=self.store, cfg=self.cfg, memory=self.memory))
        self.tools = NativeMemoryTools(self.memory)

    def open_memory(self):
        memory = Memory(self.cfg, self.store, Budget(self.store), None)
        memory.embedder = lambda: None
        return memory

    def hold(self, body, **fields):
        return self.memory.created_id(self.memory.call('hold', {'content': body, **fields}))

    def items(self, **params):
        return library(self.hub, {k: [v] for k, v in params.items()})['items']

    def ids(self, q):
        return [item['memory_id'] for item in self.items(q=q)]

    def put_events(self, mid, events):
        with closing(brain_writer.connect_write(self.db)) as db, brain_writer._write_tx(db):
            for eid, last_at, status, close_reason in events:
                brain_events.upsert_event(db, {
                    'event_id': eid, 'memory_id': mid, 'last_at': last_at, 'status': status,
                    'closed_reason': close_reason, 'title': eid, 'story': eid,
                }, ensure=False, commit=False)

    def test_dream_scoped_read_matches_all_cards_and_reverse_links(self):
        from veil.brain.storage.brain_authority import Sidecar
        a, b, c = [self.hold('A fictional stage ' + k) for k in 'abc']
        Sidecar(self.store, self.cfg.id, self.memory.budget.clock).link(b, a)
        full = {m['id']: m for m in read_dream_memories(self.db)}
        self.assertEqual(read_dream_memories(self.db, a), [full[a]])
        with BrainRead(self.db) as reader:
            self.assertEqual(reader.experience_links([a])[a], {b})
        meta, = read_dream_memories(self.db, a, metadata_only=True)
        self.assertEqual(meta['fingerprint'], full[a]['fingerprint'])
        self.assertNotIn('body', meta)
        self.assertEqual(read_dream_memories(self.db, [a, c, 'missing']),
                         [m for mid, m in full.items() if mid in (a, c)])
        self.assertEqual(read_dream_memories(self.db, []), [])

    def test_dream_filters_closed_before_picking_in_utc_order(self):
        east = ('east', '2026-05-01T20:00:00+08:00', 'open', '')
        west = ('west', '2026-05-01T10:00:00-04:00', 'open', '')
        east_closed = ('east', '2026-05-01T23:30:00+08:00', 'closed', 'emptied')
        west_finished = (*west[:2], 'closed', 'finished')
        for owner, order in (('one', [east, west]), ('two', [west, east])):
            mid = self.hold('A synthetic card', title=owner)
            events = [(owner + eid, *rest) for eid, *rest in order]
            self.put_events(mid, events)
            selected = owner + 'west'
            self.assertEqual(self.items(id=mid)[0]['event']['event_id'], selected)
            self.assertEqual(read_dream_memories(self.db, mid)[0]['event_id'], selected)
            with BrainRead(self.db) as db:
                self.assertEqual(db.experience_candidates([mid], events=True)[mid]['event_id'], selected)
            self.put_events(mid, [(owner + east_closed[0], *east_closed[1:])])
            self.assertEqual(read_dream_memories(self.db, mid)[0]['event_id'], owner + 'west')
            with BrainRead(self.db) as db:
                self.assertEqual(db.experience_candidates([mid], events=True)[mid]['event_id'], owner + 'west')
            self.assertEqual(self.memory.experience_candidates([mid], events=self.tools.events)[mid]['event_id'], owner + 'west')
            self.put_events(mid, [(owner + west_finished[0], *west_finished[1:])])
            self.assertEqual(read_dream_memories(self.db, mid), [])
            self.assertNotIn(mid, [item['id'] for item in read_dream_memories(self.db)])
            # Experience may revisit a finished story; Dream must not reorganise it.
            with BrainRead(self.db) as db:
                self.assertEqual(db.experience_candidates([mid], events=True)[mid]['event_id'], owner + 'west')
        same_instant = self.hold('UTC tie', title='UTC tie')
        self.put_events(same_instant, [
            ('z-tie', '2026-05-01T10:00:00-04:00', 'open', ''),
            ('a-tie', '2026-05-01T22:00:00+08:00', 'open', ''),
        ])
        self.assertEqual(read_dream_memories(self.db, same_instant)[0]['event_id'], 'a-tie')
        self.assertEqual(self.items(id=same_instant)[0]['event']['event_id'], 'a-tie')
        self.put_events(same_instant, [('z-tie', '2026-05-01T12:00:00-04:00', 'closed', 'finished')])
        self.assertEqual(read_dream_memories(self.db, same_instant)[0]['event_id'], 'a-tie')
        self.assertEqual(self.memory.experience_candidates([same_instant], events=self.tools.events)
                         [same_instant]['event_id'], 'z-tie')

    def test_search_matches_display_without_edit_normalisation(self):
        mid = self.hold('  moon\r\n', why_remembered='book')
        self.assertEqual(self.ids('book moon'), [mid])
        self.assertEqual(self.ids('moon ' + mid), [mid])
        self.assertEqual(self.ids('book   moon'), [])
        detail = self.items(id=mid)[0]
        self.assertEqual(detail['body'], 'moon')
        self.assertEqual(detail['body_exact'], '  moon\r\n')
        self.assertEqual(detail['edit_revision'],
                         brain_writer.memory_edit_revision('  moon\r\n', '', 'book'))

    def test_nul_is_preserved_and_indexes_update_without_losing_suffix(self):
        mid = self.hold('a\x00moonlight' + 'x' * 45, title='Sample')
        self.assertEqual(self.items(id=mid)[0]['body_exact'], 'a\x00moonlight' + 'x' * 45)
        for query in ('mo', 'moo', 'moonlight', '\x00moonlight'):
            self.assertEqual(self.ids(query), [mid], query)
        revision = self.items(id=mid)[0]['edit_revision']
        self.assertTrue(self.tools.panel_edit(mid, {'content': 'a\x00quartzboard'},
                                              expected_sha256=revision)[0])
        self.assertEqual(self.ids('quartzboard'), [mid])
        self.assertEqual(self.ids('moonlight'), [])
        self.assertTrue(self.tools.panel_delete(mid)[0])
        self.assertEqual(self.ids('quartzboard'), [])
        with closing(sqlite3.connect(self.db)) as db:
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='library_memories'").fetchone():
                self.assertEqual(db.execute("SELECT v FROM library_memories_config WHERE k='version'").fetchone(), (4,))
                self.assertFalse(any(b'boa' in blob for blob, in db.execute('SELECT block FROM library_memories_data')))
        self.assertTrue(veil_brain.check_db(self.db)['digest_ok'])

    def test_startup_rebuild_agrees_with_exact_search_on_legacy_text(self):
        mid = self.hold('legacy\x00moonlight', title='Straße', why_remembered='BOOK')
        event_card = self.hold('Projection not shown.', title='Event')
        with closing(brain_writer.connect_write(self.db)) as db, brain_writer._write_tx(db):
            brain_events.upsert_event(db, {
                'event_id': 'event', 'memory_id': event_card, 'status': 'open',
                'story': 'intro\x00robocrow 雨夜画廊', 'title': 'Event',
            }, ensure=False, commit=False)
            brain_events.upsert_stage(db, {
                'stage_id': 'stage', 'event_id': 'event', 'state': 'committed',
                'why': 'because\x00quartzboard 新的回忆',
            }, ensure=False, commit=False)
        with closing(sqlite3.connect(self.db)) as db, db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='library_memories'").fetchone():
                self.skipTest('SQLite trigram support is optional')
            db.execute('BEGIN IMMEDIATE')
            for table in ('memories', 'events', 'event_stages'):
                index = 'library_' + table
                for change in ('insert', 'delete', 'update'):
                    db.execute(f'DROP TRIGGER {index}_{change}')
                db.execute(f'DROP TABLE {index}')
        queries = ('moonlight', 'STRASSE BOOK legacy', 'ssE bOoK', 'robo', '\x00robocrow',
                   '雨夜画', 'quartzboard', '新的回', 'reason not present', r'\u0000')
        expected = {q: self.ids(q) for q in queries}
        self.assertEqual(expected['moonlight'], [mid])
        self.assertEqual(expected['STRASSE BOOK legacy'], [mid])
        self.assertEqual(expected['雨夜画'], [event_card])
        self.assertEqual(expected['quartzboard'], [event_card])
        self.assertEqual(expected['新的回'], [event_card])
        self.assertEqual(self.items(id=event_card)[0]['why'], 'because\x00quartzboard 新的回忆')
        self.assertEqual(expected['reason not present'], [])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("CREATE VIRTUAL TABLE library_memories USING fts5(text,content='',tokenize='trigram',detail=none,columnsize=0)")
            db.execute("INSERT INTO library_memories(rowid,text) SELECT rowid,body FROM memories")
            db.execute("CREATE TRIGGER library_memories_insert AFTER INSERT ON memories BEGIN "
                       "INSERT INTO library_memories(rowid,text) VALUES(new.rowid,new.body); END")
        self.open_memory()
        self.assertEqual({q: self.ids(q) for q in queries}, expected)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertIn('json_quote(', db.execute(
                "SELECT sql FROM sqlite_schema WHERE name='library_memories_insert'").fetchone()[0])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sqlite_schema WHERE type='trigger' AND name LIKE 'library_%'").fetchone(), (9,))
        self.assertTrue(veil_brain.check_db(self.db)['digest_ok'])
