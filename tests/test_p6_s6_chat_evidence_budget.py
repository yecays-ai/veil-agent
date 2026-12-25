"""Ticket 461: S6 evidence gate — single-pass read-only chat scan and wall-clock budget."""
import json
import os
import tempfile
import unittest
from pathlib import Path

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

    def test_same_size_rewrite_with_unchanged_mtime_never_hits_stale_data(self):
        self.write_rows([self.user_row('u1', '原始内容，稍后会被改写。')])
        self.lc._chat_user_index()
        old = self.chat.stat()
        data = self.chat.read_text(encoding='utf-8').replace('u1', 'u2')
        self.chat.write_text(data, encoding='utf-8')
        os.utime(self.chat, ns=(old.st_atime_ns, old.st_mtime_ns))
        index = self.lc._chat_user_index()
        self.assertNotIn('u1', index)
        self.assertIn('u2', index)
        self.assertEqual('missing', self.lc._chat_lookup('u1', chat_index=index)[1])

    def test_rejected_user_text_is_not_source_evidence(self):
        self.write_rows([self.user_row('u1', 'delivered'), self.user_row('u2', 'blocked', delivery_rejected='blocked')])
        index = self.lc._chat_user_index()
        self.assertEqual(set(index), {'u1'})
        self.assertEqual('missing', self.lc._chat_lookup('u2', chat_index=index)[1])

    def test_deleted_log_is_missing_evidence(self):
        self.write_rows([self.user_row('u1', '会被删除。')])
        self.lc._chat_user_index()
        self.chat.unlink()
        index = self.lc._chat_user_index()
        self.assertEqual({}, index)
        self.assertEqual('missing', self.lc._chat_lookup('u1', chat_index=index)[1])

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

    def test_torn_tail_line_and_expired_budget(self):
        self.chat.write_text(
            json.dumps(self.user_row('u1', '完整行'), ensure_ascii=False) + '\n'
            + json.dumps(self.user_row('u2', '未完成尾行'), ensure_ascii=False),
            encoding='utf-8',
        )
        index = self.lc._chat_user_index()
        self.assertIn('u1', index)
        self.assertNotIn('u2', index)
        self.assertEqual(self.lc._chat_user_index(ids={'u1', 'u2'}), index)

        class ExpiredBudget:
            def expired(self):
                return True

        self.assertIsNone(self.lc._chat_user_index(ExpiredBudget()))
        self.assertEqual((None, 'unavailable'), self.lc._chat_lookup('u1', ExpiredBudget()))


if __name__ == '__main__':
    unittest.main()
