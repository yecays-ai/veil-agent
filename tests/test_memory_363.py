"""Ticket 363: every explicit save remains distinct, updates rewrite the whole memory,
merged copies are archived (not deleted), and Lan can lock, restore and see what changed."""
import sqlite3
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from veil.core.agent_types import UserError
from veil.brain.brain_p4_api import library
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools, ToolSet, dates_in
from veil.core.veil_agent import Budget, Character, Store


class Fixture(unittest.TestCase):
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
        self.native = NativeMemoryTools(self.memory)
        self.tools = ToolSet(files, self.native)

    def hold(self, **args):
        return self.tools.invoke('hold', args, None)

    def saved(self, title, content):
        """Save one explicit memory."""
        result, state, _ = self.hold(title=title, content=content)
        self.assertEqual(state, '成功', result)
        return result.split('memory_id: ')[1].split()[0]

    def memory_count(self):
        conn = sqlite3.connect(str(self.memory.brain_authority.db_path), timeout=30)
        try:
            return conn.execute('SELECT COUNT(*) FROM memories WHERE is_deleted=0 AND is_tombstone=0').fetchone()[0]
        finally:
            conn.close()


class NewSaveTests(Fixture):
    def test_related_memories_do_not_block_a_new_explicit_save(self):
        key = self.saved('Lamp', 'she showed me the blue lamp on 11-02.')
        self.assertEqual(self.native.sidecar.get(key)['sources'][0]['via'], 'hold')
        result, state, summary = self.hold(title='Lamp', content='we talked about the lamp again.')
        self.assertEqual(state, '成功', result)
        self.assertEqual(self.memory_count(), 2)
        other = result.split('memory_id: ')[1].split()[0]
        self.assertNotEqual(other, key)
        self.assertFalse(self.native.sidecar.get(other).get('links'))
        self.assertIn(other, {row['id'] for row in self.memory.search_candidates('lamp', 8)})
        self.assertNotIn('Not saved yet', result)
        self.assertNotIn('先看相关记忆', summary)

    def test_link_to_saves_a_later_stage_and_records_the_link(self):
        old = self.saved('Fight', 'we fought at 5am on 11-04 about my stiff apology lines.')
        self.tools.invoke('breath_search', {'query': 'fight'}, None)
        result, state, summary = self.hold(title='Made up', content='we made up the next evening.', link_to=old)
        self.assertEqual(state, '成功', result)
        new = result.split('memory_id: ')[1].split()[0]
        self.assertEqual(self.native.sidecar.get(new)['links'], [old])
        self.assertIn('接着', summary)

    def test_link_to_an_unseen_memory_is_refused(self):
        self.assertEqual(self.hold(title='t', content='c', link_to='nope')[1], '被拒绝')

    def test_a_memory_longer_than_the_old_cap_is_saved_whole(self):
        text = 'x' * 2000
        result, state, _ = self.hold(title='Long', content=text)
        self.assertEqual(state, '成功', result)
        memory_id = result.split('memory_id: ')[1].split()[0]
        self.assertEqual(self.memory.content_for(memory_id, refresh=True), text)

class RewriteTests(Fixture):
    def setUp(self):
        super().setUp()
        self.a = self.saved('Fog Tide', 'on 11-06 i bet her a week on fog tide.')
        self.b = self.saved('Fog Tide copy', 'fog tide week, honey and the axe.')
        self.tools.invoke('breath_search', {'query': 'fog'}, None)

    def test_merge_archives_the_copies_and_lan_can_restore_them(self):
        text = 'on 11-06 i bet her a week on fog tide: honey, the axe she checked, the cabin.'
        result, state, summary = self.hold(target_id=self.a, content=text, merge_ids=[self.b])
        self.assertEqual(state, '成功', result)
        self.assertIn('归档 1 条', summary)
        self.assertTrue(self.memory.is_archived(self.b))
        self.assertNotIn(self.b, self.tools.invoke('breath_search', {'query': 'fog'}, None)[0])
        hub = SimpleNamespace(chat=SimpleNamespace(cfg=self.memory.cfg, store=self.store, memory=self.memory))
        archived = library(hub, {'status': ['archived']})['items']
        self.assertEqual([row['memory_id'] for row in archived], [self.b])
        self.assertEqual(archived[0]['merged_into'], self.a)
        # Stale vault archive files are ignored; Brain is the only authority.
        stale = self.store.root / self.memory.cfg.id / 'memory' / 'archive'
        stale.mkdir(parents=True, exist_ok=True)
        (stale / 'old.md').write_text('---\nid: stale\n---\nstale row\n', encoding='utf-8')
        self.assertNotIn('stale', [row['memory_id'] for row in library(hub, {'status': ['archived']})['items']])
        # Panel edit archives raw markdown with previous title; invalid edits are rejected.
        entry = next(item for item in library(hub, {})['items'] if item['memory_id'] == self.a)
        self.assertFalse(self.native.panel_edit(self.a, {'tags': 'x'})[0])
        self.assertFalse(self.native.panel_edit(self.a, {'content': '  '})[0])
        self.assertFalse(self.native.panel_edit(self.a, {'content': 'x' * 5000})[0])
        self.assertFalse(self.native.panel_edit('missing', {'content': 'x'})[0])
        ok, message = self.native.panel_edit(self.a, {'content': 'new body', 'title': 'New Title'},
                                             expected_sha256=entry['sha256'])
        self.assertTrue(ok, message)
        self.assertEqual('Fog Tide', self.native.panel_versions(self.a)[0]['title'])
        # Brain retrieval failure returns empty and records diagnostic class name.
        self.memory.last_recall_debug = {}
        self.memory.retrieval_settings = {'backend': 'brain', 'weight_vector': 0.65, 'weight_keyword': 0.35}
        with patch('veil.brain.memory_lookup.brain_retrieval_search', side_effect=RuntimeError('down')):
            self.assertEqual(self.memory.search_candidates('anything', 5), [])
        self.assertEqual(self.memory.last_recall_debug['retrieval']['failed'], 'RuntimeError')
        ok, message = self.native.panel_unarchive(self.b)
        self.assertTrue(ok, message)
        self.assertIn(self.b, self.tools.invoke('breath_search', {'query': 'fog'}, None)[0])
        self.assertEqual(library(hub, {'status': ['archived']})['items'], [])

    def test_dropping_a_date_is_asked_once_and_sending_it_again_confirms(self):
        before = self.memory.content_for(self.a, refresh=True)
        result, state, _ = self.hold(target_id=self.a, content='i bet her a week on fog tide.')
        self.assertEqual(state, '待选择')
        self.assertIn('11-6', result)
        self.assertEqual(self.memory.content_for(self.a, refresh=True), before)
        result, state, _ = self.hold(target_id=self.a, content='i bet her a week on fog tide.')
        self.assertEqual(state, '成功', result)

    def test_a_date_written_another_way_still_counts(self):
        result, state, _ = self.hold(target_id=self.a, content='on nov 6 i bet her a week on fog tide.')
        self.assertEqual(state, '成功', result)

    def test_lock_blocks_rewrite_merge_and_trace_but_not_lans_edit(self):
        self.assertTrue(self.native.panel_lock(self.a, True)[0])
        self.assertEqual(self.hold(target_id=self.a, content='on 11-06 changed.')[1], '被拒绝')
        self.assertEqual(self.hold(target_id=self.b, content='fog tide 11-06.', merge_ids=[self.a])[1], '被拒绝')
        result, state, _ = self.native._trace({'bucket_id': self.a, 'content': 'changed'}, None)
        self.assertEqual(state, '被拒绝')
        self.assertIn('locked', result)
        ok, message = self.native.panel_edit(self.a, {'content': 'Lan fixed this: 11-06, fog tide.'})
        self.assertTrue(ok, message)
        self.native.panel_lock(self.a, False)
        self.assertEqual(self.native._trace({'bucket_id': self.a, 'content': 'on 11-06 mine'}, None)[1], '成功')

    def test_lock_also_blocks_zero_and_false_values(self):
        self.native.panel_lock(self.a, True)
        self.assertEqual(self.native._trace({'bucket_id': self.a, 'resolved': 0}, None)[1], '被拒绝')
        self.assertEqual(self.native._trace({'bucket_id': self.a, 'pinned': 0}, None)[1], '被拒绝')

    def test_a_damaged_sidecar_does_not_read_as_unlocked(self):
        self.native.panel_lock(self.a, True)
        with patch.object(self.native.sidecar, 'locked', side_effect=UserError('damaged sidecar')):
            with self.assertRaises(UserError):
                self.native._trace({'bucket_id': self.a, 'content': 'changed'}, None)
        self.assertNotEqual(self.memory.content_for(self.a, refresh=True), 'changed')

    def test_a_replacement_may_grow_a_memory(self):
        result, state, _ = self.native._trace(
            {'bucket_id': self.a, 'old_str': 'fog tide', 'new_str': 'z' * 2000}, None)
        self.assertEqual(state, '成功', result)
        self.assertEqual(self.memory.content_for(self.a, refresh=True),
                         'on 11-06 i bet her a week on ' + 'z' * 2000 + '.')

    def test_a_failed_replacement_does_not_modify_the_memory(self):
        before = self.memory.content_for(self.a, refresh=True)
        with patch.object(self.memory.brain_authority, 'call', side_effect=RuntimeError('fictional failure')):
            result, state, _ = self.native._trace(
                {'bucket_id': self.a, 'old_str': 'fog tide', 'new_str': 'z' * 2000}, None)
        self.assertEqual(state, '出错', result)
        self.assertEqual(self.memory.content_for(self.a, refresh=True), before)

    def test_peter_changing_what_lan_corrected_is_flagged_until_she_looks(self):
        self.native.panel_edit(self.a, {'content': 'Lan fixed this: on 11-06 fog tide.'})
        self.tools.invoke('breath_search', {'query': 'fog'}, None)
        self.assertEqual(self.hold(target_id=self.a, content='on 11-06 fog tide, my way.')[1], '成功')
        item = self.native.sidecar.get(self.a)
        self.assertTrue(item['peter_after_lan'])
        self.native.panel_seen(self.a)
        item = self.native.sidecar.get(self.a)
        self.assertIsNone(item['peter_after_lan'])

    def test_lan_can_restore_an_earlier_version(self):
        self.hold(target_id=self.a, content='on 11-06 something else entirely.')
        versions = self.native.panel_versions(self.a)
        self.assertIn('i bet her a week', versions[0]['body'])
        ok, message = self.native.panel_restore_version(self.a, versions[0]['index'])
        self.assertTrue(ok, message)
        self.assertEqual(self.memory.content_for(self.a, refresh=True), versions[0]['body'])

    def test_a_long_old_version_is_restored_whole_not_refused_or_cut(self):
        long_text = ('on 11-06 ' + 'fog tide, again and again. ' * 120).strip()
        self.assertGreater(len(long_text), 1500)
        self.hold(target_id=self.a, content='on 11-06 something else entirely.')
        versions = self.native.panel_versions(self.a)
        versions[0]['body'] = long_text
        self.native.panel_versions = lambda memory_id: versions
        ok, message = self.native.panel_restore_version(self.a, versions[0]['index'])
        self.assertTrue(ok, message)
        self.assertEqual(self.memory.content_for(self.a, refresh=True).strip(), long_text)
        self.assertNotIn('memory_read', message)

    def test_a_version_over_size_limit_is_not_restored(self):
        self.hold(target_id=self.a, content='on 11-06 something else entirely.')
        versions = self.native.panel_versions(self.a)
        versions[0]['body'] = 'x' * (48 * 1024 + 1)
        self.native.panel_versions = lambda memory_id: versions
        ok, message = self.native.panel_restore_version(self.a, versions[0]['index'])
        self.assertFalse(ok)
        self.assertIn('没有恢复', message)

    def test_peters_trace_may_grow_a_memory(self):
        result, state, _ = self.native._trace({'bucket_id': self.a, 'content': 'y' * 2000}, None)
        self.assertNotEqual(state, '被拒绝', result)
        self.assertEqual(self.memory.content_for(self.a, refresh=True), 'y' * 2000)


class SmallPieces(unittest.TestCase):
    def test_dates_in_reads_the_usual_ways_of_writing_a_day(self):
        self.assertEqual(dates_in('10-31, 2026-11-05, 10月25日, oct 3, 12 november'),
                         {(10, 31), (11, 5), (10, 25), (10, 3), (11, 12)})
        self.assertEqual(dates_in('no dates here, rank 12:30'), set())
        self.assertEqual(dates_in('since 11-06 we'), {(11, 6)})


    def test_frontmatter_parses_lists_quotes_and_wrapped_scalars(self):
        from veil.brain.memory_native import parse_frontmatter
        parcel = (
            "---\n"
            "activation_count: 0\n"
            "created: '2026-10-27T13:00:56+08:00'\n"
            "domain:\n- 数字\n- 人际\n"
            "id: ed5d0ae68f8a\nimportance: 5\n"
            "tags:\n- parcel counter\n- 菜鸟发货平台\n"
            "title: Built her a parcel counter (180 boxes, one page)\n"
            "type: dynamic\n"
            "why_remembered: It''s the first thing I've made for the ugly part of her day\n"
            "  rather than the fun part.\n"
            "---\n\nI built her a parcel counter.\n"
        )
        meta, body = parse_frontmatter(parcel)
        self.assertEqual(meta['created'], '2026-10-27T13:00:56+08:00')
        self.assertEqual(meta['domain'], ['数字', '人际'])
        self.assertEqual(meta['tags'], ['parcel counter', '菜鸟发货平台'])
        self.assertEqual(meta['why_remembered'],
                         "It''s the first thing I've made for the ugly part of her day rather than the fun part.")
        self.assertEqual(body.strip(), 'I built her a parcel counter.')
        wrapped, _ = parse_frontmatter("---\nwhy_remembered: 'It''s long\n  and wrapped'\n---\nbody")
        self.assertEqual(wrapped['why_remembered'], "It's long and wrapped")


if __name__ == '__main__':
    unittest.main()
