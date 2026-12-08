"""Ticket 403: each model request is recorded, with tools, redaction and honest truncation flags."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from veil.system import request_snapshots


def tool(name, description='Do a thing.', parameters=None):
    return {'type': 'function', 'function': {'name': name, 'description': description,
                                             'parameters': parameters or {'type': 'object'}}}


class SnapshotBuildTests(unittest.TestCase):
    def test_s7_dynamic_context_titles_are_registered(self):
        self.assertEqual(request_snapshots.title_of('capability_state'), '当前可用能力')
        self.assertEqual(request_snapshots.title_of('p7.experience_hints'), '情境经验提示（P7）')

    def test_labels_images_redaction_and_tools(self):
        messages = [
            {'role': 'system', 'content': 'persona text'},
            {'role': 'user', 'content': [{'type': 'text', 'text': 'my api_key=sk-abcdefghijklmnop'},
                                         {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,xx'}}]},
        ]
        record = request_snapshots.build(messages, ['identity.persona', 'user'], request_id='r1', step=1,
                                         kind='chat', model='fake', estimated_tokens=10, cache_prefix=1,
                                         memory_ids=['m1'], tools=[tool('lookup')])
        self.assertEqual(record['blocks'][0]['title'], '角色 的人设')
        self.assertIn('[图片]', record['blocks'][1]['text'])
        self.assertNotIn('sk-abcdefghijklmnop', record['blocks'][1]['text'])
        self.assertIn('[已隐藏]', record['blocks'][1]['text'])
        self.assertEqual(record['redacted'], 1)
        self.assertEqual(record['tools'][0]['name'], 'lookup')
        self.assertTrue(record['complete'])
        self.assertEqual(record['cache_prefix'], 1)
        prefix_data = json.dumps(messages[:1], ensure_ascii=False, separators=(',', ':'), default=str)
        tools_data = json.dumps([tool('lookup')], ensure_ascii=False, separators=(',', ':'), default=str)
        self.assertEqual(record['cache_prefix_bytes'], len(prefix_data.encode('utf-8')))
        self.assertEqual(record['cache_prefix_sha256'],
                         hashlib.sha256(prefix_data.encode('utf-8')).hexdigest())
        self.assertEqual(record['module_chars']['identity.persona'], len('persona text'))
        self.assertEqual(record['tool_schema_sha256'],
                         hashlib.sha256(tools_data.encode('utf-8')).hexdigest())

    def test_snapshot_redaction_uses_diagnostics_rules_without_losing_chinese_keys(self):
        text, count = request_snapshots._redact(
            '原有[已隐藏] 密码：hunter2 https://user:pass@example.test/?token=sample')
        self.assertEqual(count, 3)
        for secret in ('hunter2', 'user:pass', 'sample'):
            self.assertNotIn(secret, text)

    def test_counted_redaction_preserves_placeholders_and_counts_replacements(self):
        text = '登录密码：示例值 login_password=fixture-value 已过处理密码：[已隐藏]'
        redacted, count = request_snapshots._redact(text)
        self.assertEqual((redacted, count), ('登录密码：[已隐藏] login_password=[已隐藏] 已过处理密码：[已隐藏]', 2))
        self.assertEqual(request_snapshots._redact(redacted), (redacted, 0))

    def test_literal_marker_does_not_hide_a_new_redaction_from_the_count(self):
        text = '密码：fixture-value[已隐藏]'
        self.assertEqual(request_snapshots._redact(text), ('密码：[已隐藏]', 1))

    def test_truncation_is_recorded(self):
        size = request_snapshots.BLOCK_CHARS + 1
        record = request_snapshots.build([{'role': 'system', 'content': 'x' * size}], ['history'],
                                         request_id='r1', kind='chat', model='fake')
        self.assertTrue(record['blocks'][0]['truncated'])
        self.assertFalse(record['complete'])
        self.assertEqual(record['truncated_blocks'], 1)
        self.assertIn('以下省略', record['blocks'][0]['text'])
        self.assertEqual(record['blocks'][0]['original_chars'], size)
        self.assertEqual(record['blocks'][0]['bytes'], size)

    def test_long_module_is_readable_in_full_within_existing_request_ceiling(self):
        text = 'Fictional memory. ' * 2000
        record = request_snapshots.build([{'role': 'system', 'content': text}], ['memory.learned'],
                                         request_id='long', kind='chat', model='fake')
        self.assertEqual(record['blocks'][0]['text'], text)
        self.assertTrue(record['complete'])

    def test_changes_use_full_sent_content_and_keep_facts_readonly(self):
        before = request_snapshots.build([
            {'role': 'system', 'content': 'x' * request_snapshots.BLOCK_CHARS + 'old'},
            {'role': 'system', 'content': 'removed'},
        ], ['memory.learned', 'background'], request_id='before', kind='chat', model='fake')
        after = request_snapshots.build([
            {'role': 'system', 'content': 'x' * request_snapshots.BLOCK_CHARS + 'new'},
            {'role': 'system', 'content': 'added'},
        ], ['memory.learned', 'tool_result'], request_id='after', kind='chat', model='fake')
        diff = request_snapshots.comparison(after, before)
        self.assertEqual(diff['changes'], ['变化', '新增'])
        self.assertEqual(diff['removed'], ['背景资料（本轮命中）'])
        self.assertIsNone(after['blocks'][0]['instruction_id'])
        self.assertIsNone(after['blocks'][1]['instruction_id'])
        self.assertIn('Brain', after['blocks'][0]['source'])

    def test_oversize_tools_are_marked_incomplete(self):
        big = {'type': 'object', 'properties': {'a': {'type': 'string', 'description': 'x' * 70000}}}
        record = request_snapshots.build([{'role': 'user', 'content': 'x'}], ['user'], request_id='r1',
                                         kind='chat', model='fake', tools=[tool('one', parameters=big),
                                                                           tool('two', parameters=big)])
        self.assertFalse(record['tools_complete'])
        self.assertFalse(record['complete'])


class SnapshotStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def save(self, request_id, step=1, kind='chat', message_ids=(), sent=True):
        record = request_snapshots.build([{'role': 'user', 'content': request_id}], ['user'],
                                         request_id=request_id, step=step, kind=kind, model='fake',
                                         message_ids=message_ids, sent=sent)
        request_snapshots.save(self.root, 'role', record)
        return record

    def test_steps_are_kept_together(self):
        self.save('r1', 1, message_ids=['m1'])
        self.save('r1', 2)
        self.save('r2', 1)
        bundle = request_snapshots.for_request(self.root, 'role', 'r1')
        self.assertEqual([row['step'] for row in bundle['steps']], [1, 2])
        self.assertEqual(bundle['steps'][-1]['step'], 2)
        self.assertEqual(bundle['steps'][0]['step'], 1)

    def test_recent_groups_by_request(self):
        self.save('r1', 1)
        self.save('r1', 2)
        self.save('r2', 1)
        rows = request_snapshots.recent(self.root, 'role')
        self.assertEqual([row['request_id'] for row in rows], ['r2', 'r1'])
        self.assertEqual(rows[1]['steps'], 2)
        # Reaching the request limit must not cut off the last request's other steps.
        self.assertEqual(request_snapshots.recent(self.root, 'role', limit=2)[1]['steps'], 2)

    def test_previous_request_uses_same_kind_and_all_steps_within_one_second(self):
        before = self.save('before', 1)
        final = self.save('before', 2)
        self.save('wake', 1, kind='autonomy')
        current = self.save('current', 1)
        directory = request_snapshots.folder(self.root, 'role')
        for index, name in enumerate(['before.01.json', 'before.02.json', 'wake.01.json', 'current.01.json']):
            os.utime(directory / name, ns=(1000000000 + index * 1000000,) * 2)
        previous = request_snapshots.previous_request(self.root, 'role', current)
        self.assertEqual(previous['step'], 2)
        self.assertEqual(previous['request_id'], before['request_id'])
        self.assertEqual(previous, final)

    def test_previous_request_skips_a_file_removed_while_listing(self):
        before = self.save('before', 1)
        self.save('dust', 1)
        current = self.save('current', 1)
        directory = request_snapshots.folder(self.root, 'role')
        for index, name in enumerate(['before.01.json', 'dust.01.json', 'current.01.json']):
            os.utime(directory / name, ns=(1000000000 + index * 1000000,) * 2)
        original = Path.stat

        def removed(path, *args, **kwargs):
            if path.name == 'dust.01.json':
                raise FileNotFoundError(str(path))
            return original(path, *args, **kwargs)

        with mock.patch.object(Path, 'stat', removed):
            previous = request_snapshots.previous_request(self.root, 'role', current)
        self.assertEqual(previous['request_id'], before['request_id'])

    def test_prune_keeps_newest_requests(self):
        for index in range(request_snapshots.KEEP_REQUESTS + 5):
            self.save('r%03d' % index, 1)
            self.save('r%03d' % index, 2)
        names = {path.name for path in request_snapshots.folder(self.root, 'role').glob('*.json')}
        self.assertEqual(len(names), request_snapshots.KEEP_REQUESTS * 2)
        self.assertIn('r%03d.01.json' % (request_snapshots.KEEP_REQUESTS + 4), names)
        self.assertNotIn('r000.01.json', names)

    def test_preflight_snapshot_is_not_counted_as_a_model_call(self):
        self.save('r1', 1, sent=False)
        self.save('r1', 2, sent=True)
        bundle = request_snapshots.for_request(self.root, 'role', 'r1')
        self.assertEqual([row['step'] for row in bundle['steps']], [2])
        full = request_snapshots.for_request(self.root, 'role', 'r1', include_unsent=True)
        self.assertEqual([row['step'] for row in full['steps']], [1, 2])
        self.assertFalse(full['steps'][0]['sent'])
        rows = request_snapshots.recent(self.root, 'role')
        self.assertEqual(rows[0]['steps'], 1)
        self.assertEqual(rows[0]['unsent'], 1)

    def test_legacy_record_without_sent_is_still_a_real_call(self):
        record = request_snapshots.build([{'role': 'user', 'content': 'old'}], ['user'],
                                         request_id='legacy', step=1, kind='chat', model='fake')
        record.pop('sent', None)
        request_snapshots.save(self.root, 'role', record)
        rows = request_snapshots.recent(self.root, 'role')
        self.assertEqual(rows[0]['steps'], 1)
        self.assertEqual(rows[0]['unsent'], 0)
        bundle = request_snapshots.for_request(self.root, 'role', 'legacy')
        self.assertEqual(len(bundle['steps']), 1)

    def test_unsafe_request_id_is_refused(self):
        self.assertIsNone(request_snapshots.for_request(self.root, 'role', '../secret'))

    def test_tool_facts_block_has_title_and_source(self):
        record = request_snapshots.build(
            [{'role': 'system', 'content': 'Recent program-confirmed tool actions'}],
            ['tool_facts'],
            request_id='facts1',
            step=1,
            kind='chat',
            model='fake',
        )
        block = record['blocks'][0]
        self.assertEqual(block['label'], 'tool_facts')
        self.assertEqual(block['title'], '最近工具执行事实')
        self.assertIn('tools.jsonl', block['source'])


if __name__ == '__main__':
    unittest.main()
