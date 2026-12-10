import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock

from veil.brain.memory_agent import Memory
from veil.brain.memory_native import HOLD, MEMORY_CATALOG, PINNED_LIMIT, SEARCH, NativeMemoryTools, ToolSet
from test_memory import seed_brain_memory
from veil.core.veil_agent import Budget, Character, Store


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'data')
        provider = {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': Decimal(2),
                    'output_cny_per_million': Decimal(8), 'cached_input_cny_per_million': Decimal(1)}
        self.cfg = Character('fake', 'Example', 'fictional persona', 20, 1024, provider, 'fake',
            {'model': 'fake-embedding', 'input_cny_per_million': '0.07', 'mode': 'native'},
            {'enabled': False, 'folder': 'data/fake/workspace', 'max_steps': 4, 'max_result_bytes': 8192})
        self.memory = Memory(self.cfg, self.store, Budget(self.store), Mock())
        self.memory.embedder = lambda: None
        self.addCleanup(self.memory.__exit__, None, None, None)
        files = SimpleNamespace(tools=[], capability_event=None, description='files ',
            consume_capability_event=lambda: None, announce_autonomy=lambda: None,
            invoke=lambda n, a, ap: ('denied', '被拒绝', n), preview_summary=lambda n, a: n)
        self.tools = ToolSet(files, NativeMemoryTools(self.memory, 8192))
        self.native = self.tools.native

    def write(self, key, created='', folder='dynamic', pinned=False, dont_surface=False):
        seed_brain_memory(
            self.memory, key, f'body {key}\n', title=f'T {key}',
            created=created, bucket=folder, mtype=folder, pinned=pinned)
        if dont_surface:
            conn = sqlite3.connect(str(self.memory.brain_authority.db_path), timeout=30)
            try:
                conn.execute('UPDATE memories SET dont_surface=1 WHERE id=?', (key,))
                conn.commit()
            finally:
                conn.close()

    def _row(self, memory_id):
        conn = sqlite3.connect(str(self.memory.brain_authority.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute('SELECT * FROM memories WHERE id=?', (memory_id,)).fetchone()
        finally:
            conn.close()

    def _count(self):
        conn = sqlite3.connect(str(self.memory.brain_authority.db_path), timeout=30)
        try:
            return conn.execute('SELECT COUNT(*) FROM memories').fetchone()[0]
        finally:
            conn.close()


class HoldImportanceTests(Base):
    def test_importance_is_forwarded_for_a_new_memory(self):
        result, state, _ = self.tools.invoke('hold', {'title': 'A', 'content': 'a', 'importance': 8})
        self.assertEqual(state, '成功', result)
        mid_a = result.split('memory_id: ')[1].split()[0]
        self.assertEqual(self._row(mid_a)['importance'], 8)
        result, state, _ = self.tools.invoke('hold', {'title': 'B', 'content': 'b'})
        self.assertEqual(state, '成功')
        mid_b = result.split('memory_id: ')[1].split()[0]
        self.assertEqual(self._row(mid_b)['importance'], 5)

    def test_bad_importance_or_pinned_values_never_write_to_brain(self):
        for extra in ({'importance': 0}, {'importance': 11}, {'importance': True}, {'importance': '7'},
                      {'importance': 5.5}, {'pinned': 'yes'}, {'pinned': 1}):
            _, state, _ = self.tools.invoke('hold', {'title': 'x', 'content': 'x', **extra})
            self.assertEqual(state, '被拒绝', extra)
        self.assertEqual(self._count(), 0)

    def test_importance_and_pinned_are_refused_when_updating_an_existing_memory(self):
        self.memory.mark_surfaced(['mem001'])
        for extra in ({'importance': 9}, {'pinned': True}):
            result, state, _ = self.tools.invoke('hold', {'target_id': 'mem001', 'content': 'more', **extra})
            self.assertEqual(state, '被拒绝')
            self.assertIn('trace', result)
        self.assertEqual(self._count(), 0)

    def test_schema_documents_both_fields(self):
        self.assertEqual(HOLD.inputSchema['properties']['importance']['maximum'], 10)
        self.assertEqual(HOLD.inputSchema['properties']['pinned']['type'], 'boolean')
        self.assertIn(str(PINNED_LIMIT), HOLD.inputSchema['properties']['pinned']['description'])


class PinnedTests(Base):
    def test_pinned_needs_a_reason_and_forbids_importance(self):
        _, state, _ = self.tools.invoke('hold', {'title': 'P', 'content': 'p', 'pinned': True})
        self.assertEqual(state, '被拒绝')
        _, state, _ = self.tools.invoke('hold', {'title': 'P', 'content': 'p', 'pinned': True,
                                                 'why_remembered': 'always', 'importance': 7})
        self.assertEqual(state, '被拒绝')
        self.assertEqual(self._count(), 0)

    def test_pinned_save_is_recorded_with_importance_10(self):
        result, state, _ = self.tools.invoke('hold', {'title': 'P', 'content': 'p', 'pinned': True,
                                                      'why_remembered': 'must surface first'})
        self.assertEqual(state, '成功', result)
        mid = result.split('memory_id: ')[1].split()[0]
        row = self._row(mid)
        self.assertEqual(row['pinned'], 1)
        self.assertEqual(row['importance'], 10)
        self.assertEqual(len(self.memory.state['entries']), 1)

    def test_pinned_is_capped_at_pinned_limit(self):
        for i in range(PINNED_LIMIT):
            self.write(f'p{i}', folder='permanent', pinned=True)
        result, state, _ = self.tools.invoke('hold', {'title': 'P', 'content': 'p', 'pinned': True,
                                                      'why_remembered': 'again'})
        self.assertEqual(state, '被拒绝')
        self.assertIn(str(PINNED_LIMIT), result)
        self.assertEqual(self._count(), PINNED_LIMIT)
        # An ordinary save is unaffected by a full pinned shelf.
        _, state, _ = self.tools.invoke('hold', {'title': 'N', 'content': 'n', 'importance': 7})
        self.assertEqual(state, '成功')

    def test_pinned_is_not_available_during_autonomous_activity(self):
        self.tools.set_autonomy(True)
        result, state, _ = self.tools.invoke('hold', {'title': 'P', 'content': 'p', 'pinned': True,
                                                      'why_remembered': 'x'})
        self.assertEqual(state, '被拒绝')
        self.assertEqual(self._count(), 0)

    def test_hidden_pinned_memories_still_count_toward_the_cap(self):
        for i in range(PINNED_LIMIT):
            self.write(f'p{i}', folder='permanent', pinned=True, dont_surface=(i == 0))
        self.assertEqual(len(self.native._pinned_ids()), PINNED_LIMIT)
        _, state, _ = self.tools.invoke('hold', {'title': 'P', 'content': 'p', 'pinned': True,
                                                 'why_remembered': 'again'})
        self.assertEqual(state, '被拒绝')
        self.assertEqual(self._count(), PINNED_LIMIT)

    def test_trace_cannot_pin_during_autonomous_activity(self):
        self.write('plain')
        self.memory.state['entries']['plain'] = {'title': 'T plain', 'time': 'x', 'signature': None, 'hidden': False, 'text': 'body plain'}
        self.tools.set_autonomy(True)
        result, state, _ = self.tools.invoke('trace', {'bucket_id': 'plain', 'pinned': 1})
        self.assertEqual(state, '被拒绝')
        self.assertIn('autonomous', result)
        self.assertEqual(self._row('plain')['pinned'], 0)

    def test_trace_pin_needs_a_reason(self):
        self.write('plain')
        self.memory.state['entries']['plain'] = {'title': 'T plain', 'time': 'x', 'signature': None, 'hidden': False, 'text': 'body plain'}
        result, state, _ = self.tools.invoke('trace', {'bucket_id': 'plain', 'pinned': 1})
        self.assertEqual(state, '被拒绝')
        self.assertIn('edit_reason', result)
        _, state, _ = self.tools.invoke('trace', {'bucket_id': 'plain', 'pinned': 1, 'edit_reason': '  '})
        self.assertEqual(state, '被拒绝')
        for odd_pin in ('true', '1', 1.0):
            _, state, _ = self.tools.invoke('trace', {'bucket_id': 'plain', 'pinned': odd_pin, 'edit_reason': '\u200b '})
            self.assertEqual(state, '被拒绝', odd_pin)
        self.assertEqual(self._row('plain')['pinned'], 0)

    def test_trace_cannot_pin_past_the_cap(self):
        for i in range(PINNED_LIMIT):
            self.write(f'p{i}', folder='permanent', pinned=True)
        self.write('plain')
        self.memory.state['entries']['plain'] = {'title': 'T plain', 'time': 'x', 'signature': None, 'hidden': False, 'text': 'body plain'}
        self.memory.state['entries']['p0'] = {'title': 'T p0', 'time': 'x', 'signature': None, 'hidden': False, 'text': 'body p0'}
        result, state, _ = self.tools.invoke('trace', {'bucket_id': 'plain', 'pinned': 1, 'edit_reason': 'why'})
        self.assertEqual(state, '被拒绝')
        self.assertIn(str(PINNED_LIMIT), result)
        self.assertEqual(self._row('plain')['pinned'], 0)


class CatalogBrowseTests(Base):
    def seed(self):
        days = ['2026-10-19', '2026-10-19', '2026-10-21', '2026-10-25', '2026-10-25', '2026-10-30', '2026-11-01']
        for i, day in enumerate(days):
            self.write(f'm{i}', created=f'{day}T1{i}:00:00+08:00')
        self.write('nodate')

    def walk(self, **args):
        cursor, seen, total = '', [], None
        while True:
            text, state, _ = self.native.invoke('memory_catalog', {**args, 'after': cursor})
            self.assertEqual(state, '成功', text)
            page = json.loads(text)
            total = page['total']
            seen.extend(page['items'])
            cursor = page['next_after']
            if not cursor:
                return seen, total

    def test_newest_and_oldest_walk_every_memory_exactly_once(self):
        self.seed()
        newest, total = self.walk(order='newest')
        self.assertEqual(total, 8)
        ids = [row['memory_id'] for row in newest]
        self.assertEqual(len(ids), 8)
        self.assertEqual(len(set(ids)), 8)
        self.assertEqual(ids[:3], ['m6', 'm5', 'm4'])
        self.assertEqual(ids[-1], 'nodate')
        oldest, _ = self.walk(order='oldest')
        self.assertEqual([row['memory_id'] for row in oldest], list(reversed(ids)))
        self.assertEqual(newest[0]['created'], '2026-11-01')

    def test_date_range_is_inclusive_and_pages_without_gaps(self):
        self.seed()
        rows, total = self.walk(order='oldest', created_from='2026-10-19', created_to='2026-10-25')
        self.assertEqual([row['memory_id'] for row in rows], ['m0', 'm1', 'm2', 'm3', 'm4'])
        self.assertEqual(total, 5)
        rows, total = self.walk(created_from='2026-10-30')
        self.assertEqual(sorted(row['memory_id'] for row in rows), ['m5', 'm6'])
        self.assertNotIn('nodate', [row['memory_id'] for row in rows])

    def test_default_order_and_item_shape_stay_compatible(self):
        self.seed()
        rows, total = self.walk()
        self.assertEqual([row['memory_id'] for row in rows], sorted(row['memory_id'] for row in rows))
        self.assertEqual(set(rows[0]), {'memory_id', 'title', 'created'})

    def test_bad_arguments_are_refused(self):
        self.seed()
        for args in ({'order': 'random'}, {'created_from': '2026-13-01'}, {'created_to': 'yesterday'},
                     {'created_from': '2026-11-02', 'created_to': '2026-11-01'}, {'created_from': 5}):
            self.assertEqual(self.native.invoke('memory_catalog', args)[1], '被拒绝', args)
        self.assertEqual(self.native.invoke('memory_catalog', {'order': 'newest', 'after': 'gone'})[1], '被拒绝')

    def test_legacy_dont_surface_stays_in_time_browsing(self):
        self.write('secret', created='2026-10-20T10:00:00+08:00', dont_surface=True)
        self.write('open', created='2026-10-20T11:00:00+08:00')
        rows, total = self.walk(order='newest', created_from='2026-10-20', created_to='2026-10-20')
        self.assertEqual([row['memory_id'] for row in rows], ['open', 'secret'])
        self.assertEqual(total, 2)


class SearchDateTests(Base):
    def test_dates_reach_search_only_when_valid(self):
        calls = []
        self.memory.call = lambda name, args, **kw: calls.append((name, args)) or ''
        text, state, _ = self.native.invoke('breath_search', {'query': 'x', 'date_from': '2026-10-19', 'date_to': '2026-10-25'})
        self.assertEqual(state, '成功')
        self.assertEqual(calls[-1][1]['date_from'], '2026-10-19')
        self.assertEqual(calls[-1][1]['date_to'], '2026-10-25')
        self.native.invoke('breath_search', {'query': 'x'})
        self.assertNotIn('date_from', calls[-1][1])
        n = len(calls)
        for args in ({'date_from': 'last week'}, {'date_from': '2026-11-02', 'date_to': '2026-11-01'}):
            self.assertEqual(self.native.invoke('breath_search', {'query': 'x', **args})[1], '被拒绝')
        self.assertEqual(len(calls), n)

    def test_schemas_offer_the_new_arguments(self):
        self.assertIn('date_from', SEARCH.inputSchema['properties'])
        self.assertIn('created_from', MEMORY_CATALOG.inputSchema['properties'])


if __name__ == '__main__':
    unittest.main()
