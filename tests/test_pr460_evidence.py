import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from veil.brain.learned_context import LearnedContext


class Pr460EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lc = LearnedContext(Path(tmp.name), 'fake', {'file': 'learned-context.json'})
        self.lc.root.mkdir()
        self.chat_path = self.lc.root / 'chat.jsonl'
        self.db = sqlite3.connect(self.lc.root / 'brain.db')
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE memories (id TEXT, is_tombstone INTEGER, is_deleted INTEGER);
            CREATE TABLE events (event_id TEXT, memory_id TEXT);
            CREATE TABLE event_stages (stage_id TEXT PRIMARY KEY, event_id TEXT, state TEXT);
            CREATE TABLE event_ledger (id INTEGER PRIMARY KEY, ledger_seq INTEGER, kind TEXT,
                                       event_id TEXT, payload_json TEXT,stage_id TEXT,memory_id TEXT);
            CREATE TABLE quotes (memory_id TEXT, ord INTEGER, speaker TEXT, text TEXT);
            CREATE TABLE sources (memory_id TEXT, ord INTEGER, kind TEXT, ref TEXT, status TEXT);
            INSERT INTO memories VALUES ('m1', 0, 0);
            INSERT INTO events VALUES ('e1', 'm1');
        """)

    def chat(self, *entries):
        self.chat_path.write_text(''.join(
            json.dumps({'role': role, 'message_id': mid, 'content': text}) + '\n'
            if role else '{bad json}\n' for mid, role, text in entries
        ), encoding='utf-8')

    def ledger(self, mid, text):
        self.db.execute("INSERT INTO event_ledger VALUES (NULL, 1, 'stage-evidence', 'e1', ?,NULL,NULL)",
                        (json.dumps({'kind': 'chat', 'role': 'user', 'message_id': mid,
                                     'text': text}),))
        self.db.commit()

    def quote(self, text):
        self.db.execute("INSERT INTO quotes VALUES ('m1', 1, 'user', ?)", (text,))
        self.db.commit()

    def origins(self, claim, *sources):
        return self.lc._evaluate_sources(sources)['valid_origin_count']

    def test_event_and_quotes_deduplicate_via_raw_chat_and_reverify_after_deletion(self):
        claim = '周末不要发长消息'
        self.chat(('u1', 'user', claim))
        self.ledger('u1', claim)
        self.quote(claim)
        self.assertEqual(1, self.origins(claim, 'chat:u1', 'event:e1', 'memory:m1'))
        self.lc.invoke('jot_about_lan', {'section': 'relationship', 'ops': [
            {'op': 'add', 'text': claim, 'status': 'confirmed', 'sources': ['event:e1', 'memory:m1']},
        ]})
        self.assertEqual('confirmed', self.lc.read()['relationship']['items'][0]['status'])
        self.chat_path.unlink()
        live = self.lc.read()['relationship']['items'][0]
        self.assertEqual('confirmed', live['status'])
        reviewed = self.lc.reverify_relationship_evidence()['items'][0]
        self.assertEqual('uncertain', reviewed['status'])
        self.assertEqual(['event:e1', 'memory:m1'], reviewed['missing_refs'])

    def test_bad_raw_or_mismatched_ledger_never_falls_back_to_copied_text(self):
        claim = '周末不要发长消息'
        self.ledger('u1', claim)
        self.quote(claim)
        for entries in [(('u1', 'assistant', claim),), (('u1', 'user', ''),),
                        (('u1', 'user', '周末可以发消息'), ('u2', 'user', claim)),
                        (('u1', 'user', claim), ('u1', 'assistant', claim))]:
            with self.subTest(entries=entries):
                self.chat(*entries)
                self.assertEqual(0, self.origins(claim, 'event:e1', 'memory:m1'))
        self.chat(('u1', 'assistant', claim))
        self.assertEqual(0, self.origins(claim, 'chat:u1'))
        self.chat(('u1', 'user', '周末不发消息'))
        self.assertEqual(0, self.origins('周末不发消息', 'event:e1', 'memory:m1'))

    def test_quote_with_authoritative_chat_ref_is_not_a_second_origin(self):
        claim = '周末不要发长消息'
        self.chat(('u1', 'user', claim))
        self.quote(claim)
        self.db.execute("INSERT INTO sources VALUES ('m1', 1, 'chat', 'u1', NULL)")
        self.db.commit()
        self.assertEqual(1, self.origins(claim, 'memory:m1', 'chat:u1'))
        self.chat(('u2', 'user', claim))
        self.assertEqual(0, self.origins(claim, 'memory:m1'))

    def test_deleted_memory_disables_related_event_and_quote_proof(self):
        claim = '周末不要发长消息'
        self.chat(('u1', 'user', claim))
        self.ledger('u1', claim)
        self.quote(claim)
        self.db.execute("UPDATE memories SET is_deleted=1 WHERE id='m1'")
        self.db.commit()
        self.assertEqual(0, self.origins(claim, 'event:e1', 'memory:m1'))
        self.assertEqual(1, self.origins(claim, 'chat:u1'))
