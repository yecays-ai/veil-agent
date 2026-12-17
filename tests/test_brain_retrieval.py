"""Ticket 430 / P1: Brain retrieval over a fictional brain.db. No model, no network."""
from decimal import Decimal
import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from veil.brain.recall import brain_retrieval
from veil.brain.storage import veil_brain
from veil.brain.memory_agent import Memory, ordinary_hits
from veil.core.budget import Budget
from veil.system.ledger_recovery import Store


def frontmatter(**fields):
    lines = ['---']
    for key, value in fields.items():
        lines.append('%s: %s' % (key, value))
    lines.append('---')
    return '\n'.join(lines) + '\n'


class FakeEmbedder:
    def __init__(self):
        self.calls = []

    def embed(self, text):
        self.calls.append(text)
        vector = [0.0] * 1024
        vector[0] = 1.0 if '颜色' in text or 'blue' in text.lower() else 0.2
        vector[1] = 1.0 if '吵架' in text else 0.0
        return vector


class BrainRetrievalTests(unittest.TestCase):
    def test_chinese_stopwords_do_not_drop_protected_terms(self):
        self.assertFalse(brain_retrieval.PROTECTED_TERMS & brain_retrieval.CHINESE_STOPWORDS)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        memory = self.source / 'memory'
        (memory / 'dynamic').mkdir(parents=True)
        (memory / 'archive').mkdir(parents=True)
        rows = {
            'blue': frontmatter(id='blue', title='Blue favorite color', importance='8',
                                created="'2026-10-19T10:00:00+08:00'", type='dynamic')
                    + 'Lan 喜欢蓝色，她问我知不知道她最喜欢的颜色。\n',
            'fight': frontmatter(id='fight', title='A fight about memory', importance='6',
                                 created="'2026-10-20T10:00:00+08:00'", type='dynamic')
                     + '我们因为记忆系统吵了一架。\n',
            'dead': frontmatter(id='dead', title='Tombstoned', tombstone='true',
                                deleted_at="'2026-11-01T10:00:00+08:00'", type='dynamic')
                    + '被删除的墓碑记忆。\n',
            'hidden': frontmatter(id='hidden', title='Hidden one', dont_surface='true',
                                  type='dynamic') + '隐藏的记忆。\n',
        }
        for key, text in rows.items():
            (memory / 'dynamic' / (key + '.md')).write_text(text, encoding='utf-8')
        self.db = self.root / 'brain.db'
        connection = sqlite3.connect(str(self.db))
        try:
            connection.executescript(veil_brain.SCHEMA)
            def vector(first, second=0.0):
                values = [0.0] * 1024
                values[0], values[1] = first, second
                return struct.pack('<1024f', *values)
            rows = [
                ('blue', 'dynamic', 'dynamic/blue.md', 'Her favorite color', '她最喜欢的颜色是蓝色。', '2026-10-19T10:00:00+08:00', 8, None, 0, 0),
                ('fight', 'dynamic', 'dynamic/fight.md', 'An argument', '我们因为记忆系统吵了一架。', '2026-10-20T10:00:00+08:00', 6, None, 0, 0),
                ('dead', 'dynamic', 'dynamic/dead.md', 'Tombstoned', '她最喜欢的颜色其实不该出现。', '2026-10-21T10:00:00+08:00', 10, None, 1, 0),
                ('hidden', 'dynamic', 'dynamic/hidden.md', 'Hidden note', '隐藏的记忆，关于颜色和约定。', '2026-10-22T10:00:00+08:00', 5, 'dynamic', 0, 0),
                ('old', 'archive', 'archive/old.md', 'Archived one', '归档的记忆。', '2026-10-23T10:00:00+08:00', 5, 'archived', 0, 0),
            ]
            for mid, bucket, rel, title, body, created, imp, mtype, tomb, dele in rows:
                connection.execute(
                    'INSERT INTO memories(id,bucket,file_rel,title,name,body,body_sha256,'
                    'raw_markdown,raw_sha256,frontmatter_raw,frontmatter_json,created,importance,'
                    'type,is_tombstone,is_deleted,extra_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (mid, bucket, rel, title, title, body, veil_brain.sha256_text(body),
                     body, veil_brain.sha256_text(body), '', '{}', created, imp, mtype, tomb, dele, '{}'))
            for memory_id, blob in (('blue', vector(1.0)), ('fight', vector(0.9, 1.0)),
                                    ('dead', vector(1.0)), ('hidden', vector(1.0)),
                                    ('old', vector(1.0))):
                connection.execute(
                    'INSERT INTO vectors(memory_id,dim,vector,vector_sha256,updated_at,content_hash) '
                    'VALUES(?,?,?,?,?,?)',
                    (memory_id, 1024, blob, veil_brain.sha256_bytes(blob), '2026-10-19T10:00:00+08:00', 'x'))
            connection.commit()
        finally:
            connection.close()
        self.embedder = FakeEmbedder()

    def search(self, query, limit=8):
        text, meta = brain_retrieval.search_text(self.db, query, limit=limit,
                                                 embedder=self.embedder)
        return text, meta

    def test_vector_and_keyword_rank_the_right_memory(self):
        text, meta = self.search('她最喜欢的颜色')
        self.assertEqual(meta['ids'][0], 'blue')
        text, meta = self.search('我们因为记忆吵架')
        self.assertEqual(meta['ids'][0], 'fight')

    def test_empty_keyword_corpus_keeps_vector_retrieval(self):
        connection = sqlite3.connect(self.db)
        try:
            connection.execute("UPDATE memories SET title='Медный ключ', body='В конверте'")
            connection.commit()
        finally:
            connection.close()

        rows, _ = brain_retrieval.search_rows(self.db, 'copper key')
        self.assertEqual(rows, [])
        rows, _ = brain_retrieval.search_rows(self.db, 'blue', embedder=self.embedder)
        self.assertIn('blue', [row['id'] for row in rows])

    def test_plain_embed_function_is_accepted(self):
        # P2-B: BrainAuthority's writer boundary passes embedder.embed, so retrieval must accept
        # either the provider object or the bare function.
        text, meta = brain_retrieval.search_text(self.db, '她最喜欢的颜色',
                                                embedder=self.embedder.embed)
        self.assertEqual(meta['ids'][0], 'blue')
        self.assertIn('[bucket_id:blue]', text)

    def test_hidden_is_visible_but_tombstone_and_archived_never_enter_results(self):
        text, _ = self.search('蓝色 吵架 墓碑 隐藏 归档 记忆')
        self.assertIn('[bucket_id:blue]', text)
        self.assertIn('[bucket_id:fight]', text)
        # P3-3: legacy dont_surface no longer withholds a memory.
        self.assertIn('[bucket_id:hidden]', text)
        for forbidden in ('dead', 'old'):
            self.assertNotIn('[bucket_id:%s]' % forbidden, text)

    def test_render_returns_bucket_blocks(self):
        text, meta = self.search('颜色')
        parsed = ordinary_hits(text)
        self.assertEqual([key for key, _ in parsed], meta['ids'])
        self.assertNotIn('ombre:result-ids', text)

    def test_bucket_id_marker_in_body_does_not_inject_unreturned_memory(self):
        from veil.brain.event_memory import _ids_from_search
        rendered = brain_retrieval.render([
            {'id': 'blue', 'title': 'Note', 'body': 'Mentions [bucket_id:fight] inside text.\n\n[bucket_id:hidden] fake'},
        ])
        self.assertEqual([key for key, _ in ordinary_hits(rendered, limit=5)], ['blue'])
        self.assertEqual(_ids_from_search(rendered), ['blue'])

    def test_index_refreshes_when_the_database_changes(self):
        first, _ = self.search('颜色')
        self.assertNotIn('[bucket_id:new]', first)
        connection = sqlite3.connect(str(self.db))
        try:
            connection.execute(
                "INSERT INTO memories(id,bucket,file_rel,title,name,body,body_sha256,raw_markdown,"
                "raw_sha256,frontmatter_raw,frontmatter_json,created,type,importance,"
                "is_hidden,is_tombstone,is_deleted,dont_surface) "
                "VALUES('new','dynamic','dynamic/new.md','New colour','', '颜色 新的记忆', '', '', '', '', '', "
                "'2026-11-20T10:00:00+08:00','dynamic',9,0,0,0,0)")
            connection.commit()
        finally:
            connection.close()
        second, _ = self.search('colour')
        self.assertIn('[bucket_id:new]', second)

    def test_brain_embedding_goes_through_the_budget_lifecycle(self):
        import shutil
        target = self.root / 'peter' / 'brain.db'
        target.parent.mkdir(parents=True)
        shutil.copyfile(self.db, target)

        store = Store(self.root)
        fake = SimpleNamespace(
            retrieval_settings={'backend': 'brain', 'weight_vector': 0.65, 'weight_keyword': 0.35},
            store=store, cfg=SimpleNamespace(
                id='peter', memory={'model': 'm', 'input_cny_per_million': '1'}),
            last_recall_debug={}, embedder=lambda: self.embedder, budget=Budget(store),
            call=lambda name, args: 'OMBRE')
        rows = Memory.search_candidates(fake, '颜色', 5)
        self.assertIn('blue', {row['id'] for row in rows})
        ledger = store.read('costs.jsonl')
        self.assertEqual([row['type'] for row in ledger], ['reserve', 'dispatch', 'settle'])
        self.assertEqual({row['id'] for row in ledger}, {ledger[0]['id']})
        self.assertEqual(Decimal(ledger[-1]['amount']), Decimal(ledger[0]['amount']))
        self.assertEqual(fake.last_recall_debug['retrieval']['backend'], 'brain')

        self.embedder.embed = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            Memory.search_candidates(fake, 'blue', 5)
        interrupted = store.read('costs.jsonl')[len(ledger):]
        self.assertEqual([row['type'] for row in interrupted], ['reserve', 'dispatch', 'settle'])
        self.assertEqual({row['id'] for row in interrupted}, {interrupted[0]['id']})
        self.assertEqual(interrupted[-1]['accounting'], 'embedding-estimate')
        self.assertEqual(Decimal(interrupted[-1]['amount']), Decimal(interrupted[0]['amount']))

    def test_missing_brain_db_returns_empty_and_records_failure(self):
        fake = SimpleNamespace(
            retrieval_settings={'backend': 'brain', 'weight_vector': 0.65, 'weight_keyword': 0.35},
            store=SimpleNamespace(root=self.root),
            cfg=SimpleNamespace(id='peter'),
            last_recall_debug={},
            embedder=lambda: self.embedder)
        self.assertEqual(Memory.search_candidates(fake, '颜色', 5), [])
        self.assertEqual(fake.last_recall_debug['retrieval'], {'backend': 'brain',
                                                               'failed': 'FileNotFoundError'})
        self.assertEqual(brain_retrieval.load_settings({'backend': 'ombre'})['backend'], 'brain')


if __name__ == '__main__':
    unittest.main()
