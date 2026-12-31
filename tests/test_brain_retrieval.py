"""Ticket 430 / P1: Brain retrieval over a fictional brain.db. No model, no network."""
from contextlib import closing
from decimal import Decimal
import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from embedding_fixture import embedding_client
from veil.brain.recall import brain_retrieval
from veil.brain.storage import brain_writer
from veil.brain.storage import veil_brain
from veil.brain.recall.recall_lifecycle import RecallLifecycle
from veil.core.budget import Budget
from veil.system.ledger_recovery import Store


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
        protected = "今天 昨天 明天 现在 刚才 以前 上次 那天 那晚 去年 前年 不 没 没有 别 不要 不能 不是 约定 说好 答应 保证 记得 纪念日 我 你 她 他 我们 你们 他们 Mira River"
        self.assertEqual(brain_retrieval.tokenize(protected + " 啊", stopwords_enabled=True),
                         protected.lower().split())

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / 'brain.db'
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.executescript(veil_brain.SCHEMA)
            brain_writer.ensure_schema(connection)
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
                    (mid, bucket, rel, title, title, body, brain_writer._sha(body),
                     b'', brain_writer._sha(body), '', '{}', created, imp, mtype, tomb, dele, '{}'))
            connection.execute("UPDATE memories SET dont_surface=1 WHERE id='hidden'")
            for memory_id, blob in (('blue', vector(1.0)), ('fight', vector(0.9, 1.0)),
                                    ('dead', vector(1.0)), ('hidden', vector(1.0)),
                                    ('old', vector(1.0))):
                connection.execute(
                    'INSERT INTO vectors(memory_id,dim,vector,vector_sha256,updated_at,content_hash) '
                    'VALUES(?,?,?,?,?,?)',
                    (memory_id, 1024, blob, brain_writer._sha(blob), '2026-10-19T10:00:00+08:00', 'x'))
        self.embedder = FakeEmbedder()

    def search(self, query, limit=8):
        return brain_retrieval.search_rows(self.db, query, limit=limit, embedder=self.embedder)

    def test_vector_and_keyword_rank_the_right_memory(self):
        _, meta = self.search('她最喜欢的颜色')
        self.assertEqual(meta['ids'][0], 'blue')
        _, meta = self.search('我们因为记忆吵架')
        self.assertEqual(meta['ids'][0], 'fight')

    def test_vector_only_search_normalizes_and_ignores_zero_and_opposite_directions(self):
        index = brain_retrieval.BrainIndex(self.db)
        query = [2.0] + [0.0] * 1023
        hits = index.search('', query_vector=query, weights=(1, 0))
        scores = {row['id']: row['score'] for row in hits}
        self.assertAlmostEqual(scores['blue'], 1.0)
        self.assertAlmostEqual(scores['fight'], 0.9 / (1.81 ** 0.5), places=6)
        for scale in (0, -1):
            self.assertEqual(index.search('', query_vector=[x * scale for x in query], weights=(1, 0)), [])

    def test_standalone_search_hides_pending_deletions_when_schema_supports_them(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            for ddl in brain_writer.TABLE_DDLS:
                db.execute(ddl)
            db.execute("INSERT INTO delete_requests(request_id,memory_id,status) VALUES('a','blue','pending')")
        self.assertNotIn('blue', self.search('blue')[1]['ids'])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE delete_requests SET status='cancelled' WHERE request_id='a'")
        self.assertIn('blue', self.search('blue')[1]['ids'])

    def test_empty_keyword_corpus_keeps_vector_retrieval(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE memories SET title='Медный ключ', body='В конверте'")

        rows, _ = brain_retrieval.search_rows(self.db, 'copper key')
        self.assertEqual(rows, [])
        rows, _ = brain_retrieval.search_rows(self.db, 'blue', embedder=self.embedder)
        self.assertIn('blue', [row['id'] for row in rows])

    def test_keyword_only_and_incompatible_model_skip_vectors_before_any_paid_call(self):
        from veil.brain.storage.brain_read import BrainRead

        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO meta(key,value) VALUES('embedding_model','model-a')")
        index = brain_retrieval.BrainIndex(self.db)
        embedding = Mock(return_value=[1.0] * 1024)
        vector_rows = BrainRead.vector_rows
        seen = []

        def tracked(reader, ids):
            for key, vector in vector_rows(reader, ids):
                seen.append(key)
                yield key, vector

        with patch.object(BrainRead, 'vector_rows', tracked):
            first = index.search('blue color')
            self.assertTrue(first)
            diag = {}
            self.assertEqual(index.search('blue color', embedder=SimpleNamespace(embed=embedding), model='model-b',
                                          diagnostics=diag), first)
            self.assertTrue(diag['model_mismatch'])
            keyword = index.search('blue color', embedder=embedding, model='model-a', weights=(0, 1))
            self.assertEqual([r['id'] for r in keyword], [r['id'] for r in first])
            embedding.assert_not_called()
            self.assertEqual(seen, [])
            query = [1.0] * 1024
            index.search('blue color', query_vector=query, model='model-a')
            self.assertEqual(set(seen), {'blue', 'fight', 'hidden'})
        self.assertTrue(all(len(row) == 5 for row in index.rows))  # metadata and revision only, not bodies

    def test_common_terms_cannot_cancel_vector_hits_or_hide_date_matches(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE memories SET title='', body='paper boat lake', body_sha256=''")
            db.execute("UPDATE memories SET body='paper boat lake violet' WHERE id='fight'")
        index = brain_retrieval.BrainIndex(self.db)
        today = index.search('paper violet', date_to='2026-10-19')
        self.assertEqual([row['id'] for row in today], ['blue'])
        hybrid = index.search('paper violet', query_vector=self.embedder.embed('blue'), weights=(0.2, 0.8))
        self.assertIn('blue', {row['id'] for row in hybrid})

    def test_keyword_refresh_reuses_unchanged_tokens_without_stale_results(self):
        index = brain_retrieval.BrainIndex(self.db)
        index.refresh()
        body = 'Copper compass in the railway station.'
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE memories SET body=?,body_sha256=? WHERE id='blue'",
                       (body, brain_writer._sha(body)))
            db.execute("UPDATE memories SET title='Rainy walk' WHERE id='fight'")
            db.execute("UPDATE memories SET is_deleted=1 WHERE id='hidden'")
        with patch.object(brain_retrieval, 'tokenize', wraps=brain_retrieval.tokenize) as tokenize:
            index.refresh(force=True)
            self.assertEqual(len(tokenize.call_args_list), 2)
            self.assertTrue(any(body in call.args[0] for call in tokenize.call_args_list))
        fresh = brain_retrieval.BrainIndex(self.db)
        for query in ('copper compass', 'rainy walk', 'blue color', '蓝色', '记忆吵架', '蘑菇'):
            for vector in (None, self.embedder.embed(query)):
                with self.subTest(query=query, hybrid=vector is not None):
                    self.assertEqual(index.search(query, query_vector=vector), fresh.search(query, query_vector=vector))

    def test_edit_between_ranking_and_hydration_is_rescored_without_another_embedding(self):
        index = brain_retrieval.BrainIndex(self.db)
        hydrate = index._winner_content

        def edit_before_read(rows):
            with closing(sqlite3.connect(self.db)) as db, db:
                body = 'A completely different concern.'
                db.execute("UPDATE memories SET body=?,body_sha256=? WHERE id='blue'",
                           (body, brain_writer._sha(body)))
                db.execute("DELETE FROM vectors WHERE memory_id='blue'")
            return hydrate(rows)

        with patch.object(index, '_winner_content', side_effect=[None]) as raced:
            def once(rows):
                raced.side_effect = hydrate
                return edit_before_read(rows)
            raced.side_effect = once
            keys = {row['id'] for row in index.search('blue 颜色', embedder=self.embedder)}
        self.assertNotIn('blue', keys)
        self.assertEqual(self.embedder.calls, ['blue 颜色'])

    def test_plain_embed_function_is_accepted(self):
        # P2-B: BrainAuthority's writer boundary passes embedder.embed, so retrieval must accept
        # either the provider object or the bare function.
        rows, meta = brain_retrieval.search_rows(self.db, '她最喜欢的颜色', embedder=self.embedder.embed)
        self.assertEqual(meta['ids'][0], 'blue')
        self.assertIn('[bucket_id:blue]', brain_retrieval.format_hit(rows[0]))

    def test_hidden_is_visible_but_tombstone_and_archived_never_enter_results(self):
        rows, _ = self.search('蓝色 吵架 墓碑 隐藏 归档 记忆')
        ids = {row['id'] for row in rows}
        self.assertTrue({'blue', 'fight', 'hidden'} <= ids)
        self.assertTrue(ids.isdisjoint({'dead', 'old'}))

    def test_index_sees_uncheckpointed_wal_commits(self):
        index = brain_retrieval.BrainIndex(self.db)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA wal_autocheckpoint=0')
            index.refresh()
            self.assertNotIn('old', {r[0] for r in index.rows})
            db.execute("UPDATE memories SET type='dynamic',bucket='dynamic' WHERE id='old'")
            db.commit()
            index.refresh()
            self.assertIn('old', {r[0] for r in index.rows})

    def test_index_refreshes_when_the_database_changes(self):
        first, _ = self.search('颜色')
        self.assertNotIn('new', {r['id'] for r in first})
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute(
                "INSERT INTO memories(id,bucket,file_rel,title,name,body,body_sha256,raw_markdown,"
                "raw_sha256,frontmatter_raw,frontmatter_json,created,type,importance,"
                "is_hidden,is_tombstone,is_deleted,dont_surface) "
                "VALUES('new','dynamic','dynamic/new.md','New colour','', '颜色 新的记忆', '', '', '', '', '', "
                "'2026-11-20T10:00:00+08:00','dynamic',9,0,0,0,0)")
        second, _ = self.search('colour')
        self.assertIn('new', {r['id'] for r in second})

    def test_brain_embedding_goes_through_the_budget_lifecycle(self):
        import shutil
        target = self.root / 'peter' / 'brain.db'
        target.parent.mkdir(parents=True)
        shutil.copyfile(self.db, target)

        store = Store(self.root)
        cfg = SimpleNamespace(id='peter', memory={'base_url': 'https://example.invalid', 'model': 'm', 'input_cny_per_million': '1'})
        with patch.object(RecallLifecycle, '_read_opening_rows', return_value=[]):
            fake = RecallLifecycle(cfg, store, Budget(store), SimpleNamespace(db_path=target))
        fake.embedder = lambda: embedding_client(fake.cfg, fake.budget, self.embedder.embed)
        rows = fake.search_candidates('颜色', 5)
        self.assertIn('blue', {row['id'] for row in rows})
        ledger = store.read('costs.jsonl')
        self.assertEqual([row['type'] for row in ledger], ['reserve', 'dispatch', 'settle'])
        self.assertEqual({row['id'] for row in ledger}, {ledger[0]['id']})
        self.assertEqual(Decimal(ledger[-1]['amount']), Decimal(ledger[0]['amount']))
        self.assertEqual(fake.last_recall_debug['retrieval']['backend'], 'brain')

        self.embedder.embed = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            fake.search_candidates('blue', 5)
        interrupted = store.read('costs.jsonl')[len(ledger):]
        self.assertEqual([row['type'] for row in interrupted], ['reserve', 'dispatch', 'settle'])
        self.assertEqual({row['id'] for row in interrupted}, {interrupted[0]['id']})
        self.assertEqual(interrupted[-1]['accounting'], 'embedding-estimate')
        self.assertEqual(Decimal(interrupted[-1]['amount']), Decimal(interrupted[0]['amount']))

    def test_missing_brain_db_returns_empty_and_records_failure(self):
        authority = SimpleNamespace(db_path=self.db)
        with patch.object(RecallLifecycle, '_read_opening_rows', return_value=[]):
            fake = RecallLifecycle(SimpleNamespace(id='peter', memory={}), Store(self.root), None, authority)
        authority.db_path = self.root / 'missing.db'
        self.assertEqual(fake.search_candidates('颜色', 5), [])
        self.assertEqual(fake.last_recall_debug['retrieval'], {'backend': 'brain',
                                                               'failed': 'FileNotFoundError'})
        self.assertEqual(brain_retrieval.load_settings({'backend': 'ombre'})['backend'], 'brain')


if __name__ == '__main__':
    unittest.main()
