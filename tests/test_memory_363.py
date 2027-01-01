"""Ticket 363: every explicit save remains distinct, updates rewrite the whole memory,
merged copies are archived (not deleted), and Lan can lock, restore and see what changed."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from veil.brain.brain_p4_api import library
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.core.veil_agent import Budget, Character, Store
from veil.tools.tools_agent import FilesystemTools, mount_tools


def memory_character():
    provider = {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': Decimal(2),
                'output_cny_per_million': Decimal(8), 'cached_input_cny_per_million': Decimal(1)}
    return Character('fake', 'Example', 'fictional persona', 20, 1024, provider, 'fake',
                     {'model': 'fake-embedding', 'input_cny_per_million': '0.07', 'mode': 'native'},
                     {'enabled': False, 'folder': 'data/fake/workspace', 'max_steps': 4, 'max_result_bytes': 8192})


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'data')
        self.cfg = self.character()
        self.budget = Budget(self.store)
        self.memory = Memory(self.cfg, self.store, self.budget)
        self.memory.embedder = lambda: None
        self.addCleanup(self.memory.__exit__, None, None, None)
        files = FilesystemTools(Path(self.temp.name), self.cfg, self.store)
        self.native = NativeMemoryTools(self.memory)
        self.tools = mount_tools(files, self.native)

    character = staticmethod(memory_character)

    def hold(self, **args):
        return self.tools.invoke('hold', args, None)

    def saved(self, title, content):
        """Save one explicit memory."""
        result, state, _ = self.hold(title=title, content=content)
        self.assertEqual(state, '成功', result)
        return result.memory_receipt[0]

    def memory_count(self):
        conn = sqlite3.connect(str(self.memory.brain_authority.db_path), timeout=30)
        try:
            return conn.execute('SELECT COUNT(*) FROM memories WHERE is_deleted=0 AND is_tombstone=0').fetchone()[0]
        finally:
            conn.close()


class NewSaveTests(Fixture):
    def test_panel_can_correct_a_long_standalone_memory_without_losing_the_ending(self):
        body = ('Blue lamp. ' * 145).strip()
        key = self.saved('Lamp', body)
        hub = SimpleNamespace(chat=SimpleNamespace(cfg=self.memory.cfg, store=self.store, memory=self.memory))
        entry = library(hub, {'id': [key]})['items'][0]
        corrected = body.replace('Blue', 'Gray', 1)
        ok, message = self.native.panel_edit(key, {'content': corrected}, expected_sha256=entry['edit_revision'])
        self.assertTrue(ok, message)
        self.assertEqual(self.memory.content_for(key), corrected)
        self.assertEqual(self.native.panel_versions(key)[0]['body'].strip(), body)

    def test_recall_keeps_body_when_title_leaves_no_room_for_paging(self):
        key = self.saved('x' * 8100, 'violetgardenmarker blue circle leaves crossing before sunrise')
        text, state, _ = self.native.invoke('recall', {'query': 'violetgardenmarker'})
        self.assertEqual(state, '成功')
        self.assertIn(key, text)
        self.assertIn('before sunrise', text)

    def test_related_memories_do_not_block_a_new_explicit_save(self):
        key = self.saved('Lamp', 'she showed me the blue lamp on 11-02.')
        event_id = self.native.events.event_for_memory(key)
        self.assertIn('blue lamp', self.native.events.stages(event_id)[0]['text'])
        result, state, summary = self.hold(title='Lamp', content='we talked about the lamp again.')
        self.assertEqual(state, '成功', result)
        self.assertEqual(self.memory_count(), 2)
        other = result.memory_receipt[0]
        self.assertNotEqual(other, key)
        self.assertFalse(self.native.sidecar.get(other).get('links'))
        self.assertIn(other, {row['id'] for row in self.memory.search_candidates('lamp', 8)})
        self.assertNotIn('Not saved yet', result)
        self.assertNotIn('先看相关记忆', summary)

    def test_same_body_hold_updates_the_reason_and_keeps_a_version_without_embedding(self):
        text = 'The blue lamp belongs upstairs.'
        reply, status, _ = self.hold(title='Blue lamp', content=text, why_remembered='original reason')
        self.assertEqual(status, '成功', reply)
        key = reply.memory_receipt[0]
        self.assertIn(key, self.tools.invoke('recall', {'query': 'blue lamp'}, None)[0])
        embed = Mock(side_effect=AssertionError('metadata does not need re-embedding'))
        self.memory.embedder = lambda: embed
        reply, status, _ = self.tools.invoke('trace_mem', dict(bucket_id=key, content=text, why_remembered='corrected reason'))
        self.assertEqual(status, '成功', reply)
        self.assertNotIn('nothing was written', reply)
        card = self.memory._brain_read(lambda r: r.memory(key))
        self.assertEqual(card['why_remembered'], 'corrected reason')
        self.assertEqual(card['body'], text)
        version, = self.memory._brain_read(lambda r: r.versions(key))
        self.assertEqual(set(version['fields']), {'why_remembered', f'event:{self.native.events.event_for_memory(key)}'})
        self.assertIn(text, version['old_content'])
        self.assertIn('why_remembered: original reason', version['old_content'])
        embed.assert_not_called()

    def test_inflight_rewrite_cannot_overwrite_a_title_only_panel_edit(self):
        from veil.brain.storage.brain_writer import WriteConflict
        key = self.saved('Draft', 'First draft.')
        def embed(_):
            with self.memory.brain_authority._writer(timeout=0):
                pass
            self.assertTrue(self.native.panel_edit(key, {'title': 'Lan corrected this'})[0])
            return [0.25]
        with self.assertRaises(WriteConflict):
            self.memory.brain_authority.call('trace_mem', {'bucket_id': key, 'content': 'Stale edit', 'title': 'Old title'}, embed)
        self.assertEqual((self.memory.title_for(key), self.memory.content_for(key)), ('Lan corrected this', 'First draft.'))

    def test_long_memory_saves_and_restores_exact_body(self):
        text = ('fog tide, again and again. ' * 120).strip()
        key = self.saved('Long', text)
        self.assertEqual(self.memory.content_for(key), text)
        self.assertTrue(self.native.panel_edit(key, {'content': 'Shortened draft'})[0])
        version, = self.native.panel_versions(key)
        self.assertEqual(version['body'].strip(), text)
        ok, message = self.native.panel_restore_version(key, version['index'])
        self.assertTrue(ok, message)
        self.assertNotIn('read_memory', message)
        self.assertEqual(self.memory.content_for(key).strip(), text)


class RewriteTests(Fixture):
    def setUp(self):
        super().setUp()
        from test_brain_writer import seed_memory

        from veil.brain.storage import brain_writer
        with closing(brain_writer.connect_write(self.memory.brain_authority.db_path)) as db:
            self.a = seed_memory(db, {'title': 'Fog Tide', 'body': 'on 11-06 i bet her a week on fog tide.'})['memory_id']
            self.b = seed_memory(db, {'title': 'Fog Tide copy', 'body': 'fog tide week, honey and the axe.'})['memory_id']
        self.tools.invoke('recall', {'query': 'fog'}, None)

    def test_archived_merge_target_does_not_hide_the_active_copy(self):
        self.assertTrue(self.native.panel_archive(self.a)[0])
        result, state, _ = self.tools.invoke('trace_mem', {'bucket_id': self.a, 'merge_ids': [self.b], 'content': 'Fog Tide combined.'}, None)
        self.assertEqual(state, '被拒绝', result)
        self.assertIn(self.b, self.tools.invoke('recall', {'query': 'fog'}, None)[0])
        self.assertTrue(self.native.panel_unarchive(self.a)[0])
        result, state, _ = self.tools.invoke('trace_mem', {'bucket_id': self.a, 'merge_ids': [self.b], 'content': 'Fog Tide combined.'}, None)
        self.assertEqual(state, '成功', result)
        self.assertTrue(self.memory.is_archived(self.b))

    def test_merge_of_a_reread_user_correction_needs_approval(self):
        self.assertTrue(self.native.panel_edit(self.b, {'content': 'Lan corrected the tide.'})[0])
        self.assertEqual(self.tools.invoke('read_memory', {'memory_id': self.b})[1], '成功')
        args = dict(bucket_id=self.a, content='A combined account.', merge_ids=[self.b])
        prompts = []

        def verify(prompt):
            prompts.append(prompt)
            self.assertFalse(self.memory.is_archived(self.b))
            self.assertIn('Lan corrected the tide.', self.memory.content_for(self.b))
            return 'y'

        reply, state, _ = self.tools.invoke('trace_mem', args, verify)
        self.assertEqual(state, '成功', reply)
        self.assertEqual(len(prompts), 1)
        self.assertIn('Lan corrected the tide.', prompts[0])
        self.assertIn('A combined account.', prompts[0])
        self.assertTrue(self.memory.is_archived(self.b))

    def test_merge_archives_the_copies_and_lan_can_restore_them(self):
        text = 'on 11-06 i bet her a week on fog tide: honey, the axe she checked, the cabin.'
        result, state, summary = self.tools.invoke('trace_mem', dict(bucket_id=self.a, content=text, merge_ids=[self.b]))
        self.assertEqual(state, '成功', result)
        self.assertIn('1 source memories', result)
        self.assertTrue(self.memory.is_archived(self.b))
        self.assertNotIn(self.b, self.tools.invoke('recall', {'query': 'fog'}, None)[0])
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
        self.assertFalse(self.native.panel_edit('missing', {'content': 'x'})[0])
        ok, message = self.native.panel_edit(self.a, {'content': 'x' * 5000, 'title': 'New Title'},
                                             expected_sha256=entry['sha256'])
        self.assertTrue(ok, message)
        self.assertEqual('Fog Tide', self.native.panel_versions(self.a)[0]['title'])
        # Brain retrieval failure returns empty and records diagnostic class name.
        self.memory.last_recall_debug = {}
        with patch('veil.brain.recall.brain_retrieval.search_rows', side_effect=RuntimeError('down')):
            self.assertEqual(self.memory.search_candidates('anything', 5), [])
        self.assertEqual(self.memory.last_recall_debug['retrieval']['failed'], 'RuntimeError')
        ok, message = self.native.panel_unarchive(self.b)
        self.assertTrue(ok, message)
        self.assertIn(self.b, self.tools.invoke('recall', {'query': 'fog'}, None)[0])
        self.assertEqual(library(hub, {'status': ['archived']})['items'], [])

    def test_rewrite_can_drop_a_date_and_the_original_remains_restorable(self):
        before = self.memory.content_for(self.a)
        result, state, _ = self.tools.invoke('trace_mem', dict(bucket_id=self.a, content='i bet her a week on fog tide.', title='[one,two]'))
        self.assertEqual(state, '成功', result)
        self.assertIn(before.strip(), [row['body'].strip() for row in self.native.panel_versions(self.a)])
        ok, message = self.native.panel_edit(self.a, {'title': 'A later title'})
        self.assertTrue(ok, message)
        saved = next(v for v in self.native.panel_versions(self.a) if v['title'] == '[one,two]')
        ok, message = self.native.panel_restore_version(self.a, saved['index'])
        self.assertTrue(ok, message)
        self.assertEqual(self.memory.title_for(self.a), '[one,two]')

    def test_lock_blocks_rewrite_merge_and_trace_but_not_lans_edit(self):
        self.assertTrue(self.native.panel_lock(self.a, True)[0])
        self.assertEqual(self.tools.invoke('trace_mem', dict(bucket_id=self.a, content='on 11-06 changed.'))[1], '被拒绝')
        self.assertEqual(self.tools.invoke('trace_mem', dict(bucket_id=self.b, content='fog tide 11-06.', merge_ids=[self.a]))[1], '被拒绝')
        result, state, _ = self.native._trace({'bucket_id': self.a, 'content': 'changed'}, None)
        self.assertEqual(state, '被拒绝')
        self.assertIn('locked', result)
        for edit in ({'resolved': 0}, {'pinned': 0}):
            self.assertEqual(self.tools.invoke('trace_mem', {'bucket_id': self.a, **edit})[1], '被拒绝')
        ok, message = self.native.panel_edit(self.a, {'content': 'Lan fixed this: 11-06, fog tide.'})
        self.assertTrue(ok, message)
        self.native.panel_lock(self.a, False)
        args = {'bucket_id': self.a, 'content': 'on 11-06 mine'}
        self.assertEqual(self.tools.invoke('trace_mem', args, None)[1], '被拒绝')
        self.assertIn('Lan fixed this', self.tools.invoke('read_memory', {'memory_id': self.a}, None)[0])
        self.assertEqual(self.tools.invoke('trace_mem', args, None)[1], '被拒绝')
        self.assertEqual(self.tools.invoke('trace_mem', args, lambda _: 'y')[1], '成功')

    def test_title_and_reason_edits_are_part_of_the_seen_revision(self):
        for field in ('title', 'why_remembered'):
            with self.subTest(field=field):
                self.tools.invoke('recall', {'query': 'fog'}, None)
                self.assertTrue(self.native.panel_edit(self.a, {field: 'Corrected by the user'})[0])
                stale = {'content': 'Old draft', field: 'Earlier metadata'}
                self.assertEqual(self.tools.invoke('trace_mem', dict(bucket_id=self.a, **stale))[1], '被拒绝')
                self.assertEqual(self.tools.invoke('trace_mem', dict(stale, bucket_id=self.a), None)[1], '被拒绝')
                self.assertEqual(self.memory.visible_records([self.a])[self.a][field], 'Corrected by the user')

    def test_a_damaged_sidecar_does_not_read_as_unlocked(self):
        self.native.panel_lock(self.a, True)
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db:
            db.execute('ALTER TABLE sidecar_state RENAME TO unavailable_sidecar')
        self.assertEqual(self.native._trace({'bucket_id': self.a, 'content': 'changed'}, None)[1], '被拒绝')
        self.assertNotEqual(self.memory.content_for(self.a), 'changed')

    def test_patch_and_whole_body_may_grow_but_failed_patch_keeps_original(self):
        args = {'bucket_id': self.a, 'old_str': 'fog tide', 'new_str': 'z' * 2000}
        before = self.memory.content_for(self.a)
        with patch.object(self.memory.brain_authority, 'call', side_effect=RuntimeError('fictional failure')):
            self.assertEqual(self.tools.invoke('trace_mem', args)[1], '出错')
        self.assertEqual(self.memory.content_for(self.a), before)
        self.assertEqual(self.tools.invoke('trace_mem', args)[1], '成功')
        self.assertEqual(self.memory.content_for(self.a), before.replace('fog tide', 'z' * 2000))
        self.assertEqual(self.tools.invoke('trace_mem', {'bucket_id': self.a, 'content': 'y' * 2100})[1], '成功')
        self.assertEqual(self.memory.content_for(self.a), 'y' * 2100)

    def test_peter_changing_what_lan_corrected_is_flagged_until_she_looks(self):
        self.native.panel_edit(self.a, {'content': 'Lan fixed this: on 11-06 fog tide.'})
        self.tools.invoke('recall', {'query': 'fog'}, None)
        self.assertEqual(self.tools.invoke('trace_mem', dict(bucket_id=self.a, content='on 11-06 fog tide, my way.'), lambda _: 'y')[1], '成功')
        item = self.native.sidecar.get(self.a)
        self.assertTrue(item['peter_after_lan'])
        self.native.panel_seen(self.a)
        item = self.native.sidecar.get(self.a)
        self.assertIsNone(item['peter_after_lan'])

    def test_a_version_over_size_limit_is_not_restored(self):
        self.tools.invoke('trace_mem', dict(bucket_id=self.a, content='on 11-06 something else entirely.'))
        versions = self.native.panel_versions(self.a)
        versions[0]['body'] = 'x' * (48 * 1024 + 1)
        self.native.panel_versions = lambda memory_id: versions
        ok, message = self.native.panel_restore_version(self.a, versions[0]['index'])
        self.assertFalse(ok)
        self.assertIn('没有恢复', message)

class SmallPieces(unittest.TestCase):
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
