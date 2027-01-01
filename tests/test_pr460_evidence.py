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
        from veil.brain.storage import brain_events, brain_writer
        from veil.brain.storage.brain_authority import initialize

        path = self.lc.root / 'brain.db'
        initialize(path)
        self.db = sqlite3.connect(path)
        self.addCleanup(self.db.close)
        brain_writer.apply_create_memory(self.db, {'id': 'm1', 'body': 'Fictional memory'})
        brain_events.upsert_event(self.db, {'event_id': 'e1', 'memory_id': 'm1', 'status': 'active'})
        self.db.commit()

    def chat(self, *entries):
        self.chat_path.write_text(''.join(
            json.dumps({'role': role, 'message_id': mid, 'content': text}) + '\n'
            if role else '{bad json}\n' for mid, role, text in entries
        ), encoding='utf-8')

    def ledger(self, mid, text):
        self.db.execute("INSERT INTO event_ledger(ledger_seq,kind,source_file,event_id,payload_json) "
                        "VALUES (1,'stage-evidence','test','e1',?)",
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
        self.db.execute("INSERT INTO sources(memory_id,ord,kind,ref,status) VALUES ('m1', 1, 'chat', 'u1', NULL)")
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

    def test_incomplete_current_schema_never_confirms_missing_delete_state(self):
        claim = 'Fictional promise'
        self.chat(('u1', 'user', claim))
        self.ledger('u1', claim)
        self.db.execute('DROP TABLE delete_requests')
        self.db.commit()
        self.assertEqual(0, self.origins(claim, 'event:e1', 'memory:m1'))
