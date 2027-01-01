import json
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
                                  clock=self.clock)

    def note(self, text, **extra):
        result, state, _ = self.index.invoke(dict(action='create', text=text, **extra))
        self.assertEqual(state, '成功', result)
        return result.split()[1]

    def saved(self):
        return json.loads((Path(self.temp.name) / 'peter' / 'thoughts.json').read_text(encoding='utf-8'))['thoughts']

    def test_open_ideas_survive_until_explicitly_closed(self):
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
        self.assertIn(fleeting, listing)
        self.assertEqual(next(i for i in self.saved() if i['id'] == lasting)['memory_ids'], ['mem-1'])

    def test_he_can_change_finish_drop_and_pick_up_again(self):
        thought = self.note('Write Lan a fake weather report')
        result, state, _ = self.index.invoke({'action': 'touch', 'thought_id': thought,
                                              'text': 'Write Lan a fake horoscope instead'})
        self.assertEqual(state, '成功')
        self.assertIn('horoscope', result)
        self.assertEqual(self.index.invoke({'action': 'drop', 'thought_id': thought})[1], '成功')
        self.assertIn('No thoughts', self.index.invoke({'action': 'list'})[0])
        self.clock.advance(days=60)
        history = self.index.invoke({'action': 'list_closed'})[0]
        self.assertIn('horoscope', history)
        self.assertEqual(self.index.invoke({'action': 'touch', 'thought_id': json.loads(history)['thoughts'][0]['id']})[1], '成功')
        self.assertEqual(self.saved()[0]['state'], 'passing')
        self.assertEqual(self.index.invoke({'action': 'done', 'thought_id': thought})[1], '成功')

    def test_idea_keeps_its_text_and_all_links(self):
        text = 'An idea with room for detail. ' * 8 + '\nSomething I still want to try.'
        key = self.note(text, keep=True)
        links = [f'mem-{n}' for n in range(7)]
        for mid in links:
            self.index.invoke(dict(action='touch', thought_id=key, memory_id=mid))
        self.assertEqual(self.saved()[0]['memory_ids'], links)
        self.assertNotIn(text, self.index.offer(set())[key])  # Source IDs and full text live in detail.
        page = json.loads(self.index.invoke(dict(action='detail', thought_id=key))[0])
        self.assertEqual((page['text'], page['memory_ids']), (text, links))
        self.assertEqual(self.index.invoke(dict(action='create', text=' '))[1], '被拒绝')
        self.assertEqual(self.index.invoke(dict(action='touch', thought_id='missing'))[1], '被拒绝')

    def test_many_source_links_are_readable_with_the_same_detail_cursor(self):
        text = 'An idea across several pages. ' + '星' * 4000
        key = self.note(text)
        links = [f'mem-{n:03}' + 'x' * 73 for n in range(100)]
        for memory_id in links:
            self.index.invoke(dict(action='touch', thought_id=key, memory_id=memory_id))
        args = dict(action='detail', thought_id=key)
        body = ''
        while True:
            raw, state, _ = self.index.invoke(args)
            self.assertEqual(state, '成功', raw)
            self.assertLessEqual(len(raw.encode('utf-8')), 8192)
            page = json.loads(raw)
            self.assertEqual(page['text_length'], len(text))
            body += page['text']
            if page['next_offset'] is None:
                break
            self.assertEqual(page['next_offset'], len(body))
            args.update(offset=page['next_offset'], version=page['version'])
        self.assertEqual(body[:len(text)], text)
        self.assertEqual(json.loads(body[len(text):].split('Source memory IDs: ', 1)[1]), links)

    def test_directory_search_and_read_long_idea_without_exposing_hidden_sources(self):
        for i in range(28):
            self.note('Moon ' + str(i))
        seed_legacy_idea(self.index, 'Secret Moon', source_request='withdrawn')
        text = 'Moon ' + '星' * 4000
        self.note(text)
        def read(**args):
            raw, state, _ = self.index.invoke(args, sources=set())
            self.assertEqual(state, '成功', raw)
            return json.loads(raw)
        offer = self.index.offer(set())
        self.assertNotIn(text, str(offer))
        self.assertNotIn('Secret Moon', str(offer))
        self.assertIn('29 open ideas', offer['more'])
        self.assertLess(len(json.dumps(offer, ensure_ascii=False).encode()), 8192)
        first = read(action='list', query='moon')
        second = read(action='list', offset=first['next_offset'], version=first['version'], query='moon')
        self.assertEqual(len(first['thoughts'] + second['thoughts']), 29)
        self.assertNotIn('Secret Moon', str(first) + str(second))
        key = first['thoughts'][0]['id']
        part = read(action='detail', thought_id=key)
        rest = read(action='detail', thought_id=key, version=part['version'], offset=part['next_offset'])
        self.assertEqual(part['text'] + rest['text'], text)

    def test_both_contexts_can_see_open_ideas_immediately_and_days_later(self):
        ids = {self.note('blue'), self.note('green'), self.note('red', keep=True)}
        for days in (0, 0, 5):
            self.clock.advance(days=days)
            self.assertEqual(set(self.index.offer(set())), ids)

    def test_legacy_multiple_sources_still_control_visibility(self):
        key = seed_legacy_idea(self.index, 'Try a new fold', source_request='first', other_source_requests=['second'])
        self.assertNotIn(key, self.index.invoke({'action': 'list'}, sources=set())[0])
        self.assertIn(key, self.index.offer({'second'}))
        self.assertIn(key, self.index.offer({'first'}))
        self.index.invoke({'action': 'done', 'thought_id': key})
        self.assertFalse(self.index.offer({'first'}))

    def test_edited_idea_is_visible_in_the_next_offer(self):
        key = self.note('blue')
        previous = self.index.offer(set())
        self.assertEqual(self.index.invoke({'action': 'touch', 'thought_id': key, 'text': 'green'})[1], '成功')
        self.assertEqual(previous[key][2], 'blue')
        self.assertEqual(self.index.offer(set())[key][2], 'green')
        self.assertIn('green', self.index.invoke({'action': 'list'})[0])


if __name__ == '__main__':
    unittest.main()
