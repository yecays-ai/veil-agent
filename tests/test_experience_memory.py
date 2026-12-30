"""Tests for Stage 1 zero-LLM ExperienceMemory: recent active context, Dream chat discovery, and legacy draft scrubbing."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

from veil.brain.experience_memory import (
    BACKFILL,
    ExperienceMemory,
    chat_source_guard,
    chat_source_version,
    cursor,
    erase_experience_drafts,
    load_settings,
    stale_chat_drafts,
    visible_chat,
)
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.core.veil_agent import Budget, Character, Store

DAY1 = '2026-11-12'
PROVIDER = {
    'model': 'fake',
    'max_input_tokens': 60000,
    'input_cny_per_million': 2,
    'output_cny_per_million': 8,
    'cached_input_cny_per_million': 1,
}


def row(day, clock, role, content, number, **extra):
    return {
        'time': f'{day}T{clock}:00+08:00',
        'role': role,
        'content': content,
        'message_id': f'{day[-2:]}-{number}',
        **extra,
    }


class ExperienceMemoryStage1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'data')
        self.now = datetime.fromisoformat(f'{DAY1}T18:00:00+08:00')
        self.budget = Budget(self.store, clock=lambda: self.now.isoformat())
        self.cfg = Character(
            'fake', 'Peter', 'persona', 20, 1024, PROVIDER, 'fake',
            {'mode': 'native', 'events': {'enabled': True}},
        )
        self.model = Mock(side_effect=AssertionError('Daytime experience model must never be called'))
        self.memory = Memory(self.cfg, self.store, self.budget, self.model)
        self.memory.embedder = lambda: None
        self.addCleanup(self.memory.__exit__, None, None, None)
        self.native = NativeMemoryTools(self.memory, 8192, model=self.model)
        self.chat_path = 'fake/chat.jsonl'
        self.experience = ExperienceMemory(
            self.cfg, self.store, self.budget, self.memory, load_settings({'enabled': True, 'recent_days': 7, 'recent_chars': 2000}),
        )

    def test_unreadable_chat_is_not_reported_as_healthy(self):
        self.experience.pending_chat = Mock(side_effect=OSError('unreadable'))
        with self.assertLogs('veil.brain.experience_memory', level='WARNING'):
            status = self.experience.status()
        self.assertFalse(status['available'])
        self.assertIsNone(status['pending_chat'])

    def test_enabled_switch_persists_across_instances(self):
        self.assertTrue(self.experience.enabled())
        self.assertFalse(self.experience.set_enabled(False))
        reopened = ExperienceMemory(
            self.cfg, self.store, self.budget, self.memory, load_settings({'enabled': True}),
        )
        self.assertFalse(reopened.enabled())
        self.assertIsNone(reopened.context())
        self.assertEqual(reopened.pending_chat(), ([], set()))
        self.assertTrue(reopened.set_enabled(True))
        self.assertTrue(self.experience.enabled())

    def test_context_reads_recent_active_memories_with_memory_id_and_marks_surfaced(self):
        out1, state1, _ = self.native.invoke('hold', {
            'title': '订了猫贴纸',
            'content': '兰兰在网上订了三张小猫防水贴纸。',
        })
        self.assertEqual(state1, '成功', out1)
        self.memory.surfaced_versions.clear()

        entries = []
        ctx = self.experience.context(entries=entries, read_tool='read_memory')
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx['role'], 'system')
        self.assertEqual(len(entries), 1)
        mid = entries[0]['id']
        self.assertIn(f'[memory_id:{mid}] 订了猫贴纸: 兰兰在网上订了三张小猫防水贴纸。', ctx['content'])
        self.assertNotIn(mid, self.memory.surfaced_versions)
        self.memory.context('', include_opening=False)
        self.memory.bind_recall_request('recent')
        self.memory.stage_recall_attempt([], 'recent', ctx, entries)
        self.memory.receive_recall('recent')
        self.assertNotIn(mid, self.memory.surfaced_versions)
        self.memory.stage_recall_attempt([ctx], 'recent', ctx, entries)
        self.memory.receive_recall('recent')
        self.assertTrue(self.memory.surfaced_versions[mid])
        self.model.assert_not_called()

        # Archived memories are excluded from recent experience context.
        self.assertTrue(self.native.panel_archive(mid)[0])
        self.assertIsNone(self.experience.context())

    def test_context_truncates_long_memory_with_read_pointer_without_full_revision(self):
        long_body = '第一段发生了很久以前的事。' + ('中间经过很长。' * 120) + '最后我们达成了共识。'
        self.native.invoke('hold', {'title': '长经历', 'content': long_body})
        self.memory.surfaced_versions.clear()
        short_exp = ExperienceMemory(
            self.cfg, self.store, self.budget, self.memory, load_settings({'enabled': True, 'recent_days': 7, 'recent_chars': 220}),
        )
        entries = []
        ctx = short_exp.context(entries=entries, read_tool='read_memory')
        self.assertIsNotNone(ctx)
        mid = entries[0]['id']
        self.assertIn(f'read_memory with memory_id "{mid}"', ctx['content'])
        # Truncated preview marks visibility (empty string), not full-body revision.
        self.assertEqual(entries[0]['revision'], '')
        self.assertNotIn(mid, self.memory.surfaced_versions)

    def test_pending_chat_reuses_chat_jsonl_and_legacy_cursor_with_version_tracking(self):
        rows = [
            row('2026-11-05', '10:00', 'user', '很久以前的聊天', 'old'),
            row('2026-11-11', '10:00', 'user', '昨天聊了贴纸', 'y1'),
            row('2026-11-11', '10:02', 'assistant', '我记下来了', 'y2'),
            row(DAY1, '11:00', 'user', '今天又聊了晚饭', 't1'),
            row(DAY1, '11:05', 'user', '已撤回消息', 'recalled', recalled=True),
            row(DAY1, '11:06', 'user', '虚拟卡片', 'vc', virtual_card=True),
        ]
        for r in rows:
            self.store.append(self.chat_path, r)

        # Without legacy cursor, 3-day backfill skips 2026-11-05 and keeps 11-11 + 11-12 visible rows.
        pending, active = self.experience.pending_chat()
        self.assertEqual([item['id'] for item in pending], ['11-y1', '11-y2', '12-t1'])
        self.assertEqual(active, {'11-y1', '11-y2', '12-t1'})

        # With legacy experience-memory.jsonl checkpoint cursor through 11-y2, only 12-t1 remains pending.
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'checkpoint',
            'through_message_id': '11-y2',
            'through_position': 3,
            'time': f'{DAY1}T00:00:00+08:00',
        })
        pending2, active2 = self.experience.pending_chat()
        self.assertEqual([item['id'] for item in pending2], ['12-t1'])
        self.assertEqual(active2, {'12-t1'})

        # Marking processed_chat with exact version clears pending; editing message re-surfaces it.
        processed = {'12-t1': pending2[0]['version'][:16]}
        self.store.replace('fake/cognitive-consolidation-state.json', {'processed_chat': processed})
        self.assertEqual(self.experience.pending_chat()[0], [])

        all_rows = self.store.read(self.chat_path)
        for item in all_rows:
            if item.get('message_id') == '12-t1':
                item['content'] = '今天又聊了晚饭（补充：还买了甜点）'
                item['edited_at'] = f'{DAY1}T12:00:00+08:00'
        (self.store.root / self.chat_path).write_text(
            '\n'.join(json.dumps(r, ensure_ascii=False) for r in all_rows) + '\n',
            encoding='utf-8',
        )
        self.store = Store(self.root / 'data')
        self.experience.store = self.store
        pending3, _ = self.experience.pending_chat()
        self.assertEqual([item['id'] for item in pending3], ['12-t1'])
        self.assertEqual(self.experience.status()['pending_chat'], 1)

    def test_cursor_handles_start_event_and_anchor_fallback(self):
        rows = [
            row('2026-11-01', '10:00', 'user', 'early', 'm1'),
            row('2026-11-10', '10:00', 'user', 'anchor', 'm2'),
            row('2026-11-12', '10:00', 'user', 'recent', 'm3'),
        ]
        # Anchor fallback when through_message_id is missing
        pos = cursor(rows, [{'kind': 'checkpoint', 'through_message_id': 'gone', 'through_anchors': ['10-m2']}], self.now)
        self.assertEqual(pos, 2)
        # Start event uses 3-day backfill relative to start time
        start_pos = cursor(rows, [{'kind': 'start', 'time': '2026-11-12T00:00:00+08:00'}], self.now)
        self.assertEqual(start_pos, 1)
        self.assertEqual(BACKFILL, timedelta(days=3))

    def test_stale_chat_drafts_and_guard_detect_edited_or_recalled_chat(self):
        r1 = row(DAY1, '10:00', 'user', '原始内容', 'm1')
        self.store.append(self.chat_path, r1)
        vis = {r['id']: r for r in visible_chat(self.store.read(self.chat_path))}
        ver = chat_source_version({k: v['version'] for k, v in vis.items()}, ['12-m1'])
        guard = chat_source_guard(self.memory, None, message_ids=['12-m1'], saved_at=f'{DAY1}T10:05:00+08:00')
        self.assertTrue(guard())
        draft = ('e1', 's1', 'mem1', None, {'source': {'message_ids': ['12-m1'], 'version': ver}})
        self.assertEqual(list(stale_chat_drafts(self.memory, [draft])), [])

        # Edit message -> stale & guard rejects
        r1_edited = {**r1, 'content': '改过的内容', 'edited_at': f'{DAY1}T10:10:00+08:00'}
        (self.store.root / self.chat_path).write_text(json.dumps(r1_edited, ensure_ascii=False) + '\n', encoding='utf-8')
        self.memory.store = Store(self.root / 'data')
        self.assertEqual(len(list(stale_chat_drafts(self.memory, [draft]))), 1)
        self.assertFalse(guard())

    def test_erase_experience_drafts_scrubs_target_only_across_legacy_ledgers(self):
        ledger = self.store.root / 'fake' / 'experience-memory.jsonl'
        failures = self.store.root / 'fake' / 'experience-memory-failures.jsonl'
        self.store.append('fake/experience-memory.jsonl', {
            'kind': 'manual-review',
            'items': [
                {'id': 'mem-secret', 'draft': 'SECRET_TEXT'},
                {'id': 'mem-keep', 'draft': 'KEEP_TEXT'},
            ],
        })
        self.store.append('fake/experience-memory-failures.jsonl', {
            'kind': 'entry', 'id': 'mem-secret', 'draft': 'SECRET_TEXT',
        })
        erase_experience_drafts(self.store, 'fake', 'mem-secret')
        self.assertNotIn('SECRET_TEXT', ledger.read_text(encoding='utf-8'))
        self.assertNotIn('SECRET_TEXT', failures.read_text(encoding='utf-8'))
        self.assertIn('KEEP_TEXT', ledger.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
