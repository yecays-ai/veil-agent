"""Ticket 353: automatic recall cooldown, same-event dedup, excerpts and rotation.

Deterministic: real BrainAuthority over fictional SQLite memories, a seeded random source, no network.
"""
import array
from contextlib import closing
import json
import random
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from veil.brain.memory_agent import Memory
from veil.brain.storage.brain_authority import Sidecar
from veil.brain.recall.recall_rotation import (Cooldown, directory_line,
                             rotate, settings)
from veil.core.veil_agent import Budget, Character, Store


def seed_brain_rows(db_path, rows, vectors=None):
    """Populate a Brain SQLite database with fictional test memories and optional vectors."""
    from veil.brain.storage import brain_events, brain_writer, veil_brain
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path, timeout=30)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone():
            conn.executescript(veil_brain.SCHEMA)
        brain_writer.ensure_schema(conn)
        brain_events.ensure_schema(conn)
        for key, row in rows.items():
            title = row.get('title', 'Fictional ' + key)
            body = row['content']
            mtype = row.get('type', 'dynamic')
            bucket = row.get('bucket', 'archive' if mtype == 'archived' else 'dynamic')
            links_yaml = ''.join(
                f'- target_bucket_id: {target}\n  type: {kind}\n  status: active\n'
                for target, kind in row.get('links', ()))
            fm_json = json.dumps({'relation_links': [
                {'target_bucket_id': target, 'type': kind, 'status': 'active'}
                for target, kind in row.get('links', ())]}) if row.get('links') else '{}'
            raw = row.get('raw') or (f'---\nid: {key}\ntitle: {title}\n'
                   + (f'relation_links:\n{links_yaml}' if links_yaml else '')
                   + f'type: {mtype}\n---\n{body}')
            conn.execute(
                'INSERT OR REPLACE INTO memories(id,bucket,file_rel,title,name,body,body_sha256,'
                'raw_markdown,raw_sha256,frontmatter_raw,frontmatter_json,created,importance,'
                'type,is_hidden,is_tombstone,is_deleted,extra_json,pinned,why_remembered,dont_surface) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (key, bucket, f'{bucket}/{key}.md', title, title, body, brain_writer._sha(body),
                 raw, brain_writer._sha(raw), '', fm_json, row.get('created', '2026-10-20T10:00:00'),
                 row.get('importance', 5), mtype, 0, int(bool(row.get('tombstone'))),
                 int(bool(row.get('deleted'))), '{}', bool(row.get('pinned')),
                 row.get('why_remembered', ''), bool(row.get('dont_surface'))))
            if (vector := row.get('vector')) is not None:
                brain_writer._store_vector(conn, key, brain_writer._sha(body), vector)
            for ord_num, (target, kind) in enumerate(row.get('links', ())):
                conn.execute(
                    'INSERT OR REPLACE INTO relations(memory_id,ord,target_id,type,status) '
                    'VALUES(?,?,?,?,?)', (key, ord_num, target, kind, 'active'))
        if vectors:
            for key, vector in vectors.items():
                blob = array.array('f', vector).tobytes()
                conn.execute(
                    'INSERT OR REPLACE INTO vectors(memory_id,dim,vector,vector_sha256,updated_at) '
                    'VALUES(?,?,?,?,?)',
                    (key, len(vector), blob, brain_writer._sha(blob), 'x'))
        brain_writer.refresh_digest(conn)


ROWS = {
    'garden': {'content': 'garden roses planted together in spring', 'importance': 8},
    'garden_again': {'content': 'garden roses watered the next morning',
                     'links': [('garden', 'same_event')], 'importance': 8},
    'train': {'content': 'train trip to the coast with a broken window'},
    'cooking': {'content': 'cooking dumplings failed then laughed'},
    'movie': {'content': 'movie night fell asleep halfway'},
    'long': {'content': 'letter ' + 'a quiet long fictional paragraph about the lake. ' * 60, 'title': 'Lake letter',
             'created': '2026-10-21T08:00:00'},
    'old': {'content': 'old fictional memory about a lost umbrella'},
}


class RecallMemoryFixture:
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / 'data')

    def open_memory(self, rows, *, recall=None, vectors=None):
        seed_brain_rows(self.store.root / 'fake' / 'brain.db', rows, vectors)
        provider = {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': Decimal(2),
                    'output_cny_per_million': Decimal(8), 'cached_input_cny_per_million': Decimal(1)}
        memory_cfg = {'model': 'fake-embedding', 'input_cny_per_million': '0', 'mode': 'native',
                      'base_url': 'https://example.invalid/v1'}
        if recall is not None:
            memory_cfg['recall'] = recall
        cfg = Character('fake', 'Example', 'fictional persona', 20, 1024, provider, 'fake', memory_cfg)
        memory = Memory(cfg, self.store, Budget(self.store), Mock())
        memory.embedder = lambda: None
        memory.rng = random.Random(7)
        self.addCleanup(memory.__exit__, None, None, None)
        return memory


class RecallRotationTests(RecallMemoryFixture, unittest.TestCase):
    def memory(self, rows=ROWS, **options):
        return self.open_memory(rows, **options)


    def test_judge_receives_the_recent_exchange_and_bound_candidate_pool_once(self):
        from types import SimpleNamespace

        memory = self.memory(recall={'association_enabled': False})
        recent = [{'role': 'user', 'content': 'we are talking about roses'}]
        vector = [0.4, 0.6]
        calls = []

        def choose(query, pool, **options):
            calls.append((query, pool, options))
            return [key for key in pool if key == 'garden']

        memory.judge = SimpleNamespace(active=lambda: True, prepare=lambda *a, **kw: vector, choose=choose,
                                       vector_candidates=Mock(return_value=[]),
                                       close=Mock(), settings={'ombre_candidates': 10, 'timeout_seconds': 1},
                                       last_choice={'status': 'chosen', 'picked': ['garden'], 'embedding_wait_ms': 30})
        result = memory.context('roses', recent=recent, include_opening=False)
        (query, pool, options), = calls
        self.assertEqual(query, 'roses')
        self.assertIs(memory.judge.vector_candidates.call_args.args[0], vector)
        self.assertEqual(memory.last_recall_debug['judge']['hybrid_limit'], 10)
        self.assertNotIn('hybrid_limit', memory.judge.last_choice)
        self.assertEqual(options, dict(wake=False, recent=recent, associate=False))
        self.assertIn('garden', pool)
        self.assertIn('garden roses planted together in spring', str(result))
        self.assertFalse(memory.last_recall_debug['failure'])
        self.assertEqual(memory.last_recall_debug['retrieval']['embedding_wait_ms'], 30)
        self.assertTrue(any('[bucket_id:garden]' in msg['content'] for msg in result))

    @staticmethod
    def recall(memory, query, **kwargs):
        rows = memory.context(query, include_opening=False, **kwargs)
        return rows[-1]['content'], list(memory.last_context_refs)

    def test_an_archived_hit_does_not_take_a_visible_slot(self):
        """Ticket 381: archived memories must be dropped before the visible hits are chosen.
        Ticket 419: there is no three-slot cap any more, so every visible hit is a candidate."""
        rows = {'gone': {'content': 'alpha beta gamma delta epsilon', 'type': 'archived'},
                'a1': {'content': 'alpha beta gamma delta'}, 'a2': {'content': 'alpha beta gamma'},
                'a3': {'content': 'alpha beta'}, 'a4': {'content': 'alpha'},
                **{f'bg{i}': {'content': f'unrelated background topic {i}'} for i in range(6)}}
        memory = self.memory(rows, recall={'cooldown_turns': 0, 'association_enabled': False})
        _, refs = self.recall(memory, 'alpha beta gamma delta epsilon')
        self.assertEqual(['a1', 'a2', 'a3', 'a4'], refs)

    def test_same_event_by_stored_vector_similarity(self):
        rows = {'a': {'content': 'picnic by the river'}, 'b': {'content': 'picnic by the river again'},
                'c': {'content': 'picnic in the rain'}}
        memory = self.memory(rows, recall={'association_enabled': False},
                             vectors={'a': [1, 0, 0], 'b': [0.99, 0.05, 0], 'c': [0, 1, 0]})
        self.assertEqual(self.recall(memory, 'picnic river')[1], ['a', 'c'])
        for wake in (False, True):
            with self.subTest(wake=wake):
                messages = memory.context('picnic river', include_opening=True, wake=wake)
                self.assertEqual(memory.last_context_refs, ['a', 'c'])
                self.assertNotIn('picnic by the river again', str(messages))

    def test_long_memory_is_sent_whole_by_default_and_only_a_legacy_limit_cuts(self):
        """Ticket 419: the 600-character opening cut is gone; a memory is read by the request budget, not a
        per-memory character cap. An old config that still sets excerpt_chars keeps cutting, but on a boundary."""
        memory = self.memory(recall={'association_enabled': False})
        text, refs = self.recall(memory, 'lake letter')
        self.assertEqual(refs, ['long'])
        self.assertIn(ROWS['long']['content'], text)           # the whole body, not its opening
        self.assertNotIn('only its beginning is shown', text)
        limit = len(ROWS['long']['content']) // 2
        legacy = self.memory(recall={'association_enabled': False, 'cooldown_turns': 0, 'excerpt_chars': limit})
        cut, refs = self.recall(legacy, 'lake letter')
        self.assertEqual(refs, ['long'])
        self.assertIn('read_memory with memory_id "long"', cut)
        self.assertLess(len(cut), len(ROWS['long']['content']) + 300)
        stored = legacy.content_for('long')
        self.assertIn(ROWS['long']['content'], stored)  # the memory itself is untouched

    def test_opening_keeps_higher_importance_first_and_shows_all_equal_ones(self):
        """Ticket 419: the opening group is budgeted, not capped at three."""
        rows = {'top': {'content': 'top', 'importance': 9},
                **{f'e{i}': {'content': f'equal {i}', 'importance': 5} for i in range(4)}}
        memory = self.memory(rows, recall={'association_enabled': False})
        first = memory.context('nothing', include_opening=True)
        first_refs = list(memory.last_context_refs)
        memory.refresh_opening()
        memory.context('nothing', include_opening=True)
        second_refs = list(memory.last_context_refs)
        self.assertEqual(first_refs[0], 'top')
        self.assertEqual(second_refs[0], 'top')
        self.assertEqual(set(first_refs[1:]), {f'e{i}' for i in range(4)})
        self.assertEqual(set(second_refs[1:]), {f'e{i}' for i in range(4)})
        self.assertIn('Opening memories', first[0]['content'])

    STORY = {
        'story_a': {'content': 'domino night we stacked tiles until dawn', 'title': 'Domino night',
                    'created': '2026-10-25T21:00:00'},
        'story_b': {'content': 'tiles fell so she wrote me a letter about it', 'title': 'The letter',
                    'created': '2026-10-28T09:00:00'},
        'story_c': {'content': 'she woke up and found the finished spiral', 'title': 'Waking up to the spiral',
                    'created': '2026-10-31T08:00:00'},
        'lonely': {'content': 'a lone fictional memory about teapots', 'title': 'Teapots'},
    }

    def story(self, **kwargs):
        memory = self.memory(rows=self.STORY, **kwargs)
        sidecar = Sidecar(memory.store, 'fake', memory.budget.clock)
        sidecar.link('story_b', 'story_a')
        sidecar.link('story_c', 'story_b')
        return memory

    def test_a_stage_of_a_longer_experience_comes_with_the_others_dates_and_titles(self):
        """Ticket 365: Peter's own link_to chain (sidecar) is listed, oldest first, with this stage marked."""
        memory = self.story(recall={'association_enabled': False})
        text, refs = self.recall(memory, 'domino stacked')
        self.assertEqual(refs, ['story_a'])
        self.assertIn('10-25 Domino night (this one) → 10-28 The letter [story_b] → '
                      '10-31 Waking up to the spiral [story_c]', text)
        self.assertNotIn('so she wrote me a letter', text)      # titles and dates only, not the other stages' text

    def test_stages_written_on_one_day_are_listed_in_the_order_they_happened(self):
        """Ids are random, so the directory used to put one day's stages in id order once created was cut to the date."""
        rows = {
            'zz_first': {'content': 'we started the paper crane on a rainy morning', 'title': 'Crane begins',
                         'created': '2026-11-04T06:02:20+08:00'},
            'mm_second': {'content': 'the crane wing tore so we taped it', 'title': 'Crane wing tears',
                          'created': '2026-11-04T07:57:10+08:00'},
            'aa_third': {'content': 'the crane finally stood on the shelf', 'title': 'Crane stands',
                         'created': '2026-11-04T08:20:58+08:00'},
        }
        memory = self.memory(rows=rows, recall={'association_enabled': False})
        sidecar = Sidecar(memory.store, 'fake', memory.budget.clock)
        sidecar.link('mm_second', 'zz_first')
        sidecar.link('aa_third', 'mm_second')
        text, refs = self.recall(memory, 'crane rainy morning started')
        self.assertEqual(refs[0], 'zz_first')                   # ticket 369: other stages that are hits may join
        self.assertEqual(len(refs), 3)                          # ticket 419: no stage-count cap
        self.assertIn('Crane begins (this one) → 11-04 Crane wing tears [mm_second] → 11-04 Crane stands [aa_third]', text)

    def test_continuation_chain_keeps_every_hit_stage(self):
        """Ticket 369 review: A <- B <- C joined only by Ombre continuation links is one experience of three
        stages; ticket 419 keeps all three when they are all hits."""
        rows = {
            'ca': {'content': 'kite flying first attempt windy hill', 'title': 'Kite one', 'created': '2026-11-01T08:00:00'},
            'cb': {'content': 'kite flying second attempt string snapped', 'title': 'Kite two',
                   'created': '2026-11-02T08:00:00', 'links': [('ca', 'continuation_of')]},
            'cc': {'content': 'kite flying third attempt finally soared', 'title': 'Kite three',
                   'created': '2026-11-03T08:00:00', 'links': [('cb', 'continuation_of')]},
        }
        memory = self.memory(rows=rows, recall={'association_enabled': False})
        text, refs = self.recall(memory, 'kite flying attempt')
        self.assertEqual(len(refs), 3)

    def test_experience_stages_gives_the_other_stages_both_ways_and_skips_deleted_ones(self):
        """Ticket 368: the tidying asks for the same chain the recall directory uses."""
        memory = self.story(recall={'association_enabled': False})
        def stages(key):
            rows = memory.experience_candidates([key], events=False).get(key, {}).get('stages', [])
            return sorted(row['id'] for row in rows)

        self.assertEqual(stages('story_a'), ['story_b', 'story_c'])
        self.assertEqual(stages('story_c'), ['story_a', 'story_b'])
        memory._mark_delete_retry('story_b')
        self.assertNotIn('story_b', stages('story_a'))
        self.assertEqual(stages('nobody'), [])

    def test_experience_candidates_use_one_snapshot_and_skip_a_locked_candidate(self):
        from unittest.mock import patch
        from veil.brain.storage import brain_read
        from veil.brain.storage.brain_authority import Sidecar

        memory = self.story(recall={'association_enabled': False})
        Sidecar(memory.store, memory.cfg.id, memory.budget.clock).set_locked('story_b', True)
        with patch.object(brain_read, 'connect_readonly', wraps=brain_read.connect_readonly) as connect:
            offers = memory.experience_candidates(['story_a', 'story_b', 'story_c'], events=False)
        self.assertEqual(connect.call_count, 1)
        self.assertEqual(set(offers), {'story_a', 'story_c'})
        self.assertEqual({stage['id'] for stage in offers['story_a']['stages']}, {'story_b', 'story_c'})

    def test_archived_or_missing_stages_are_not_listed(self):
        memory = self.story(recall={'association_enabled': False})
        conn = sqlite3.connect(str(memory.brain_authority.db_path))
        try:
            conn.execute("UPDATE memories SET type='archived', bucket='archive' WHERE id='story_b'")
            conn.execute("DELETE FROM memories WHERE id='story_c'")
            conn.commit()
        finally:
            conn.close()
        text, _ = self.recall(memory, 'domino stacked')
        self.assertNotIn('The letter', text)
        self.assertNotIn('spiral', text)
        self.assertNotIn('one stage of a longer experience', text)   # nothing left to list

    def test_a_stage_deleted_on_the_memory_page_is_not_listed(self):
        memory = self.story(recall={'association_enabled': False})
        memory._mark_delete_retry('story_b')
        text, _ = self.recall(memory, 'domino stacked')
        self.assertNotIn('The letter', text)
        self.assertIn('Waking up to the spiral', text)     # the other stage is still there

    def test_the_directory_can_be_turned_off(self):
        memory = self.story(recall={'association_enabled': False, 'directory': False})
        text, refs = self.recall(memory, 'domino stacked')
        self.assertEqual(refs, ['story_a'])
        self.assertNotIn('one stage of a longer experience', text)
        self.assertFalse(settings({'recall': {'enabled': False}})['directory'])

class HelperTests(unittest.TestCase):
    def test_directory_line(self):
        entries = [(str(i), f'2026-10-{10 + i}', f't{i}') for i in range(9)]
        line = directory_line('4', entries, 4)
        self.assertIn('…10-12 t2 [2] → 10-13 t3 [3] → 10-14 t4 (this one) → 10-15 t5 [5] → …', line)
        self.assertEqual(directory_line('4', entries[:1], 4), '')
        self.assertIn('2025-12-30 old [o]', directory_line('n', [('o', '2025-12-30', 'old'), ('n', '2026-01-02', 'new')], 6))

    def test_rotate(self):
        metas = {'a': {'importance': 5}, 'b': {'importance': 5}, 'c': {'importance': 9}}
        order = rotate(['a', 'b', 'c'], metas, {'a': 3})
        self.assertEqual(order, ['c', 'b', 'a'])

    def test_cooldown_ignores_damaged_state(self):
        state = Cooldown({'turn': 'x', 'last': {'a': 99, 'b': 'y'}})
        self.assertEqual(state.snapshot(), {'turn': 0, 'last': {}})

if __name__ == '__main__':
    unittest.main()
