import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

from veil.server.activity_view import live_context, tool_activity_snapshot
from veil.tools.tool_activity import nowhere_activity_metadata
from veil.tools.tool_facts import safe_tool_activity_detail
from veil.core.veil_agent import Store
from veil.server.web_agent import Hub


class ActivityMonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'data')
        self.hub = Hub('Test', SimpleNamespace(enabled=lambda: True))
        self.hub.chat = SimpleNamespace(store=self.store, cfg=SimpleNamespace(id='test'))

    def tearDown(self):
        self.temp.cleanup()

    def test_only_visible_calls_render_details_but_inventory_counts_whole_tail(self):
        for i in range(4):
            self.store.append('test/tools.jsonl', {'call_id': str(i), 'tool': 'read_notes',
                              'state': '成功', 'detail': str(i)})
        with patch('veil.server.activity_view.safe_tool_activity_detail', wraps=safe_tool_activity_detail) as render:
            rows, counts = tool_activity_snapshot(self.hub, limit=2)
        self.assertEqual([r['detail'] for r in rows], ['2', '3'])
        self.assertEqual(render.call_count, 2)
        self.assertEqual(counts['read_notes'], 4)

    def test_started_and_finished_rows_become_one_live_record(self):
        path = 'test/tools.jsonl'
        self.store.append(path, {'request_id': 'r1', 'call_id': 'r1:0:c1', 'tool': 'read_notes',
                                 'path': 'lab/notes.md', 'state': '进行中',
                                 'time': '2026-10-25T12:00:01+00:00'})
        running = tool_activity_snapshot(self.hub)[0]
        self.assertEqual(len(running), 1)
        self.assertEqual(running[0]['state'], '进行中')
        self.store.append(path, {'request_id': 'r1', 'call_id': 'r1:0:c1', 'tool': 'read_notes',
                                 'path': 'lab/notes.md', 'state': '成功', 'detail': '读取成功',
                                 'result_state': '已截断',
                                 'time': '2026-10-25T12:00:02+00:00'})
        finished = tool_activity_snapshot(self.hub)[0]
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0]['state'], '成功')
        self.assertEqual(finished[0]['result_state'], '已截断')
        self.assertEqual(finished[0]['started_at'], '2026-10-25T12:00:01+00:00')
        self.assertEqual(finished[0]['finished_at'], '2026-10-25T12:00:02+00:00')

    def test_shortening_a_past_result_does_not_count_as_a_second_call(self):
        row = dict(request_id='r', call_id='r:1:c', tool='read_notes', state='成功', path='a.txt')
        self.store.append('test/tools.jsonl', dict(row, detail='original', time='2026-10-25T12:00:02+00:00'))
        self.store.append('test/tools.jsonl', dict(row, detail='shortened', time='2026-10-25T12:05:00+00:00', result_state='已截断'))
        activity, counts = tool_activity_snapshot(self.hub)
        self.assertEqual(counts['read_notes'], 1)
        self.assertEqual(activity[0]['result_state'], '已截断')
        self.assertEqual(activity[0]['detail'], 'original')
        self.assertEqual(activity[0]['finished_at'], '2026-10-25T12:00:02+00:00')
        from veil.core.facts import activity_view
        completed = activity_view({'result': '完成', 'tools': [dict(row, result_state='结果过长')]})
        self.assertEqual(completed['result'], '完成')

    def test_interrupted_write_matches_diagnostics_without_hiding_a_live_call(self):
        from veil.tools.tool_facts import unresolved_foreground_actions
        row = dict(request_id='r', call_id='c', tool='scribble', side_effect=True, state='进行中', path='n.txt')
        self.store.append('test/tools.jsonl', row)
        self.hub.chat.turn = SimpleNamespace(request_id='r')
        self.hub.busy = True
        self.assertEqual(tool_activity_snapshot(self.hub)[0][0]['state'], '进行中')
        self.hub.busy = False
        self.assertEqual(tool_activity_snapshot(self.hub)[0][0]['state'], '结果未确认')
        self.assertEqual([r['call_id'] for r in unresolved_foreground_actions(self.store, 'test')], ['c'])
        self.store.append('test/tools.jsonl', dict(row, state='成功'))
        self.assertFalse(list(unresolved_foreground_actions(self.store, 'test')))

    def test_source_and_category_come_from_real_ledger_fields(self):
        self.store.append('test/tools.jsonl', {'request_id': 'r2', 'call_id': 'r2:0:m1', 'tool': 'hold',
                          'path': '新建记忆', 'state': '成功', 'autonomy_run_id': 'wake-1',
                          'time': '2026-10-25T12:01:00+00:00'})
        item = tool_activity_snapshot(self.hub)[0][0]
        self.assertEqual(item['source'], '自主活动')
        self.assertEqual(item['category'], 'memory')
        self.store.append('test/tools.jsonl', {'request_id': 'r3', 'call_id': 'timeline', 'tool': 'memory_timeline',
                                                'state': '成功', 'time': '2026-10-25T12:02:00+00:00'})
        items, _ = tool_activity_snapshot(self.hub)
        self.assertEqual(next(row['category'] for row in items if row['call_id'] == 'timeline'), 'memory')

    def test_only_confirmed_nowhere_saves_record_the_submitted_quote(self):
        def metadata(tool, state='成功', saved=True, text='A fictional quote'):
            return nowhere_activity_metadata(
                'mcp__nowhere__' + tool, {'text': text},
                {'data': {'saved': saved}}, state)

        self.assertEqual(metadata('say'), {'tool_input': 'A fictional quote'})
        self.assertEqual(metadata('say', text='x' * 501), {
            'tool_input': 'x' * 500, 'tool_input_truncated': True})
        for tool, state, saved in [('say', '成功', False), ('say', '失败', True), ('quotes', '成功', True)]:
            with self.subTest(tool=tool, state=state, saved=saved):
                self.assertEqual(metadata(tool, state, saved), {})

    def test_activity_projection_keeps_optional_say_input_role_scoped(self):
        self.store.append('test/tools.jsonl', {'request_id': 'r3', 'call_id': 'r3:0:say',
            'tool': 'quote_alias', 'path': 'quote_alias', 'state': '成功',
            'detail': '{"data":{"saved":true}}',
            'canonical_tool': 'mcp__nowhere__say', 'tool_input': 'A fictional quote',
            'autonomy_run_id': 'wake-3', 'time': '2026-10-31T12:03:00+00:00'})
        self.store.append('peter/tools.jsonl', {'request_id': 'other', 'call_id': 'private',
            'tool': 'mcp__nowhere__say', 'state': '成功', 'tool_input': 'other role text'})
        rows = tool_activity_snapshot(self.hub)[0]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['tool_input'], 'A fictional quote')
        self.assertEqual(rows[0]['tool'], 'mcp__nowhere__say')
        self.assertNotIn('quote_alias', str(rows[0]))
        self.assertEqual(rows[0]['source'], '自主活动')

    def test_redaction_of_secrets_in_current_and_legacy_tool_receipts(self):
        cases = [
            ('api_key=secret-value password: hunter2 bearer abcdefghijklmnop',
             ('secret-value', 'hunter2', 'abcdefghijklmnop')),
            ('api_key is AABBCCDDEEFF', ('AABBCCDDEEFF',)),
            ('api_key is abcd efgh', ('abcd', 'efgh')),
            ('Authorization: Bearer fictional-token-value', ('fictional-token-value',)),
            ({'password': 'hunter2', 'nested': {'client_secret': 'secret-value'}}, ('hunter2', 'secret-value')),
            ('{"password":"hunter2","nested":{"refresh_token":"token-value"}}', ('hunter2', 'token-value')),
        ]
        for value, secrets in cases:
            detail = safe_tool_activity_detail(value)
            self.assertIn('[已隐藏]', detail)
            for secret in secrets:
                self.assertNotIn(secret, detail)
        ordinary = 'authorization is required to access the API'
        self.assertEqual(safe_tool_activity_detail(ordinary), ordinary)

        self.store.append('test/tools.jsonl', {'call_id': 'old', 'tool': 'read_text_file',
            'path': 'lab/notes.md', 'state': '成功', 'detail': '{"password":"hunter2"}'})
        item = tool_activity_snapshot(self.hub)[0][0]
        self.assertEqual(item['tool'], 'read_notes')
        self.assertNotIn('hunter2', item['detail'])

    def test_workspace_shares_ledger_read_and_refreshes_counts_without_new_context_log(self):
        path = 'test/tools.jsonl'
        self.store.append('test/context-log.jsonl', {'request_id': 'req'})
        self.hub.chat.tool_inventory_snapshot = {'rows': [{'name': 'read_notes', 'tool': 'read_notes'}]}
        calls = []
        original = self.store.read_tail
        self.store.read_tail = lambda name, limit: calls.append((name, limit)) or original(name, limit)
        for index in range(2):
            self.store.append(path, {'call_id': str(index), 'tool': 'read_notes',
                                     'path': 'lab/a.md', 'state': '成功'})
            snapshot = tool_activity_snapshot(self.hub)
            view = live_context(self.hub, snapshot)
            self.assertEqual(len(snapshot[0]), index + 1)
            self.assertIs(tool_activity_snapshot(self.hub), snapshot)
            self.assertEqual(view['tool_inventory']['rows'][0]['recent_calls'], index + 1)
        self.assertEqual([call for call in calls if call[0] == path], [(path, 6000)] * 2)

    def test_store_read_tail_parses_only_the_requested_recent_records(self):
        path = self.store.root / 'test' / 'tools.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('not-json\n{"n":1}\n{"n":2}\n', encoding='utf-8')
        self.assertEqual(self.store.read_tail('test/tools.jsonl', 2), [{'n': 1}, {'n': 2}])


if __name__ == '__main__':
    unittest.main()
