import json
import random
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from veil.autonomy.thoughts import ThoughtIndex


def seed_legacy_idea(index, text, **metadata):
    ideas = index._read()
    key = f'{len(ideas) + 1:08x}'
    stamp = index.clock().isoformat()
    index._save([*ideas, {'id': key, 'text': text, 'state': 'passing', 'touches': 1,
                           'created_at': stamp, 'last_touched': stamp, 'memory_ids': [], **metadata}])
    return key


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
        result, state, _ = self.index.invoke(dict(action='create', text=text, **extra))
        self.assertEqual(state, '成功', result)
        return result.split()[1]

    def saved(self):
        return json.loads((Path(self.temp.name) / 'peter' / 'thoughts.json').read_text(encoding='utf-8'))['thoughts']

    def test_only_explicitly_kept_thought_outlives_the_passing_one(self):
        fleeting = self.note('Why do pigeons bob their heads?')
        lasting = self.note('Build a tiny web-slinging physics toy', memory_id='mem-1')
        for _ in range(2):
            self.clock.advance(days=1)
            self.assertEqual(self.index.invoke({'action': 'touch', 'thought_id': lasting})[1], '成功')
        self.assertEqual({item['id']: item['state'] for item in self.saved()}[lasting], 'passing')
        self.index.invoke({'action': 'keep', 'thought_id': lasting})
        self.clock.advance(days=10)
        listing, state, _ = self.index.invoke({'action': 'list'})
        self.assertEqual(state, '成功')
        self.assertIn(lasting, listing)
        self.assertNotIn(fleeting, listing)
        self.assertEqual(next(i for i in self.saved() if i['id'] == lasting)['memory_ids'], ['mem-1'])

    def test_he_can_change_finish_drop_and_pick_up_again(self):
        thought = self.note('Write Lan a fake weather report')
        result, state, _ = self.index.invoke({'action': 'touch', 'thought_id': thought,
                                              'text': 'Write Lan a fake horoscope instead'})
        self.assertEqual(state, '成功')
        self.assertIn('horoscope', result)
        self.assertEqual(self.index.invoke({'action': 'drop', 'thought_id': thought})[1], '成功')
        self.assertIn('No thoughts', self.index.invoke({'action': 'list'})[0])
        self.assertEqual(self.index.invoke({'action': 'touch', 'thought_id': thought})[1], '成功')
        self.assertEqual(self.saved()[0]['state'], 'passing')
        self.assertEqual(self.index.invoke({'action': 'done', 'thought_id': thought})[1], '成功')

    def test_idea_keeps_its_text_and_all_links(self):
        text = 'An idea with room for detail. ' * 8 + '\nSomething I still want to try.'
        key = self.note(text, keep=True)
        links = [f'mem-{n}' for n in range(7)]
        for mid in links:
            self.index.invoke(dict(action='touch', thought_id=key, memory_id=mid))
        self.assertEqual(self.saved()[0]['memory_ids'], links)
        self.assertIn(text, self.index.invoke({'action': 'list'})[0])
        self.assertEqual(self.index.invoke(dict(action='create', text=' '))[1], '被拒绝')
        self.assertEqual(self.index.invoke(dict(action='touch', thought_id='missing'))[1], '被拒绝')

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

    def test_legacy_multiple_sources_still_control_visibility(self):
        key = seed_legacy_idea(self.index, 'Try a new fold', source_request='first', other_source_requests=['second'])
        self.assertNotIn(key, self.index.invoke({'action': 'list'}, sources=set())[0])
        self.assertIn(key, self.index.offer('shown_at', {'second'}))
        self.assertIn(key, self.index.offer('shown_at', {'first'}))
        self.index.invoke({'action': 'done', 'thought_id': key})
        self.assertFalse(self.index.offer('chat_shown_at', {'first'}))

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
            fake = SimpleNamespace(chat=SimpleNamespace(files=SimpleNamespace(lab=lab)))
            text = Autonomy._lab_context(fake)
            new.write_bytes(b'MZ\x00binary payload')
            binary = Autonomy._lab_context(fake)
            self.assertIn('- notes.md', binary)
            self.assertNotIn('binary payload', binary)
        self.assertIn('- notes.md', text)
        self.assertIn('- hunt/01.md', text)
        self.assertIn('Newest idea: a cursor-stealing pet.', text)
        self.assertNotIn('OLD BODY', text)


if __name__ == '__main__':
    unittest.main()
