import json
import random
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from veil.autonomy.thoughts import ThoughtIndex, split_note, THOUGHT_TOOL


class Clock:
    def __init__(self):
        self.value = datetime(2026, 10, 29, 9, 0, tzinfo=timezone(timedelta(hours=8)))

    def __call__(self):
        return self.value

    def advance(self, **kwargs):
        self.value += timedelta(**kwargs)


class ThoughtIndexTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.clock = Clock()
        self.index = ThoughtIndex(SimpleNamespace(root=Path(self.temp.name)), 'peter',
                                  clock=self.clock, rng=random.Random(1))

    def note(self, text, **extra):
        key = self.index.remember(text, **extra)
        self.assertTrue(key)
        return key

    def saved(self):
        return json.loads((Path(self.temp.name) / 'peter' / 'thoughts.json').read_text(encoding='utf-8'))['thoughts']

    def test_passing_thought_fades_but_one_he_returns_to_stays(self):
        fleeting = self.note('Why do pigeons bob their heads?')
        lasting = self.note('Build a tiny web-slinging physics toy', memory_id='mem-1')
        for _ in range(2):
            self.clock.advance(days=1)
            self.assertEqual(self.index.invoke({'action': 'touch', 'thought_id': lasting})[1], '成功')
        self.assertEqual({item['id']: item['state'] for item in self.saved()}[lasting], 'kept')
        self.clock.advance(days=10)
        listing, state, _ = self.index.invoke({'action': 'list'})
        self.assertEqual(state, '成功')
        self.assertIn(lasting, listing)
        self.assertNotIn(fleeting, listing)
        self.assertEqual(self.saved()[0]['memory_ids'], ['mem-1'])

    def test_he_can_change_finish_drop_and_pick_up_again(self):
        thought = self.note('Write Lan a fake weather report')
        result, state, _ = self.index.invoke({'action': 'touch', 'thought_id': thought,
                                              'text': 'Write Lan a fake horoscope instead'})
        self.assertEqual(state, '成功')
        self.assertIn('horoscope', result)
        self.assertEqual(self.index.invoke({'action': 'drop', 'thought_id': thought})[1], '成功')
        self.assertIn('No thoughts', self.index.invoke({'action': 'list'})[0])
        self.assertEqual(self.index.invoke({'action': 'touch', 'thought_id': thought})[1], '成功')
        # Third time he comes back to it, so it stays.
        self.assertEqual(self.saved()[0]['state'], 'kept')
        self.assertEqual(self.index.invoke({'action': 'done', 'thought_id': thought})[1], '成功')

    def test_line_stays_short_so_the_index_is_not_a_second_memory(self):
        self.assertIsNone(self.index.remember('x' * 161))
        self.assertNotIn('note', THOUGHT_TOOL['function']['parameters']['properties']['action']['enum'])
        self.assertEqual(self.index.invoke({'action': 'touch', 'thought_id': 'missing'})[1], '被拒绝')
        self.assertEqual(self.index.invoke({'action': 'note'})[1], '被拒绝')

    def test_shared_offer_keeps_the_existing_cooldown_per_entry(self):
        self.assertEqual(self.index.offer('shown_at', set()), {})
        kept = self.note('Learn why spider silk is so strong')
        self.index.invoke({'action': 'keep', 'thought_id': kept})
        self.note('Make a desktop pet that steals her cursor')
        self.note('Look up my own fan edits')
        self.clock.advance(days=2, hours=1)
        for channel in ('chat_shown_at', 'shown_at', 'glance_shown_at'):
            offered = self.index.offer(channel, set())
            self.assertEqual(len(offered), 2)
            self.assertIn(kept, self.index.offer(channel, set()))
            self.index.confirm_shown(channel, offered)
            self.assertNotIn(kept, self.index.offer(channel, set()))
        self.clock.advance(days=1, minutes=1)
        self.assertIn(kept, self.index.offer('shown_at', set()))

    def test_one_note_can_keep_a_feeling_or_an_idea_or_both(self):
        self.assertEqual(split_note('Proud'), ('Proud', None))
        self.assertEqual(split_note('Proud\n+ Try a new fold'), ('Proud', 'Try a new fold'))
        self.assertEqual(split_note('+ Try a new fold'), ('', 'Try a new fold'))
        self.assertEqual(split_note('2 + 2'), ('2 + 2', None))

    def test_independent_origins_survive_removing_each_other(self):
        key = self.note('Try a new fold', source='first')
        self.assertEqual(key, self.note('Try a new fold', source='second', sources={'first'}))
        self.assertNotIn(key, self.index.offer('shown_at', set()))
        self.assertIn(key, self.index.offer('shown_at', {'second'}))
        self.assertIn(key, self.index.offer('shown_at', {'first'}))
        self.assertEqual(key, self.note('Try a new fold', sources={'second'}))
        self.assertIn(key, self.index.offer('shown_at', set()))
        self.assertEqual(len(self.saved()), 1)

    def test_replay_and_source_removal(self):
        key = self.note('Try a new fold', source='turn')
        self.assertEqual(key, self.note('Try a new fold', source='turn', sources={'turn'}))
        self.assertEqual(len(self.saved()), 1)
        self.assertFalse(self.index.offer('shown_at', set()))
        self.assertNotIn(key, self.index.invoke({'action': 'list'}, sources=set())[0])
        self.assertIn(key, self.index.offer('shown_at', {'turn'}))
        self.index.invoke({'action': 'done', 'thought_id': key})
        self.assertFalse(self.index.offer('chat_shown_at', {'turn'}))

    def test_edit_during_dispatch_does_not_consume_the_new_version(self):
        key = self.note('blue')
        offered = self.index.offer('shown_at', set())
        self.index.invoke({'action': 'touch', 'thought_id': key, 'text': 'green'})
        self.index.confirm_shown('shown_at', offered)
        self.assertEqual(self.index.offer('shown_at', set())[key][1], 'green')


class WakeLabContextTests(unittest.TestCase):
    def test_wake_lists_lab_files_and_only_previews_the_newest(self):
        import os
        from veil.autonomy.autonomy import AutonomyController as Autonomy
        with tempfile.TemporaryDirectory() as temp:
            lab = Path(temp) / 'lab'
            (lab / 'hunt').mkdir(parents=True)
            old = lab / 'hunt' / '01.md'
            old.write_text('OLD BODY ' * 200, encoding='utf-8')
            os.utime(old, (1_700_000_000, 1_700_000_000))
            new = lab / 'notes.md'
            new.write_text('Newest idea: a cursor-stealing pet.', encoding='utf-8')
            fake = SimpleNamespace(chat=SimpleNamespace(tools=SimpleNamespace(lab=lab)))
            text = Autonomy._lab_context(fake)
        self.assertIn('- notes.md', text)
        self.assertIn('- hunt/01.md', text)
        self.assertIn('Newest idea: a cursor-stealing pet.', text)
        self.assertNotIn('OLD BODY', text)


if __name__ == '__main__':
    unittest.main()
