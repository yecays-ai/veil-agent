"""Ticket 353: automatic recall cooldown, same-event dedup, excerpts, rotation and random recall.

Deterministic: a fake Ombre backend over fictional memories, a seeded random source, no network.
"""
import array
import json
import random
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from veil.brain.memory_agent import SEARCH_SPARE_HITS, Memory, vault_path
from veil.brain.memory_sidecar import Sidecar
from veil.brain.recall.recall_rotation import (Cooldown, directory_line, excerpt, experience_chain,
                             front_matter, rotate, settings)
from veil.core.veil_agent import Budget, Character, Store, memory_ref_fields


class FictionalOmbre:
    """Search returns the rows whose words overlap the query, best first, like Ombre's id block."""

    def __init__(self, vault, rows, drift=()):
        self.vault, self.rows, self.drift, self.calls = vault, rows, list(drift), []
        vault.mkdir(parents=True, exist_ok=True)
        for key, row in rows.items():
            links = ''.join(f'- target_bucket_id: {target}\n  type: {kind}\n  status: active\n'
                            for target, kind in row.get('links', ()))
            (vault / f'{key}.md').write_text(
                f'---\nid: {key}\ntitle: {row.get("title", "Fictional " + key)}\n'
                f"created: '{row.get('created', '2026-10-20T10:00:00')}'\n"
                f'importance: {row.get("importance", 5)}\n'
                + (f'relation_links:\n{links}' if links else '')
                + f'type: {row.get("type", "dynamic")}\n---\n{row["content"]}', encoding='utf-8')
        self.seed_brain(vault.parent.parent / 'brain.db', rows)

    @staticmethod
    def seed_brain(db_path, rows, vectors=None):
        from veil.brain.storage import brain_events, brain_writer, veil_brain
        conn = sqlite3.connect(str(db_path))
        try:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone():
                conn.executescript(veil_brain.SCHEMA)
            brain_writer.ensure_schema(conn)
            brain_events.ensure_schema(conn)
            for key, row in rows.items():
                title = row.get('title', 'Fictional ' + key)
                body = row['content']
                mtype = row.get('type', 'dynamic')
                bucket = 'archive' if mtype == 'archived' else 'dynamic'
                links_yaml = ''.join(
                    f'- target_bucket_id: {target}\n  type: {kind}\n  status: active\n'
                    for target, kind in row.get('links', ()))
                fm_json = json.dumps({'relation_links': [
                    {'target_bucket_id': target, 'type': kind, 'status': 'active'}
                    for target, kind in row.get('links', ())]}) if row.get('links') else '{}'
                raw = (f'---\nid: {key}\ntitle: {title}\n'
                       + (f'relation_links:\n{links_yaml}' if links_yaml else '')
                       + f'type: {mtype}\n---\n{body}')
                conn.execute(
                    'INSERT OR REPLACE INTO memories(id,bucket,file_rel,title,name,body,body_sha256,'
                    'raw_markdown,raw_sha256,frontmatter_raw,frontmatter_json,created,importance,'
                    'type,is_hidden,is_tombstone,is_deleted,extra_json) '
                    'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (key, bucket, f'{bucket}/{key}.md', title, title, body, veil_brain.sha256_text(body),
                     raw, veil_brain.sha256_text(raw), '', fm_json, row.get('created', '2026-10-20T10:00:00'),
                     row.get('importance', 5), mtype, 0, int(bool(row.get('tombstone'))),
                     int(bool(row.get('deleted'))), '{}'))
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
                        (key, len(vector), blob, veil_brain.sha256_bytes(blob), 'x'))
            conn.commit()
        finally:
            conn.close()

    def render(self, keys):
        return '\n'.join(f'[bucket_id:{key}]\n{self.rows[key]["content"]}' for key in keys)

    def call(self, name, args):
        self.calls.append((name, args))
        if name == 'breath':
            return self.render(sorted(self.rows, key=lambda k: -self.rows[k].get('importance', 5)))
        if name == 'feel':
            return ''
        if name == 'breath_search':
            words = set(args['query'].lower().split())
            scored = sorted(((len(words & set(row['content'].lower().split())), key)
                             for key, row in self.rows.items()), key=lambda item: (-item[0], item[1]))
            hits = [key for score, key in scored if score][:args.get('max_results') or 3]
            text = self.render(hits)
            drift = [key for key in self.drift if key not in hits]
            if len(hits) < 3 and drift:
                text += ('\n=== 忽然想起来（非检索命中） ===\n' + '\n---\n'.join(
                    f'[联想浮现·非检索命中] [bucket_id:{key}]\n{self.rows[key]["content"]}' for key in drift))
            return text + '\n=== ombre:result-ids ===\n```json\n' + json.dumps({'bucket_ids': hits}) + '\n```'
        raise AssertionError(name)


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


class RecallRotationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'data')

    def memory(self, rows=ROWS, drift=(), recall=None, vectors=None):
        vault = vault_path(self.store.root, 'fake')
        self.backend = FictionalOmbre(vault / 'dynamic', rows, drift)
        if vectors:
            FictionalOmbre.seed_brain(vault.parent / 'brain.db', {}, vectors)
        provider = {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': Decimal(2),
                    'output_cny_per_million': Decimal(8), 'cached_input_cny_per_million': Decimal(1)}
        memory_cfg = {'model': 'fake-embedding', 'input_cny_per_million': '0', 'mode': 'native',
                      'base_url': 'https://example.invalid/v1',
                      'retrieval': {'backend': 'ombre'},
                      'brain': {'write_authority': True, 'shadow': False}}
        if recall is not None:
            memory_cfg['recall'] = recall
        cfg = Character('fake', 'Example', 'fictional persona', 20, 1024, provider, 'fake', memory_cfg)
        memory = Memory(cfg, self.store, Budget(self.store), Mock(), self.backend)
        memory.rng = random.Random(7)
        self.addCleanup(memory.__exit__, None, None, None)
        return memory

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

    def test_with_fewer_than_three_visible_hits_nothing_is_padded(self):
        rows = {'gone': {'content': 'alpha beta gamma', 'type': 'archived'},
                'gone2': {'content': 'alpha beta', 'type': 'archived'},
                'a1': {'content': 'alpha'},
                **{f'other{i}': {'content': f'unrelated words only {i}'} for i in range(4)}}
        memory = self.memory(rows, recall={'cooldown_turns': 0, 'association_enabled': False})
        _, refs = self.recall(memory, 'alpha beta gamma')
        self.assertEqual(['a1'], refs)

    def test_a_search_that_only_finds_archived_memories_recalls_nothing(self):
        rows = {'gone': {'content': 'alpha beta gamma', 'type': 'archived'}, 'other': {'content': 'unrelated words only'}}
        memory = self.memory(rows, recall={'cooldown_turns': 0, 'association_enabled': False})
        _, refs = self.recall(memory, 'alpha beta gamma')
        self.assertEqual([], refs)

    def test_no_relevant_memory_returns_none(self):
        memory = self.memory(recall={'association_enabled': False})
        text, refs = self.recall(memory, 'quantum spreadsheets')
        self.assertEqual(refs, [])
        self.assertIn('No memories were recalled for this turn', text)

    def test_rollback_restores_the_earlier_mark_not_nothing(self):
        memory = self.memory(recall={'cooldown_turns': 1, 'association_enabled': False})
        self.recall(memory, 'cooking dumplings')
        first = dict(memory.rotation.last)
        self.recall(memory, 'remember cooking dumplings')  # she asks: shown again, mark moves forward
        memory.rollback_recall()
        self.assertEqual(memory.rotation.last, first)

    def test_same_event_by_link_shows_only_one(self):
        memory = self.memory(recall={'association_enabled': False})
        refs = self.recall(memory, 'garden roses')[1]
        self.assertEqual(refs, ['garden'])
        self.assertEqual(memory.last_recall_skipped['same_event'], 1)

    def test_same_event_by_stored_vector_similarity(self):
        rows = {'a': {'content': 'picnic by the river'}, 'b': {'content': 'picnic by the river again'},
                'c': {'content': 'picnic in the rain'}}
        memory = self.memory(rows, recall={'association_enabled': False},
                             vectors={'a': [1, 0, 0], 'b': [0.99, 0.05, 0], 'c': [0, 1, 0]})
        self.assertEqual(self.recall(memory, 'picnic river')[1], ['a', 'c'])

    def test_dedup_can_be_turned_off(self):
        memory = self.memory(recall={'dedup': False, 'association_enabled': False})
        self.assertEqual(self.recall(memory, 'garden roses')[1], ['garden', 'garden_again'])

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
        self.assertIn('memory_read with memory_id "long"', cut)
        self.assertLess(len(cut), len(ROWS['long']['content']) + 300)
        stored = (vault_path(self.store.root, 'fake') / 'dynamic' / 'long.md').read_text(encoding='utf-8')
        self.assertIn(ROWS['long']['content'], stored)  # the memory itself is untouched

    def test_association_pool_requires_the_model_judge(self):
        rows = dict(ROWS)
        rows['old'] = {'content': 'old fictional memory about a lost umbrella', 'importance': 9}
        memory = self.memory(rows, drift=['old'],
                             recall={'association_enabled': True, 'cooldown_turns': 0})
        self.assertEqual(self.recall(memory, 'movie night')[1], ['movie'])

    def test_autonomous_wakes_no_longer_cap_at_three(self):
        """Ticket 419: a wake sees every candidate the pool offers, ordered by rotation, not the first three."""
        rows = {f'm{i}': {'content': f'wake note {i}'} for i in range(6)}
        memory = self.memory(rows, recall={'cooldown_turns': 0, 'association_enabled': False})
        seen = [tuple(self.recall(memory, 'wake note', rotate=True)[1]) for _ in range(4)]
        self.assertTrue(all(set(item) == set(rows) for item in seen))
        self.assertTrue(all(kind == 'rotation' for kind in memory.last_context_kinds.values()))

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

    def test_all_off_restores_todays_selection(self):
        memory = self.memory(recall={'enabled': False}, drift=['old'])
        for _ in range(3):
            self.assertEqual(self.recall(memory, 'garden roses')[1], ['garden', 'garden_again'])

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

    def test_the_stage_dedup_blocks_still_shows_up_in_the_directory(self):
        memory = self.story(recall={'association_enabled': False})
        text, refs = self.recall(memory, 'tiles domino letter fell')
        self.assertEqual(len(refs), 2)                          # ticket 369: both stages that were hits come
        self.assertEqual(memory.last_recall_skipped['same_event'], 0)
        self.assertIn('The letter', text)
        self.assertIn('Domino night', text)

    def test_one_experience_can_supply_all_its_hit_stages(self):
        """Ticket 419: linked stages are not repeats; the budget, not a stage-slot count, decides how many fit."""
        memory = self.story(recall={'association_enabled': False})
        text, refs = self.recall(memory, 'tiles domino letter fell')
        self.assertEqual(len(refs), 2)
        self.assertEqual(memory.last_recall_skipped['stage_cap'], 0)
        self.assertIn('Domino night', text)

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
        self.assertEqual(memory.last_recall_skipped['stage_cap'], 0)
        self.assertEqual(memory.last_recall_skipped['same_event'], 0)

    def test_ombre_event_links_make_a_directory_too_and_a_lone_memory_gets_none(self):
        memory = self.memory(recall={'association_enabled': False})
        text, refs = self.recall(memory, 'garden roses planted spring')
        self.assertEqual(refs, ['garden'])
        self.assertIn('(this one)', text)
        self.assertNotIn('one stage of a longer experience', self.recall(self.story(recall={'association_enabled': False}),
                                                                          'teapots lone')[0])

    def test_experience_stages_gives_the_other_stages_both_ways_and_skips_deleted_ones(self):
        """Ticket 368: the tidying asks for the same chain the recall directory uses."""
        memory = self.story(recall={'association_enabled': False})
        self.assertEqual(sorted(memory.experience_stages('story_a')), ['story_b', 'story_c'])
        self.assertEqual(sorted(memory.experience_stages('story_c')), ['story_a', 'story_b'])
        memory.state['entries']['story_b'] = {'title': 'The letter', 'time': 'x', 'deleted': True, 'text': ''}
        self.assertNotIn('story_b', memory.experience_stages('story_a'))
        self.assertEqual(memory.experience_stages('nobody'), [])

    def test_recently_created_finds_memories_by_their_creation_time_newest_first(self):
        """Ticket 368: the tidying finds what Peter saved lately even where the sidecar has no note of it."""
        from datetime import datetime, timezone
        memory = self.story(recall={'association_enabled': False})
        found = memory.recently_created(datetime(2026, 10, 27, tzinfo=timezone.utc))
        self.assertEqual(found, ['story_c', 'story_b'])           # 10-31 then 10-28; 10-25 is before the cut
        self.assertEqual(memory.recently_created(datetime(2027, 1, 1, tzinfo=timezone.utc)), [])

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
        memory.state['entries']['story_b'] = {'title': 'The letter', 'time': 'x', 'deleted': True, 'text': ''}
        text, _ = self.recall(memory, 'domino stacked')
        self.assertNotIn('The letter', text)
        self.assertIn('Waking up to the spiral', text)     # the other stage is still there

    def test_the_directory_can_be_turned_off(self):
        memory = self.story(recall={'association_enabled': False, 'directory': False})
        text, refs = self.recall(memory, 'domino stacked')
        self.assertEqual(refs, ['story_a'])
        self.assertNotIn('one stage of a longer experience', text)
        self.assertFalse(settings({'recall': {'enabled': False}})['directory'])

    def test_a_damaged_sidecar_only_means_no_directory(self):
        memory = self.story(recall={'association_enabled': False})
        from veil.brain.memory_sidecar import Sidecar
        orig_all = Sidecar.all
        Sidecar.all = lambda *_a, **_kw: (_ for _ in ()).throw(ValueError('damaged sidecar'))
        try:
            text, refs = self.recall(memory, 'domino stacked')
        finally:
            Sidecar.all = orig_all
        self.assertEqual(refs, ['story_a'])
        self.assertNotIn('one stage of a longer experience', text)


class HelperTests(unittest.TestCase):
    def test_experience_chain_and_directory_line(self):
        graph = {'a': {'b'}, 'b': {'a', 'c'}, 'c': {'b'}, 'x': set()}
        self.assertEqual(experience_chain('a', lambda key: graph.get(key, set())), ['a', 'b', 'c'])
        self.assertEqual(experience_chain('a', lambda key: graph.get(key, set()), limit=2), ['a', 'b'])
        self.assertEqual(experience_chain('x', lambda key: graph.get(key, set())), ['x'])
        entries = [(str(i), f'2026-10-{10 + i}', f't{i}') for i in range(9)]
        line = directory_line('4', entries, 4)
        self.assertIn('…10-12 t2 [2] → 10-13 t3 [3] → 10-14 t4 (this one) → 10-15 t5 [5] → …', line)
        self.assertEqual(directory_line('4', entries[:1], 4), '')
        self.assertIn('2025-12-30 old [o]', directory_line('n', [('o', '2025-12-30', 'old'), ('n', '2026-01-02', 'new')], 6))

    def test_stages_of_one_day_keep_the_order_they_happened_in(self):
        # Ids are random, so before whole timestamps were passed in, three stages written on one day came out shuffled.
        entries = [('zzz', '2026-11-04T08:20:58+08:00', 'late'), ('aaa', '2026-11-04T06:02:20+08:00', 'early'),
                   ('mmm', '2026-11-04T07:57:10+08:00', 'middle')]
        line = directory_line('mmm', entries, 6)
        self.assertLess(line.index('early'), line.index('middle'))
        self.assertLess(line.index('middle'), line.index('late'))
        self.assertIn('11-04 middle (this one)', line)

    def test_directory_still_copes_with_bare_dates_and_odd_values(self):
        line = directory_line('b', [('a', '2026-11-04', 'a'), ('b', 'not a date', 'b'), ('c', '', 'c')], 6)
        self.assertIn('b (this one)', line)

    def test_settings_defaults_and_bad_values(self):
        self.assertNotIn('cooldown_turns', settings({}))
        self.assertNotIn('random_chance', settings({'recall': {'random_chance': 0.5}}))
        self.assertNotIn('stage_slots', settings({'recall': {'stage_slots': 2}}))

    def test_front_matter_reads_links_and_importance(self):
        raw = ('---\nid: x\nimportance: 7\nrelation_links:\n- target_bucket_id: y\n  type: same_event\n'
               '  status: active\n- target_bucket_id: z\n  type: related_to\n  status: detached\ntags:\n- a\n---\nbody')
        meta = front_matter(raw)
        self.assertEqual(meta['importance'], 7)
        self.assertEqual(meta['links'], [('y', 'same_event')])

    def test_rotate_and_excerpt(self):
        metas = {'a': {'importance': 5}, 'b': {'importance': 5}, 'c': {'importance': 9}}
        order = rotate([('a', ''), ('b', ''), ('c', '')], metas, {'a': 3})
        self.assertEqual([key for key, _ in order], ['c', 'b', 'a'])
        self.assertEqual(excerpt('k', '[bucket_id:k]\nshort', {}, 600), '[bucket_id:k]\nshort')

    def test_cooldown_ignores_damaged_state(self):
        state = Cooldown({'turn': 'x', 'last': {'a': 99, 'b': 'y'}})
        self.assertEqual(state.snapshot(), {'turn': 0, 'last': {}})

    def test_reply_row_carries_kinds_only_for_its_refs(self):
        chat = Mock(turn_memory_refs=['a'], turn_memory_kinds={'a': 'random', 'b': 'search'})
        self.assertEqual(memory_ref_fields(chat), {'memory_refs': ['a'], 'memory_ref_kinds': {'a': 'random'}})


if __name__ == '__main__':
    unittest.main()
