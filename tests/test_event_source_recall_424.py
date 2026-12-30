"""A source and its reviewed event are recalled once, without replacing a source's current text.

The owning event can supply its current narrative. A unique imported fragment keeps its own ID and text
and can also show the clearly labelled, visible reviewed event. Competing or archived owners never
lend their narrative to the fragment.
"""
import unittest
from unittest.mock import patch

from test_recall_rotation import RecallMemoryFixture

from veil.brain.storage import brain_events

STORY_V1 = ('The kiln fired twice. The first glaze ran, the second one held. V1STORYMARK and the end.')
STORY_V2 = ('A different telling about the same evening. V2STORYMARK and nothing else.')
FRAGMENT = 'kiln glaze spanish examination fragment alpha beta FRAGMARK'

ROWS = {
    'frag': {'content': FRAGMENT, 'title': 'The first kiln'},
    'V1': {'content': 'kiln glaze spanish examination ' + STORY_V1, 'title': 'V1 event'},
    'V2': {'content': 'kiln glaze spanish examination ' + STORY_V2, 'title': 'V2 event'},
    'other': {'content': 'unrelated grocery list for the week'},
}


class EventSourceRecallTests(RecallMemoryFixture, unittest.TestCase):
    def memory(self, rows=None, events=None, recall=None):
        memory = self.open_memory(dict(rows or ROWS), recall=recall or {
            'cooldown_turns': 0, 'association_enabled': False,
        })

        def seed(db):
            for event in events if events is not None else [self.event('V1', 'frag')]:
                brain_events.upsert_event(db, event, commit=False, ensure=False)

        memory.brain_authority.write_event_rows(seed)
        return memory

    @staticmethod
    def event(event_id, *sources, story=STORY_V1, story_source='final-import'):
        return {'event_id': event_id, 'memory_id': event_id, 'title': 'Fictional event ' + event_id,
                'story': story, 'story_source': story_source,
                'source_memory_ids': list(sources), 'first_at': '2026-11-22T10:00:00+08:00'}

    @staticmethod
    def items(memory):
        return {row['id']: row for row in memory.last_recall_debug['items'] if isinstance(row, dict)}

    def recalled(self, memory, query):
        rows = memory.context(query, include_opening=False)
        return list(memory.last_context_refs), rows[-1]['content']

    # ---- a fragment owned by exactly one event ----
    def test_pinned_owner_keeps_matching_source_even_when_only_its_fragment_matches_search(self):
        memory = self.memory(rows={**ROWS, 'V1': {**ROWS['V1'], 'pinned': True}})
        sent = memory.context('fragment alpha beta', include_opening=True)
        self.assertIn('V1', memory.last_context_refs)
        self.assertIn('frag', memory.last_context_refs)
        self.assertEqual(str(sent).count('FRAGMARK'), 1)
        self.assertEqual(str(sent).count('V1STORYMARK'), 1)

    def test_shared_source_cannot_collapse_two_distinct_reviewed_events(self):
        memory = self.shared()
        refs, text = self.recalled(memory, 'fragment alpha beta kiln glaze')
        self.assertCountEqual(refs, ['frag', 'V1', 'V2'])
        for marker in ('FRAGMARK', 'V1STORYMARK', 'V2STORYMARK'):
            self.assertEqual(text.count(marker), 1)

    def test_long_source_keeps_its_match_and_the_reviewed_outcome(self):
        rows = {'frag': {'title': 'Banned Wednesday', 'vector': [1, 0],
                         'content': 'First note. ' * 76 + '\n\nThe account was banned on Wednesday.\n\n' + 'Noise. ' * 148},
                'V1': {'content': 'The account was suspended.', 'vector': [0, 1]}}
        memory = self.memory(rows, [self.event('V1', 'frag', story='The account was restored.')])
        memory.embedder = lambda: lambda _: [1, 0]
        for query in ('banned restored', 'banned'):
            memory.context(query, include_opening=False, defer=True)
            for space in (3000, 180):
                with self.subTest(query=query, space=space):
                    sent = str(memory.finish_recall(space=space))
                    self.assertIn('The account was banned on Wednesday.', sent)
                    self.assertEqual(sent.count('The account was restored.'), 1)
                    self.assertIn('Related reviewed event [V1]', sent)

    def test_unbroken_source_and_story_both_keep_their_middle_match(self):
        rows = {'frag': {'content': '前' * 1100 + ' banned ' + '后' * 1100, 'vector': [1, 0]},
                'V1': {'content': 'Old account.', 'vector': [0, 1]}}
        story = '前' * 1200 + ' restored ' + '后' * 1200
        memory = self.memory(rows, [self.event('V1', 'frag', story=story)])
        with patch.object(memory, 'search_candidates', return_value=[{'id': 'frag'}]):
            memory.context('banned restored', include_opening=False, defer=True)
        for space in (3000, 180):
            sent = str(memory.finish_recall(space=space))
            self.assertIn('banned', sent)
            self.assertIn('restored', sent)
            self.assertIn('Related reviewed event [V1]', sent)

    def test_search_keeps_distinct_hits_without_repeating_the_same_event(self):
        rows = {'A': {'content': 'First firing. Special kiln.'}, 'frag': {'content': 'Special kiln.'},
                'B': {'content': 'Special kiln. Repair.'}, 'C': {'content': 'Special kiln. Later visit.'}}
        memory = self.memory(rows, [self.event('A', 'frag', story=rows['A']['content'])])
        with patch.object(memory, 'search_candidates', return_value=[{'id': key} for key in rows]):
            refs, text = self.recalled(memory, 'special kiln')
        self.assertEqual(refs, ['A', 'B', 'C'])
        self.assertIn('Later visit.', text)

    def test_matching_source_keeps_its_text_without_repeating_the_event(self):
        memory = self.memory()
        refs, text = self.recalled(memory, 'kiln glaze spanish examination')
        self.assertIn('frag', refs)
        self.assertEqual(text.count('FRAGMARK'), 1)
        self.assertEqual(text.count('V1STORYMARK'), 1)

    def test_a_unique_source_shows_its_current_text_and_reviewed_event_as_distinct_records(self):
        memory = self.memory()
        refs, text = self.recalled(memory, 'fragment alpha beta')
        self.assertEqual(['frag'], refs)
        self.assertIn('The kiln fired twice', text)
        self.assertIn('FRAGMARK', text)
        self.assertIn('Related reviewed event [V1]', text)
        self.assertEqual('V1', self.items(memory)['frag'].get('event'))
        self.assertTrue(self.items(memory)['frag'].get('story'))

    def test_source_own_reason_is_visible_in_automatic_recall(self):
        from veil.brain.memory_native import NativeMemoryTools

        memory = self.memory()
        native = NativeMemoryTools(memory)
        self.assertTrue(native.panel_edit('frag', {'why_remembered': 'xylophone'})[0])
        self.assertIn('Why I remembered: xylophone', native.invoke('recall', {'query': 'xylophone'})[0])
        refs, text = self.recalled(memory, 'xylophone')
        self.assertEqual(['frag'], refs)
        self.assertIn('FRAGMARK', text)
        self.assertIn('Why I remembered: xylophone', text)
        self.assertIn('Related reviewed event [V1]', text)

    def test_a_unique_source_that_stays_reads_its_own_text_when_the_story_is_not_imported(self):
        memory = self.memory(events=[self.event('V1', 'frag', story_source='composed')])
        refs, text = self.recalled(memory, 'fragment alpha beta')
        self.assertEqual(['frag'], refs)
        self.assertIn('FRAGMARK', text)
        self.assertNotIn('The kiln fired twice', text)

    # ---- one old memory claimed by two events ----
    def shared(self, events=None):
        return self.memory(events=events or [self.event('V1', 'frag'), self.event('V2', 'frag', story=STORY_V2)])

    def test_a_shared_source_keeps_its_own_text_instead_of_borrowing_an_event_story(self):
        memory = self.shared()
        refs, text = self.recalled(memory, 'fragment alpha beta')
        self.assertEqual(['frag'], refs)
        self.assertIn('FRAGMARK', text)
        self.assertNotIn('V1STORYMARK', text)
        self.assertNotIn('V2STORYMARK', text)
        self.assertEqual('', self.items(memory)['frag'].get('event'))
        self.assertFalse(self.items(memory)['frag'].get('story'))
        self.assertNotIn('memory_timeline', text.split('FRAGMARK')[0])

    def test_recalling_each_owner_never_crosses_the_other_story(self):
        for owner, other in (('V1', 'V2'), ('V2', 'V1')):
            with self.subTest(owner=owner):
                refs, text = self.recalled(self.shared(), owner + 'STORYMARK')
                self.assertIn(owner, refs)
                self.assertIn(owner + 'STORYMARK', text)
                self.assertNotIn(other + 'STORYMARK', text)

    def test_a_story_event_and_a_storyless_owner_do_not_fold_the_shared_stage(self):
        rows = dict(ROWS)
        rows['B'] = {'content': 'BONLY the stage that has no story yet'}
        memory = self.memory(rows=rows, events=[self.event('A', 'frag'), self.event('B', 'frag', story=None)])
        refs, text = self.recalled(memory, 'BONLY fragment alpha beta')
        self.assertIn('B', refs)
        self.assertIn('BONLY', text)
        self.assertNotIn('V1STORYMARK', text)

    def test_visible_fragment_does_not_reveal_its_archived_owners_story(self):
        rows = dict(ROWS, V1={**ROWS['V1'], 'type': 'archived'})
        memory = self.memory(rows)
        refs, text = self.recalled(memory, 'fragment alpha beta')
        self.assertIn('frag', refs)
        self.assertIn('FRAGMARK', text)
        self.assertNotIn('V1STORYMARK', text)

    # ---- malformed ledger data ----
    def test_malformed_source_lists_are_ignored_row_by_row(self):
        rows = dict(ROWS)
        rows['ok'] = {'content': 'okmark a valid old source'}
        rows['E5'] = {'content': 'the current event owner'}
        events = [
            {'event_id': 'E1', 'memory_id': 'E1', 'story': STORY_V1, 'story_source': 'final-import', 'source_memory_ids': 123},
            {'event_id': 'E2', 'memory_id': 'E2', 'story': STORY_V1, 'story_source': 'final-import', 'source_memory_ids': 'abc'},
            {'event_id': 'E3', 'memory_id': 'E3', 'story': STORY_V1, 'story_source': 'final-import', 'source_memory_ids': {'a': 1}},
            {'event_id': 'E4', 'memory_id': 'E4', 'story': STORY_V1, 'story_source': 'final-import', 'source_memory_ids': None},
            {'event_id': 'E5', 'memory_id': 'E5', 'story': STORY_V1, 'story_source': 'final-import',
             'source_memory_ids': ['ok', '', 7, None, {'x': 1}, ['y']]},
        ]
        memory = self.memory(rows=rows, events=events)
        ledger = memory._brain_read(lambda r: r.recall_ownership({'ok', 'a', 'b'}))
        self.assertEqual('E5', ledger['ok']['event_id'])
        self.assertNotIn('a', ledger)          # a string is not split into characters
        self.assertNotIn('b', ledger)
        refs, text = self.recalled(memory, 'okmark')
        self.assertEqual(['ok'], refs)
        self.assertIn('V1STORYMARK', text)                  # the good row still owns its source
        self.recalled(memory, 'grocery list')               # recall keeps working after the bad rows

    def test_bad_event_payload_does_not_hide_unrelated_cards_or_valid_stories(self):
        import sqlite3
        from contextlib import closing

        from veil.brain.recall.brain_retrieval import BrainIndex

        rows = {'V1': {'content': 'Old account.'}, 'V2': {'content': 'Old valid card.'},
                'other': {'content': 'A separate brass lamp.'}}
        memory = self.memory(rows, [self.event('V1', story='Bad story'),
                                    self.event('V2', story='Fictional cobalt umbrella.')])
        path = memory.brain_authority.db_path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE events SET status='closed', payload_json='not-json' WHERE event_id='V1'")
        hits = BrainIndex(path).search('brass lamp')
        self.assertIn('other', [hit['id'] for hit in hits])
        refs, text = self.recalled(memory, 'brass lamp')
        self.assertIn('other', refs)
        self.assertIn('A separate brass lamp.', text)
        refs, text = self.recalled(memory, 'cobalt umbrella')
        self.assertIn('V2', refs)
        self.assertIn('Fictional cobalt umbrella.', text)
        self.assertNotIn('Bad story', text)

    # ---- transient disk failure ----
    def test_a_transient_ledger_read_failure_is_retried_next_turn(self):
        memory = self.memory()
        import sqlite3

        from veil.brain.storage.brain_read import BrainRead
        with patch.object(BrainRead, 'recall_ownership', side_effect=sqlite3.OperationalError('cannot read')):
            refs, text = self.recalled(memory, 'fragment alpha beta')
        self.assertEqual(['frag'], refs)  # Optional event lookup did not hide the verified card.
        self.assertIn('FRAGMARK', text)
        self.assertNotIn('V1STORYMARK', text)
        refs, text = self.recalled(memory, 'fragment alpha beta')
        self.assertIn('FRAGMARK', text)
        self.assertIn('The kiln fired twice', text)

    # ---- no ledger at all ----
    def test_without_an_event_ledger_nothing_changes(self):
        memory = self.memory(events=[])
        refs, text = self.recalled(memory, 'fragment alpha beta')
        self.assertEqual(['frag'], refs)
        self.assertIn('FRAGMARK', text)
        self.assertFalse(self.items(memory)['frag'].get('event'))


if __name__ == '__main__':
    unittest.main()
