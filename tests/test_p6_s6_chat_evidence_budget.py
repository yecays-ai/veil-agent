"""Ticket 461: S6 evidence gate — incremental chat index, bounded pages, wall-clock budget."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from veil.brain import learned_evidence as evidence
from veil.brain import relationship_base
from veil.brain.learned_context import LearnedContext


class ChatEvidenceIndexTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lc = LearnedContext(self.root, 'fake', {'file': 'learned-context.json'})
        self.lc.root.mkdir()
        self.chat = self.lc.root / 'chat.jsonl'

    def write_rows(self, rows):
        self.chat.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows),
                             encoding='utf-8')

    def user_row(self, mid, text, **extra):
        return {'id': mid, 'role': 'user', 'content': text, 'time': '2026-11-20T10:00:00+08:00', **extra}

    def test_incremental_parse_does_not_reparse_old_rows(self):
        self.write_rows([self.user_row('u%d' % i, '消息 %d' % i) for i in range(80)])
        self.lc._chat_user_index()
        state = self.lc._chat_state
        self.assertEqual(self.chat.stat().st_size, state['offset'])
        real = self.lc._apply_chat_row
        with patch.object(self.lc, '_apply_chat_row', wraps=real) as spy:
            with self.chat.open('a', encoding='utf-8') as handle:
                handle.write(json.dumps(self.user_row('new', '新追加的一条'), ensure_ascii=False) + '\n')
            self.lc._chat_user_index()
        self.assertEqual(1, spy.call_count)

    def test_bounded_cache_still_resolves_old_evidence_on_demand(self):
        self.write_rows([self.user_row('u%d' % i, '旧消息内容 %d' % i) for i in range(40)])
        with patch.object(evidence, 'CHAT_CACHE_LIMIT', 5):
            index = self.lc._chat_user_index()
        self.assertLessEqual(len(index), 5)
        self.assertNotIn('u0', index)
        info, status = self.lc._chat_lookup('u0')
        self.assertEqual('ok', status)
        self.assertEqual('旧消息内容 0', info['text'])
        self.assertEqual(('missing'), self.lc._chat_lookup('does-not-exist')[1])

    def test_same_size_rewrite_with_unchanged_mtime_never_hits_old_cache(self):
        self.write_rows([self.user_row('u1', '原始内容，稍后会被改写。')])
        self.lc._chat_user_index()
        old = self.chat.stat()
        data = self.chat.read_text(encoding='utf-8').replace('u1', 'u2')
        self.chat.write_text(data, encoding='utf-8')
        os.utime(self.chat, ns=(old.st_atime_ns, old.st_mtime_ns))
        index = self.lc._chat_user_index()
        self.assertNotIn('u1', index)
        self.assertIn('u2', index)
        self.assertEqual('missing', self.lc._chat_lookup('u1')[1])

    def test_deleted_log_is_missing_evidence_not_stale_cache(self):
        self.write_rows([self.user_row('u1', '会被删除。')])
        self.lc._chat_user_index()
        self.chat.unlink()
        self.assertEqual({}, self.lc._chat_user_index())
        self.assertEqual('missing', self.lc._chat_lookup('u1')[1])

    def test_evicted_yes_keeps_the_preceding_question(self):
        rows = [
            {'id': 'q1', 'role': 'assistant', 'content': '你喜欢喝茶吗？', 'time': '2026-11-20T09:00:00+08:00'},
            self.user_row('yes', '是的'),
        ]
        rows.extend(self.user_row('u%d' % i, '填充消息 %d' % i) for i in range(8))
        self.write_rows(rows)
        with patch.object(evidence, 'CHAT_CACHE_LIMIT', 2):
            index = self.lc._chat_user_index()
            self.assertNotIn('yes', index)
            info, status = self.lc._chat_lookup('yes')
        self.assertEqual('ok', status)
        self.assertEqual('你喜欢喝茶', info['confirmation_target'])
        self.assertEqual({'id': 'chat:q1', 'text': '你喜欢喝茶吗？'}, info['question'])

    def test_repeated_question_id_is_not_a_confirmation(self):
        self.write_rows([
            {'id': 'q1', 'role': 'assistant', 'content': '你喜欢喝茶吗？'},
            self.user_row('yes', '是的'),
            {'id': 'q1', 'role': 'assistant', 'content': '你喜欢喝茶吗？'},
            self.user_row('tail', '后面还有一条'),
        ])
        with patch.object(evidence, 'CHAT_CACHE_LIMIT', 1):
            self.lc._chat_user_index()
            info, status = self.lc._chat_lookup('yes')
        self.assertEqual('ok', status)
        self.assertNotIn('confirmation_target', info)
        self.assertNotIn('question', info)

    def test_duplicate_and_recalled_rows_are_never_evidence(self):
        self.write_rows([
            self.user_row('u1', '重复消息'),
            self.user_row('u1', '重复消息'),
            self.user_row('u2', '已召回消息', recalled=True),
        ])
        index = self.lc._chat_user_index()
        self.assertNotIn('u1', index)
        self.assertNotIn('u2', index)
        self.assertEqual('missing', self.lc._chat_lookup('u1')[1])
        info, status = self.lc._chat_lookup('u2')
        self.assertEqual('missing', status)
        self.assertIsNone(info)

    def test_seen_eviction_does_not_resurrect_a_duplicate_or_drop_a_unique_id(self):
        rows = [self.user_row('old-dup', '第一次出现')]
        rows.extend(self.user_row('u%d' % i, '唯一消息 %d' % i) for i in range(6))
        rows.append(self.user_row('old-dup', '淘汰之后又出现'))
        self.write_rows(rows)
        with patch.object(evidence, 'CHAT_SEEN_LIMIT', 3):
            index = self.lc._chat_user_index()
            self.assertNotIn('old-dup', index)
            self.assertEqual('missing', self.lc._chat_lookup('old-dup')[1])
            info, status = self.lc._chat_lookup('u0')
        self.assertEqual('ok', status)
        self.assertEqual('唯一消息 0', info['text'])

    def test_evicted_duplicate_id_stays_missing(self):
        self.write_rows([
            self.user_row('d1', '重复甲'),
            self.user_row('d1', '重复甲'),
            self.user_row('d2', '重复乙'),
            self.user_row('d2', '重复乙'),
            self.user_row('d1', '重复甲又来了'),
        ])
        with patch.object(evidence, 'CHAT_DUP_LIMIT', 1):
            index = self.lc._chat_user_index()
            self.assertNotIn('d1', index)
            self.assertNotIn('d2', index)
            self.assertEqual('missing', self.lc._chat_lookup('d1')[1])
            self.assertEqual('missing', self.lc._chat_lookup('d2')[1])


if __name__ == '__main__':
    unittest.main()
