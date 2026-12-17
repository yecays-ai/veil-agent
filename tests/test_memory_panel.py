import json
import unittest

from veil.brain.memory_native import parse_frontmatter
import test_native_memory

PARCEL = """---
activation_count: 0
created: '2026-10-27T13:00:56+08:00'
domain:
- 数字
- 人际
id: ed5d0ae68f8a
importance: 5
tags:
- parcel counter
- 菜鸟发货平台
title: Built her a parcel counter (180 boxes, one page)
type: dynamic
why_remembered: It''s the first thing I've made for the ugly part of her day
  rather than the fun part.
---

I built her a parcel counter.
"""


class FrontmatterTests(unittest.TestCase):
    def test_lists_quotes_and_wrapped_scalars(self):
        meta, body = parse_frontmatter(PARCEL)
        self.assertEqual(meta['created'], '2026-10-27T13:00:56+08:00')
        self.assertEqual(meta['domain'], ['数字', '人际'])
        self.assertEqual(meta['tags'], ['parcel counter', '菜鸟发货平台'])
        self.assertEqual(meta['why_remembered'],
                         "It''s the first thing I've made for the ugly part of her day rather than the fun part.")
        self.assertEqual(meta['title'], 'Built her a parcel counter (180 boxes, one page)')
        self.assertEqual(body.strip(), 'I built her a parcel counter.')

    def test_quoted_wrapped_scalar_is_unquoted_once_joined(self):
        meta, _ = parse_frontmatter("---\nwhy_remembered: 'It''s long\n  and wrapped'\n---\nbody")
        self.assertEqual(meta['why_remembered'], "It's long and wrapped")


class MemoryPanelTests(unittest.TestCase):
    setUp = test_native_memory.MemoryToolGuardTests.setUp

    def native(self):
        return self.tools.native

    def write(self, key, created, title, tags='[]', extra=''):
        raw = f"---\nid: {key}\ncreated: '{created}'\ntitle: {title}\ntags: {tags}\n{extra}---\nbody of {key}\n"
        test_native_memory._seed_brain_md(self.memory, key, raw)

    def test_catalog_reports_a_status_line(self):
        from contextlib import closing
        from veil.brain.storage import brain_events, brain_writer

        self.write('stat001', '2026-10-20T10:00:00+08:00', 'First')
        self.write('stat002', '2026-10-21T10:00:00+08:00', 'Second')
        with closing(brain_writer.connect_write(self.memory.brain_authority.db_path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            brain_events.upsert_event(db, {'event_id': 'event-001', 'memory_id': 'stat002',
                                          'title': 'Second'}, commit=False, ensure=False)
            brain_writer.apply_digest(db)
        text, state, _ = self.native().invoke('memory_catalog', {})
        self.assertEqual(state, '成功')
        data = json.loads(text)
        self.assertIn('stats', data)
        self.assertIn('memories', data['stats'])
        self.assertIn('1 events', data['stats'])

    def test_confirmed_delete_can_retry_on_the_memory_panel(self):
        from unittest.mock import patch
        native = self.tools.native
        with patch('veil.brain.storage.brain_writer.hard_delete', side_effect=RuntimeError('fictional failure')):
            self.assertFalse(native.panel_delete('mem001')[0])
        self.assertFalse(self.memory.refresh_visibility('mem001'))
        self.assertTrue(native.panel_delete('mem001')[0])
        self.assertTrue(self.memory.deleted_for('mem001'))

    def test_lan_edit_goes_through_archived_trace(self):
        ok, message = self.native().panel_edit('mem001', {'content': 'corrected by Lan'})
        self.assertTrue(ok, message)
        self.assertEqual(self.memory.content_for('mem001', refresh=True), 'corrected by Lan')
        version = self.memory._brain_read(lambda r: r.versions('mem001'))[-1]
        self.assertIn('old memory body', version['old_content'])
        self.assertIn('用户 edited', version['operation_reason'])

    def test_edit_rejects_unknown_fields_empty_text_and_missing_memory(self):
        native = self.native()
        self.assertFalse(native.panel_edit('mem001', {'tags': 'x'})[0])
        self.assertFalse(native.panel_edit('mem001', {'content': '  '})[0])
        self.assertFalse(native.panel_edit('mem001', {'content': 'x' * 5000})[0])
        self.assertFalse(native.panel_edit('missing', {'content': 'x'})[0])
        self.assertEqual(self.memory.content_for('mem001', refresh=True).strip(), 'old memory body')

    def test_lan_delete_erases_the_memory_from_brain(self):
        ok, message = self.native().panel_delete('mem001')
        self.assertTrue(ok, message)
        self.assertTrue(self.memory.is_hidden('mem001'))
        self.assertIsNone(self.memory.content_for('mem001', refresh=True))
        self.assertFalse(self.native().panel_delete('mem001')[0])


if __name__ == '__main__':
    unittest.main()
