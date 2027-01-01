import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_brain_writer import edit_seed
from test_memory_363 import Fixture

from tests.chat_fixture import record_fixture
from veil.brain.event_memory import EventMemory
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.brain.storage import brain_events, brain_read, brain_writer, veil_brain
from veil.brain.storage.primitives import split_frontmatter
from veil.core.veil_agent import Chat, RequestFailed, Store, pending_deletion_context
from veil.tools.tool_access import permitted_tools


def fixture_memory_ids(memory):
    return memory._brain_read(lambda r: {row[0]: True for row in r.connection.execute(
        'SELECT id FROM memories WHERE is_deleted=0 AND is_tombstone=0')}, default={})


def fixture_event_append(memory, name, row):
    events = EventMemory(memory)
    if name in ('events', 'event-stages'):
        write = brain_events.upsert_event if name == 'events' else brain_events.upsert_stage
        memory.brain_authority.write_event_rows(lambda db: write(db, row))
    else:
        events.append_ledger(name, row)


def fixture_event_read(memory, name):
    events = EventMemory(memory)
    if name in ('events', 'event-stages'):
        return events.read_events(name)
    return events.read_ledger(name)


def _seed_brain_md(memory, key, raw, bucket='dynamic'):
    meta, body = veil_brain.parse_frontmatter(raw)
    title = meta.get('title') or key
    mtype = meta.get('type') or ('archived' if bucket == 'archive' else 'dynamic')
    hidden = (mtype in ('i', 'self', 'letter', 'plan', 'unknown') or meta.get('source_tool') == 'letter'
              or '__letter__' in meta.get('tags', ()) or meta.get('original_type') == 'self')
    header = raw.split('---', 2)[1] if meta else ''
    with closing(sqlite3.connect(memory.brain_authority.db_path)) as db, db:
        db.execute(
            'INSERT OR REPLACE INTO memories(id,bucket,file_rel,title,name,body,body_sha256,'
            'raw_markdown,raw_sha256,frontmatter_raw,frontmatter_json,created,importance,pinned,'
            'type,is_hidden,is_deleted,dont_surface,extra_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (key, bucket, f'{bucket}/{key}.md', title, title, body, brain_writer._sha(body),
             ("".join(split_frontmatter(raw)[:-1]).encode("utf-8") if split_frontmatter(raw) else b""), brain_writer._sha(raw), header, json.dumps(meta, ensure_ascii=False),
             meta.get('created', ''), int(meta.get('importance') or 5), meta.get('pinned') == 'true',
             mtype, hidden, 'deleted_at' in meta, meta.get('dont_surface') == 'true', '{}'))
        brain_writer.refresh_digest(db)


class NativeMemoryTests(Fixture):
    def setUp(self):
        super().setUp()
        self.native.max_result_bytes = 200
        self.output = []

    def character(self):
        cfg = super().character()
        return replace(cfg, tools={**cfg.tools, 'max_result_bytes': 200})

    def test_catalog_pages_and_exact_read_preserve_current_unicode_text(self):
        native = self.native
        native.max_result_bytes = 800
        originals = {}
        for i in range(8):
            key = f'm{i:03}'
            raw = f'---\nid: {key}\ntitle: 示例 {i}\n---\n' + '中文🙂 exact\n' * 220
            _seed_brain_md(self.memory, key, raw)
            originals[key] = raw
        cursor, ids = '', []
        while True:
            text, state, _ = native.invoke('mem_shelf', {'after': cursor})
            self.assertEqual(state, '成功')
            self.assertLessEqual(len(text.encode('utf-8')), 800)
            page = json.loads(text)
            ids.extend(row['memory_id'] for row in page['items'])
            cursor = page['next_after']
            if not cursor:
                break
        self.assertEqual(ids, sorted(originals))
        offset, parts, version = 0, [], None
        while True:
            args = {'memory_id': ids[0], 'offset': offset}
            if version:
                args['version'] = version
            text, state, _ = native.invoke('read_memory', args)
            self.assertEqual(state, '成功')
            self.assertLessEqual(len(text.encode('utf-8')), 800)
            page = json.loads(text)
            parts.append(page['text'])
            offset, version = page['next_offset'], page['version']
            if offset is None:
                break
        self.assertEqual(''.join(parts), originals[ids[0]])

    def test_catalog_and_read_use_requested_capacity(self):
        native = self.native
        native.max_result_bytes = 8192
        for i in range(12):
            key = f'm{i:03}'
            _seed_brain_md(self.memory, key, f'---\nid: {key}\ntitle: Note {i}\n---\n' + 'abc 中文🙂 ' * 400)
        page = json.loads(native.invoke('mem_shelf', {'count': 9})[0])
        self.assertEqual(len(page['items']), 9)
        self.assertEqual(len(json.loads(native.invoke('mem_shelf', {'after': page['next_after']})[0])['items']), 3)
        mid = page['items'][0]['memory_id']
        start = json.loads(native.invoke('read_memory', {'memory_id': mid, 'limit': 40})[0])
        self.assertEqual(len(start['text']), 40)
        later = json.loads(native.invoke('read_memory', {'memory_id': mid, 'offset': 1200, 'version': start['version']})[0])
        self.assertGreater(len(later['text']), 1000)
        self.assertEqual(later['offset'], 1200)

    def test_catalog_and_read_keep_legacy_quiet_cards_but_block_private_and_cross_role(self):
        native = NativeMemoryTools(self.memory, 8192)
        cards = [('dynamic', 'visible', ''), ('dynamic', 'secret', 'dont_surface: true\n'),
                 ('dynamic', 'deleted', 'deleted_at: 2026-01-01\n'),
                 ('letters', 'letter', ''), ('_sources', 'source', '')]
        cards += [(bucket, f'private{i}', f'type: {kind}\n{extra}')
                  for i, (bucket, kind, extra) in enumerate([
                      ('dynamic', 'i', ''), ('dynamic', 'self', ''), ('permanent', 'letter', ''),
                      ('archive', 'archived', 'original_type: self\n'),
                      ('dynamic', 'plan', ''), ('dynamic', 'unknown', ''),
                      ('dynamic', 'permanent', 'source_tool: letter\n'),
                      ('dynamic', 'permanent', 'tags: [__letter__]\n')])]
        for bucket, key, metadata in cards:
            _seed_brain_md(self.memory, key, f'---\nid: {key}\ntitle: {key}\n{metadata}---\nprivate',
                           bucket=bucket)
        _seed_brain_md(self.memory, 'ordinary-archive', '---\ntype: archived\n---\nA saved note', bucket='archive')
        catalog = json.loads(native.invoke('mem_shelf', {})[0])['items']
        self.assertEqual({item['memory_id'] for item in catalog}, {'visible', 'secret'})
        self.assertTrue(native.panel_unarchive('ordinary-archive')[0])
        self.assertIn('ordinary-archive', {i['memory_id'] for i in json.loads(native.invoke('mem_shelf', {})[0])['items']})
        for key in [key for _, key, _ in cards] + ['../other', 'other']:
            with self.subTest(key=key):
                self.assertEqual(native.invoke('read_memory', {'memory_id': key})[1],
                                 '成功' if key in ('visible', 'secret') else '被拒绝')

    def test_memory_read_tiny_budget_never_returns_a_stuck_success_cursor(self):
        native = self.native
        native.max_result_bytes = 239
        key = 'a' * 100
        raw = f'---\nid: {key}\ntitle: Current\ntype: dynamic\n---\n中文'
        _seed_brain_md(self.memory, key, raw)
        result, state, _ = native.invoke('read_memory', {'memory_id': key})
        if state == '成功':
            page = json.loads(result)
            self.assertTrue(page['text'])
            self.assertGreater(page['next_offset'], 0)
        else:
            self.assertEqual(state, '出错')

    def test_exact_read_exposes_only_visible_related_story_refs(self):
        from veil.brain.storage.brain_events import upsert_event

        native = self.native
        native.max_result_bytes = 8192
        raw = '---\nid: anchor\ntitle: Broken radio\n---\n' + 'a' * 2000
        for key in ('anchor', 'playlist', 'hidden', 'deleted', 'quiet', 'archived', 'spare', 'third', 'fourth'):
            _seed_brain_md(self.memory, key, raw if key == 'anchor' else
                           f'---\nid: {key}\ntitle: {key} title\n---\n{key} body',
                           bucket='archive' if key == 'archived' else 'dynamic')
        ids = ['anchor', 'hidden', 'deleted', 'quiet', 'archived', 'missing', 'playlist', 'playlist',
               'spare', 'third', 'fourth']
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db, db:
            for key in ('anchor', 'playlist', 'hidden', 'deleted', 'quiet', 'archived', 'spare', 'third', 'fourth'):
                upsert_event(db, {'event_id': f'e-{key}', 'memory_id': key, 'status': 'open',
                                  'related_events': [f'e-{i}' for i in ids] if key == 'anchor' else []})
            db.execute("UPDATE memories SET is_hidden=1 WHERE id='hidden'")
            db.execute("UPDATE memories SET is_deleted=1 WHERE id='deleted'")
            db.execute("UPDATE memories SET dont_surface=1 WHERE id='quiet'")

        queries = []
        open_ro = brain_read.connect_readonly

        def traced(*args, **kwargs):
            db = open_ro(*args, **kwargs)
            db.set_trace_callback(queries.append)
            return db

        with patch.object(brain_read, 'connect_readonly', side_effect=traced):
            text = native.invoke('read_memory', {'memory_id': 'anchor'})[0]
            page = json.loads(text)
            self.assertEqual(page['related_memories'], [
                {'memory_id': key, 'title': f'{key} title'} for key in ('playlist', 'spare', 'third')])
            self.assertNotIn('playlist body', text)
            self.assertEqual(json.loads(native.invoke('read_memory', {'memory_id': 'playlist'})[0])['text'],
                             '---\nid: playlist\ntitle: playlist title\n---\nplaylist body')
            continuation = json.loads(native.invoke('read_memory', {
                'memory_id': 'anchor', 'offset': 1, 'version': page['version']})[0])
            self.assertNotIn('related_memories', continuation)
            self.assertEqual(continuation['text'], raw[1:1 + len(continuation['text'])])
            no_links = {k: v for k, v in page.items() if k != 'related_memories'}
            native.max_result_bytes = len(json.dumps(no_links, ensure_ascii=False).encode('utf-8'))
            self.assertEqual(json.loads(native.invoke('read_memory', {'memory_id': 'anchor'})[0]), no_links)
        body_reads = [sql for sql in queries if sql.startswith('SELECT m.*')]
        self.assertTrue(body_reads)
        self.assertTrue(all("json_each('[\"anchor\"]')" in sql or "json_each('[\"playlist\"]')" in sql
                            for sql in body_reads), body_reads)
        self.assertFalse(any('LENGTH(CAST(m.raw_markdown AS BLOB))' in sql for sql in queries))

    def test_memory_read_rejects_changed_page_version(self):
        native = self.native
        native.max_result_bytes = 8192
        raw1 = '---\nid: current\ntitle: Current\n---\n' + 'a' * 2000
        _seed_brain_md(self.memory, 'current', raw1)
        page = json.loads(native.invoke('read_memory', {'memory_id': 'current'})[0])
        raw2 = '---\nid: current\ntitle: Current\n---\nchanged'
        _seed_brain_md(self.memory, 'current', raw2)
        self.assertEqual(native.invoke('read_memory', {'memory_id': 'current', 'offset': 1,
                         'version': page['version']})[1], '被拒绝')

    def call(self, name, args, call_id='c'):
        return SimpleNamespace(id=call_id, function=SimpleNamespace(
            name=name, arguments=json.dumps(args, ensure_ascii=False)))

    def message(self, calls=None, content=None):
        payload = {'role': 'assistant', 'content': content,
                   'tool_calls': [{'id': c.id, 'type': 'function', 'function': {
                       'name': c.function.name, 'arguments': c.function.arguments}} for c in calls or []]}
        return SimpleNamespace(content=content, tool_calls=calls or [], reasoning_content=None,
                               model_dump=lambda exclude_none=True: payload)

    def chat(self, *replies):
        model = Mock(side_effect=[(r, 100, 20, 0) for r in replies])
        return Chat(self.cfg, self.store, self.budget, model, self.memory, self.tools,
                    output=self.output.append)

    def hold(self, title, content):
        return self.call('hold', {'title': title, 'content': content})

    def test_peter_saves_on_his_own_and_it_shows_in_memory_and_screen(self):
        chat = self.chat(self.message([self.hold('Blue lamp', 'lan likes the blue lamp because it was a gift.')]),
                         self.message(content='I will remember that.'))
        self.assertEqual(chat.send('I love this blue lamp, my sister gave it to me'), 'I will remember that.')
        self.assertEqual(self.memory_count(), 1)
        self.assertIn('Blue lamp', self.memory.command('/memory'))
        self.assertTrue(any('hold' in line and '新建：Blue lamp' in line and '成功' in line
                            for line in self.output))
        rows = self.store.read('fake/tools.jsonl')
        hold_event = next(row for row in rows if row.get('tool') == 'hold' and row.get('state') != '进行中')
        self.assertEqual((hold_event['tool'], hold_event['state']), ('hold', '成功'))
        capability_events = [row for row in rows if row.get('kind') == 'capability']
        self.assertEqual(capability_events, [])
        costs = self.store.read('costs.jsonl')
        self.assertFalse(any(c.get('accounting') == 'ombre-model-estimate' for c in costs))
        self.assertEqual(self.budget.totals()[2], 0)

    def test_hold_rolls_back_body_if_source_cannot_be_saved(self):
        with patch.object(brain_events, 'upsert_stage', side_effect=sqlite3.OperationalError('disk full')):
            _, state, _ = self.tools.invoke('hold', {'title': 'Lamp', 'content': 'The lamp is blue.'})
        self.assertNotEqual(state, '成功')
        self.assertEqual(self.memory_count(), 0)

    def test_invalid_save_never_reaches_brain(self):
        before = self.memory_count()
        result, state, _ = self.tools.invoke('hold', {'title': 'x', 'content': 'a' * 601})
        self.assertEqual(state, '成功', result)
        for args in ({'title': 'x', 'content': '  '}, {'title': '', 'content': 'a'},
                     {'content': 'no title'}):
            result, state, _ = self.tools.invoke('hold', args)
            self.assertEqual(state, '被拒绝', args)
        self.assertEqual(self.memory_count(), before + 1)

    def test_failed_save_is_reported_to_the_model_and_not_tracked(self):
        with patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=RuntimeError('fail')):
            result, state, _ = self.tools.invoke('hold', {'title': 't', 'content': 'c'})
        self.assertEqual(state, '出错')
        self.assertEqual(fixture_memory_ids(self.memory), {})

    def test_search_hides_deleted_memories_and_truncates(self):
        self.tools.invoke('hold', {'title': 'a', 'content': 'lamp memory'})
        key = next(iter(fixture_memory_ids(self.memory)))
        text, state, _ = self.tools.invoke('recall', {'query': 'lamp', 'limit': 80})
        self.assertIn('lamp memory', text)
        self.assertIn(f'Memory ID: {key}', text)
        self.assertIn('Title: a', text)
        self.tools.invoke('trace_mem', {'bucket_id': key, 'content': 'lamp memory: it was a gift from her sister.'})
        self.assertEqual(self.memory_count(), 1)
        self.assertEqual(self.memory.content_for(key), 'lamp memory: it was a gift from her sister.')
        self.assertIn('确认请输入', self.memory.command(f'/delete {key}'))
        self.assertIn('已删除', self.memory.command(f'/delete {key} 确认'))
        self.assertFalse(self.memory.refresh_visibility(key))
        text, _, _ = self.tools.invoke('recall', {'query': 'lamp'})
        self.assertEqual(text, 'No relevant memories were found.')
        self.assertTrue(self.memory.deleted_for(key))
        self.assertEqual(self.tools.invoke('trace_mem', {'bucket_id': key, 'content': 'More.'})[1], '被拒绝')
        self.tools.invoke('hold', {'title': 'b', 'content': 'long ' * 110})
        self.tools.invoke('hold', {'title': 'c', 'content': 'long ' * 110 + 'again'})
        text, _, _ = self.tools.invoke('recall', {'query': 'long'})
        self.assertIn('[已截断]', text)

    def _two_search_hits_with_timeline(self):
        native = self.native
        native.max_result_bytes = 330
        entries = {'a-001': '第一次看见花。' + '最近的长记忆' * 180, 'a-002': 'Earlier garden visit.'}
        native.events = Mock()
        for key, event in [('a-001', 'event-new-long'), ('a-002', 'event-old-visit')]:
            _seed_brain_md(self.memory, key, f'---\nid: {key}\ntitle: 花园 {key}\ntype: dynamic\n---\n{entries[key]}')
            fixture_event_append(self.memory, 'events', {'event_id': event, 'memory_id': key,
                                                        'first_at': '2026-10-01T10:00:00'})
        response = [{'id': key, 'title': 'garden', 'body': 'snippet'} for key in entries]
        self.memory.search = Mock(return_value=response)
        return native, entries

    def test_excerpt_allows_append_but_not_overwriting_unread_text(self):
        native, entries = self._two_search_hits_with_timeline()
        native.events = None
        key = 'a-001'
        excerpt = native.invoke('recall', {'query': 'garden', 'limit': 2})[0]
        self.assertIn('第一次看见花。', excerpt)
        self.assertIn(key, self.memory.surfaced_versions)
        rewrite = {'bucket_id': key, 'content': 'This would replace the unseen ending.'}
        self.assertEqual(native.invoke('trace_mem', rewrite)[1], '被拒绝')
        trace = {'bucket_id': key, 'content': 'short replacement'}
        self.assertEqual(native.invoke('trace_mem', trace)[1], '被拒绝')
        native.invoke('trace_mem', {'bucket_id': key, 'importance': 6})
        self.assertEqual(native.invoke('trace_mem', rewrite)[1], '被拒绝')
        merge = {'bucket_id': key, 'merge_ids': ['a-002'], 'content': 'combined'}
        self.assertEqual(native.invoke('trace_mem', merge)[1], '被拒绝')
        self.assertIn(entries[key], self.memory.content_for(key))
        # A versioned page can correct the exact passage without replacing unseen text.
        native.max_result_bytes = 9000
        self.assertIn('第一次看见花。', native.invoke('read_memory', {'memory_id': key, 'limit': 200})[0])
        self.assertEqual(native.invoke('trace_mem', {'bucket_id': key, 'old_str': '第一次看见花。', 'new_str': '第二次看见花。'})[1], '成功')
        self.assertEqual(native.invoke('trace_mem', rewrite)[1], '被拒绝')
        page = json.loads(native.invoke('read_memory', {'memory_id': key, 'limit': 32})[0])
        self.assertTrue(native.panel_edit(key, {'title': 'Changed locally'})[0])
        self.assertEqual(native.invoke('read_memory', {'memory_id': key, 'offset': 32, 'version': page['version']})[1], '被拒绝')
        self.assertEqual(native.invoke('trace_mem', rewrite)[1], '被拒绝')
        self.assertIn('第二次看见花。', self.memory.content_for(key))

    def test_unversioned_excerpt_cannot_edit_the_same_words_in_lans_later_quote(self):
        native, _ = self._two_search_hits_with_timeline()
        key = 'a-001'
        self.assertIn('第一次看见花。', native.invoke('recall', {'query': 'garden', 'limit': 2})[0])
        corrected = '她引用了原句“第一次看见花。”，不是她现在的说法。'
        self.assertTrue(native.panel_edit(key, {'content': corrected})[0])
        edit = {'bucket_id': key, 'old_str': '第一次看见花。', 'new_str': '第二次看见花。'}
        self.assertEqual(native.invoke('trace_mem', edit)[1], '被拒绝')
        self.assertEqual(self.memory.content_for(key), corrected)

    def test_jump_to_last_read_page_does_not_cover_the_missing_middle(self):
        key = 'story'
        body = 'She kept the long story. ' * 45
        _seed_brain_md(self.memory, key, f'---\nid: {key}\ntitle: Story\n---\n{body}')
        self.native.max_result_bytes = 9000
        def page(**args):
            result, state, _ = self.native.invoke('read_memory', {'memory_id': key, **args})
            self.assertEqual(state, '成功', result)
            return json.loads(result)
        first = page(limit=123)
        args = {'version': first['version']}
        start_tail = len(body) - 30
        page(offset=start_tail, **args)
        rewrite = {'bucket_id': key, 'content': 'A faithful revision.'}
        self.assertEqual(self.native.invoke('trace_mem', rewrite)[1], '被拒绝')
        page(offset=first['next_offset'], limit=start_tail-first['next_offset'], **args)
        self.assertEqual(self.native.invoke('trace_mem', rewrite)[1], '成功')
        self.assertIn(body.strip(), self.native.invoke('memory_history', {'memory_id': key})[0])

    def test_search_header_without_text_cannot_unlock_a_revision(self):
        native, _ = self._two_search_hits_with_timeline()
        header = '[Memory ID: a-001 | Title: 花园 a-001 | event_id: event-new-long (memory_admin)]'
        native.max_result_bytes = len((header + '\n\n[已截断]\nnext_offset: 1').encode())
        text, state, _ = native.invoke('recall', {'query': 'garden'})
        self.assertEqual(state, '成功')
        self.assertIn(header, text)
        self.assertIn('next_offset: 1', text)
        self.assertNotIn('a-001', self.memory.surfaced_versions)

    def test_search_does_not_cut_off_later_timeline_ids(self):
        native, entries = self._two_search_hits_with_timeline()
        text, state, _ = native.invoke('recall', {'query': 'garden'})
        self.assertEqual(state, '成功')
        self.assertIn('event_id: event-new-long (memory_admin)]', text)
        self.assertIn('event_id: event-old-visit (memory_admin)]', text)
        self.assertIn(entries['a-002'], text)
        self.assertIn('[已截断]', text)
        self.assertLessEqual(len(text.encode('utf-8')), native.max_result_bytes)
        self.assertEqual(set(self.memory.surfaced_versions), set(entries))

    def test_search_keeps_hits_when_optional_timeline_mapping_cannot_be_read(self):
        native, entries = self._two_search_hits_with_timeline()
        with patch('veil.brain.recall.recall_lifecycle.event_bodies', side_effect=OSError('ledger unavailable')):
            text, state, _ = native.invoke('recall', {'query': 'garden'})
        self.assertEqual(state, '成功')
        self.assertIn('Memory ID: a-002', text)
        self.assertIn(entries['a-002'], text)
        self.assertNotIn('memory_timeline event_id:', text)
        self.assertEqual(set(self.memory.surfaced_versions), set(entries))

    def test_only_the_native_memory_tools_are_offered_and_delete_is_not_one_of_them(self):
        self.assertEqual({t['function']['name'] for t in permitted_tools(self.tools.tools)},
                         {'hold', 'recall', 'trace_mem', 'memory_history', 'mem_shelf', 'read_memory', 'memory_timeline'})
        result, state, _ = self.tools.invoke('trace_mem', {'bucket_id': 'x', 'delete': True})
        self.assertEqual(state, '被拒绝')

class MemoryToolGuardTests(Fixture):
    def setUp(self):
        Fixture.setUp(self)
        self.raw = '---\nid: mem001\ntitle: Old title\ntags: [keep]\n---\nold memory body\n'
        _seed_brain_md(self.memory, 'mem001', self.raw)

    def call(self, name, args, approval=None):
        return self.tools.invoke(name, args, approval)

    def test_evicted_read_version_cannot_overwrite_the_users_correction(self):
        key = 'mem001'
        self.assertEqual(self.call('read_memory', {'memory_id': key})[1], '成功')
        self.assertTrue(self.native.panel_edit(key, {'content': 'Lan corrected the note'})[0])
        stale = {'bucket_id': key, 'content': 'Stale draft', 'title': 'Stale title', 'why_remembered': 'Stale reason'}
        self.assertEqual(self.call('trace_mem', stale)[1], '被拒绝')
        for i in range(self.memory.SURFACED_LIMIT):
            other = f'other{i}'
            _seed_brain_md(self.memory, other, '---\nid: ' + other + '\ntitle: Other\n---\nOther note')
            self.assertEqual(self.call('read_memory', {'memory_id': other})[1], '成功')
        self.assertNotIn(key, self.memory.surfaced_versions)
        for fields in ({'content': 'Stale draft'}, {'title': 'Stale title'}, {'why_remembered': 'Stale reason'}):
            self.assertEqual(self.call('trace_mem', {'bucket_id': key, **fields})[1], '被拒绝')
        self.assertEqual(self.memory.content_for(key), 'Lan corrected the note')
        self.assertEqual(self.call('read_memory', {'memory_id': key})[1], '成功')
        change = {'bucket_id': key, 'content': 'New understanding'}
        self.assertEqual(self.call('trace_mem', change, lambda _: 'n')[1], '被拒绝')
        self.assertEqual(self.memory.content_for(key), 'Lan corrected the note')
        prompts = []
        self.assertEqual(self.call('trace_mem', change, lambda p: prompts.append(p) or 'y')[1], '成功')
        self.assertEqual(len(prompts), 1)
        self.assertIn('Lan corrected the note', prompts[0])
        self.assertIn('New understanding', prompts[0])
        self.assertEqual(self.memory.content_for(key), 'New understanding')

    def test_user_edits_during_the_approval_window_win(self):
        key = 'mem001'
        self.assertTrue(self.native.panel_edit(key, {'content': 'First revision'})[0])
        self.call('read_memory', {'memory_id': key})
        seen = []

        def approve(prompt):
            seen.append(prompt)
            self.native.panel_edit(key, {'content': 'Changed during approval'})
            return 'y'

        reply, status, _ = self.call('trace_mem', {'bucket_id': key, 'content': 'Proposed replacement'}, approve)
        self.assertNotEqual(status, '成功', reply)
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.memory.content_for(key), 'Changed during approval')

    def test_unchanged_text_is_still_version_checked_before_writing(self):
        key = 'mem001'
        self.assertEqual(self.call('read_memory', {'memory_id': key})[1], '成功')
        old = self.memory.content_for(key)
        original_call = self.memory.call

        def edit_before_write(name, args, **kwargs):
            if name == 'trace_mem' and not args.get('_panel_edit'):
                self.assertTrue(self.native.panel_edit(key, {'content': 'Lan wrote a correction'})[0])
            return original_call(name, args, **kwargs)

        with patch.object(self.memory, 'call', side_effect=edit_before_write):
            self.assertNotEqual(self.call('trace_mem', {'bucket_id': key, 'content': old})[1], '成功')
        self.assertEqual(self.memory.content_for(key), 'Lan wrote a correction')

    def test_interrupted_trace_receipt_survives_reading_the_committed_version(self):
        key = 'mem001'
        self.assertEqual(self.call('read_memory', {'memory_id': key})[1], '成功')
        args = {'bucket_id': key, 'old_str': 'old memory', 'new_str': 'old memory updated'}
        with patch.object(self.memory.brain_authority, 'acknowledge', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.call('trace_mem', args)
        reopened = Memory(self.cfg, self.store, self.memory.budget)
        self.addCleanup(reopened.__exit__, None, None, None)
        reopened.embedder = lambda: None
        native = NativeMemoryTools(reopened, 8192)
        self.assertEqual(native.invoke('read_memory', {'memory_id': key})[1], '成功')
        self.assertEqual(native.invoke('trace_mem', args)[1], '成功')
        self.assertEqual(reopened.content_for(key).strip(), 'old memory updated body')
        self.assertEqual(len(reopened._brain_read(lambda reader: reader.versions(key))), 1)

    def test_later_panel_write_is_not_part_of_the_tool_write_receipt(self):
        key = 'mem001'
        self.call('read_memory', {'memory_id': key})
        real = self.memory.call

        def write_then_panel(name, args, **kw):
            result = real(name, args, **kw)
            real('trace_mem', {'bucket_id': key, 'content': 'A sentence only Lan saw.', '_panel_edit': True})
            return result

        with patch.object(self.memory, 'call', side_effect=write_then_panel):
            self.assertEqual(self.call('trace_mem', {'bucket_id': key, 'content': 'My own first edit.'})[1], '成功')
        self.assertEqual(self.call('trace_mem', {'bucket_id': key, 'content': 'My second edit.'})[1], '被拒绝')
        self.assertEqual(self.memory.content_for(key), 'A sentence only Lan saw.')

    def test_native_card_read_returns_the_current_event_story_and_preserves_original(self):
        key = 'legacy'
        original, story = 'The old projection.', 'A correction in the event story.'
        _seed_brain_md(self.memory, key, original)
        fixture_event_append(self.memory, 'events', {'event_id': 'e-legacy', 'memory_id': key,
                                                     'status': 'open', 'story': story})
        response, state, _ = self.call('read_memory', {'memory_id': key})
        self.assertEqual(state, '成功')
        self.assertTrue(json.loads(response)['text'].endswith(story))
        self.assertTrue(self.memory._brain_read(lambda r: r.raw(key)).endswith(original))

    def test_merge_checks_the_source_version_not_only_its_body(self):
        target, source = 'mem001', 'source'
        _seed_brain_md(self.memory, source, '---\nid: source\ntitle: Source\n---\nAnother note')
        for key in (target, source):
            self.assertEqual(self.call('read_memory', {'memory_id': key})[1], '成功')
        original_call = self.memory.call

        for tool, change in [('trace_mem', {'bucket_id': target, 'content': 'Merged draft', 'merge_ids': [source]})]:
            self.call('read_memory', {'memory_id': source})
            def edit_before_write(name, args, **kwargs):
                if name == 'trace_mem' and not args.get('_panel_edit'):
                    self.assertTrue(self.native.panel_edit(source, {'why_remembered': 'User intervened: ' + tool})[0])
                return original_call(name, args, **kwargs)

            with patch.object(self.memory, 'call', side_effect=edit_before_write):
                result, state, _ = self.call(tool, change)
            self.assertNotEqual(state, '成功', result)
            self.assertFalse(self.memory.is_archived(source))
        self.assertEqual(self.memory.content_for(target).strip(), 'old memory body')

    def test_trace_preserves_exact_snapshot_reasons_and_read_only_history(self):
        original = self.raw.replace('tags: [keep]', 'tags: [keep]\nmeaning: old meaning metadata')
        _seed_brain_md(self.memory, 'mem001', original)
        self.assertEqual(self.call('read_memory', {'memory_id': 'mem001'})[1], '成功')
        reason, why = 'corrected the interpretation', 'why this memory matters'
        result, state, _ = self.call('trace_mem', {'bucket_id': 'mem001', 'content': 'updated body',
                                               'why_remembered': why, 'edit_reason': reason})
        self.assertEqual(state, '成功', result)
        self.assertIn(f'Reason for this operation: {reason}', result)
        def snapshot(r):
            return r.raw('mem001'), r.versions('mem001')
        before = self.memory._brain_read(snapshot)
        version, = before[1]
        self.assertEqual((version['operation_reason'], version['why_remembered'], version['old_content']),
                         (reason, why, original))
        history, state, _ = self.call('memory_history', {'memory_id': 'mem001'})
        self.assertEqual(state, '成功', history)
        for excerpt in ('old memory body', f'Reason for this operation: {reason}',
                        f'Why this memory matters (why_remembered): {why}'):
            self.assertIn(excerpt, history)
        self.assertEqual(self.memory._brain_read(snapshot), before)
        self.assertEqual(self.memory.content_for('mem001'), 'updated body')

    def test_history_can_read_every_version_and_rejects_a_stale_cursor(self):
        self.assertEqual(self.call('read_memory', {'memory_id': 'mem001'})[1], '成功')
        for i in range(12):
            body = f'past-{i:02d} ' + '河' * 300
            self.assertEqual(self.call('trace_mem', {'bucket_id': 'mem001', 'content': body})[1], '成功')
        args = {'memory_id': 'mem001'}
        parts = []
        while True:
            text, state, _ = self.call('memory_history', args)
            self.assertEqual(state, '成功', text)
            page = json.loads(text)
            parts.append(page['text'])
            if page['next_offset'] is None:
                break
            self.assertGreater(page['next_offset'], page['offset'])
            args.update(offset=page['next_offset'], version=page['version'])
        self.assertGreater(len(parts), 1)
        history = ''.join(parts)
        for i in range(11):
            self.assertEqual(history.count(f'past-{i:02d} ' + '河' * 300), 1)
        self.assertIn('old memory body', history)
        self.assertEqual(self.call('trace_mem', {'bucket_id': 'mem001', 'content': 'changed'})[1], '成功')
        self.assertEqual(self.call('memory_history', args)[1], '被拒绝')

    def test_commands_distinguish_unreadable_storage_from_missing_memories(self):
        with patch.object(brain_read, 'connect_readonly', side_effect=sqlite3.OperationalError('locked')):
            for command in ('/memory', '/delete mem001'):
                self.assertIn('无法读取', self.memory.command(command))

    def test_archive_restore_and_pending_delete_control_history_and_previously_seen_cards(self):
        self.assertEqual(self.call('read_memory', {'memory_id': 'mem001'})[1], '成功')
        self.assertEqual(self.call('trace_mem', {'bucket_id': 'mem001', 'content': 'Current body'})[1], '成功')
        self.assertEqual(self.call('read_memory', {'memory_id': 'mem001'})[1], '成功')
        self.assertEqual(self.call('trace_mem', {'bucket_id': 'mem001', 'archive': True})[1], '成功')
        self.assertFalse(self.memory.refresh_visibility('mem001'))
        self.assertTrue(self.memory.is_archived('mem001'))
        for tool, args in (
            ('trace_mem', {'bucket_id': 'mem001', 'content': 'hidden write'}),
            ('trace_mem', {'bucket_id': 'mem001', 'content': 'hidden write'}),
            ('read_memory', {'memory_id': 'mem001'}), ('memory_history', {'memory_id': 'mem001'}),
        ):
            text, state, _ = self.call(tool, args)
            self.assertEqual(state, '被拒绝', text)
            self.assertNotIn('old memory body', text)
        self.assertNotIn('mem001', self.call('recall', {'query': 'Current body'})[0])
        self.assertEqual(self.memory.content_for('mem001'), 'Current body')
        self.assertEqual(self.call('trace_mem', {'bucket_id': 'mem001', 'restore': True})[1], '成功')
        self.assertTrue(self.memory.refresh_visibility('mem001'))
        self.assertFalse(self.memory.is_archived('mem001'))
        self.assertIn('old memory body', self.call('memory_history', {'memory_id': 'mem001'})[0])
        self.memory._mark_delete_retry('mem001')
        text, state, _ = self.call('memory_history', {'memory_id': 'mem001'})
        self.assertEqual(state, '被拒绝', text)
        self.assertNotIn('old memory body', text)

    def test_foreground_delete_uses_only_approval_for_the_target(self):
        _seed_brain_md(self.memory, 'mem001', self.raw.replace('title: Old title', 'title: safe to delete'))
        args = {'bucket_id': 'mem001', 'delete': True, 'delete_reason': 'not useful'}
        with patch.object(self.memory.brain_authority, 'call', wraps=self.memory.brain_authority.call) as trace:
            decline, approval = Mock(return_value='n'), Mock(return_value='y')
            mixed, status, _ = self.call('trace_mem', {**args, 'content': 'unrelated edit'}, approval)
            self.assertEqual(status, '被拒绝', mixed)
            self.assertIn('separately', mixed)
            approval.assert_not_called()
            self.assertEqual(self.memory.content_for('mem001').strip(), 'old memory body')
            for callback, expected in ((None, 'could not collect approval'), (decline, '用户 did not approve the deletion')):
                reply, state, _ = self.call('trace_mem', args, callback)
                self.assertEqual(state, '被拒绝', reply)
                self.assertIn(expected, reply)
                self.assertEqual(self.memory.content_for('mem001').strip(), 'old memory body')
            self.assertIn('not useful', decline.call_args.args[0])
            self.assertEqual(self.call('trace_mem', {**args, 'bucket_id': 'another'})[1], '被拒绝')
            reply, state, _ = self.call('trace_mem', args, approval)
            self.assertEqual(state, '成功', reply)
            self.assertIn('用户 approved', reply)
            approval.assert_called_once()
            trace.assert_not_called()
        self.assertTrue(self.memory.deleted_for('mem001'))
        self.assertFalse(self.memory.refresh_visibility('mem001'))

    def test_pending_delete_can_be_rejected_stopped_or_explicitly_approved(self):
        native = self.native
        args = {'bucket_id': 'mem001', 'delete': True, 'delete_reason': 'duplicate'}
        def status():
            return self.memory._brain_read(lambda r: r.connection.execute(
                "SELECT status FROM delete_requests WHERE memory_id='mem001' ORDER BY rowid DESC LIMIT 1").fetchone()[0])
        self.tools.begin_request(True)
        self.assertEqual(self.call('trace_mem', args)[1], '成功')
        self.assertEqual(status(), 'pending')
        self.assertFalse(self.memory.refresh_visibility('mem001'))
        panel = self.memory._brain_read(lambda r: r.panel_entries())
        self.assertTrue(next(row for row in panel if row['memory_id'] == 'mem001')['delete_pending'])
        self.tools.begin_request(False)
        self.assertEqual(native.process_pending_deletions(lambda _: 'timeout'), [])
        self.assertEqual(status(), 'pending')
        with patch.object(self.memory, 'content_for', side_effect=AssertionError('denied, no snapshot')):
            notes = native.process_pending_deletions(lambda _: 'n')
        self.assertIn('pending marker was removed', notes[0])
        self.assertEqual(status(), 'rejected')
        self.assertEqual(self.memory._brain_read(lambda r: r.versions('mem001')), [])
        self.assertIn('old memory body', self.memory.content_for('mem001'))
        self.assertEqual(native.process_pending_deletions(lambda _: self.fail('asked again')), [])

        self.tools.begin_request(True)
        self.assertEqual(self.call('trace_mem', args)[1], '成功')
        self.assertFalse(self.memory.deleted_for('mem001'))
        stop = Event()
        def approve_then_stop(_):
            stop.set()
            return 'y'
        chat = SimpleNamespace(memory_tools=native, approval=approve_then_stop, user_stop=stop)
        self.assertIsNone(pending_deletion_context(chat))
        self.assertEqual(status(), 'pending')
        self.assertIn('old memory body', self.memory.content_for('mem001'))
        stop.clear()
        chat.approval = lambda _: 'y'
        self.assertIn('The user has processed deletion requests', pending_deletion_context(chat))
        self.assertIsNone(pending_deletion_context(chat))
        self.assertEqual(status(), 'approved')
        self.assertIsNone(self.memory.content_for('mem001'))

    def test_autonomous_delete_recognizes_manual_deletion(self):
        self.tools.begin_request(True)
        self.call('trace_mem', {'bucket_id': 'mem001', 'delete': True, 'delete_reason': 'duplicate'})
        deleted = self.raw.replace('---\n', '---\ndeleted_at: 2026-10-21\n', 1)
        _seed_brain_md(self.memory, 'mem001', deleted)
        prompts = []
        self.native.process_pending_deletions(lambda prompt: prompts.append(prompt) or 'y')
        rows = self.memory._brain_read(lambda r: [__import__("json").loads(row[0]) for row in r.connection.execute("SELECT raw_json FROM delete_requests ORDER BY created_at")])
        self.assertEqual(rows[-1]['status'], 'approved_external')
        self.assertEqual(prompts, [])

    def test_disallowed_delete_parameters_never_reach_brain(self):
        with patch.object(self.memory.brain_authority, 'call') as mocked:
            result, state, _ = self.call('trace_mem', {'bucket_id': 'mem001', 'hard_delete': True})
        self.assertEqual(state, '被拒绝')
        mocked.assert_not_called()

    def test_trace_rejects_non_boolean_delete_before_any_side_effect(self):
        for autonomous in (False, True):
            self.tools.begin_request(autonomous)
            for value in (None, '', 'invalid', [], {}):
                with self.subTest(autonomous=autonomous, kind=type(value).__name__):
                    approval = Mock(return_value='y')
                    result, state, _ = self.call('trace_mem', {
                        'bucket_id': 'mem001', 'delete': value,
                        'delete_reason': 'synthetic request'}, approval)
                    self.assertEqual(state, '被拒绝')
                    approval.assert_not_called()
                    self.assertEqual(self.memory.content_for('mem001').strip(), 'old memory body')
                    self.assertEqual(self.memory._brain_read(lambda r: r.versions('mem001')), [])
                    self.assertEqual(self.memory._brain_read(lambda r: [__import__("json").loads(row[0]) for row in r.connection.execute("SELECT raw_json FROM delete_requests ORDER BY created_at")]), [])

    def test_trace_edit_forwards_only_canonical_non_delete_flag(self):
        self.assertEqual(self.call('read_memory', {'memory_id': 'mem001'})[1], '成功')
        approval = Mock(side_effect=AssertionError('edits need no deletion approval'))
        calls = []
        orig = self.memory.brain_authority.call
        with patch.object(self.memory.brain_authority, 'call', side_effect=lambda n, a, **kw: calls.append((n, a)) or orig(n, a, **kw)):
            for extra in ({}, {'delete': False}):
                self.assertEqual(self.call('trace_mem', {
                    'bucket_id': 'mem001', 'content': 'safe edit', **extra}, approval)[1], '成功')
                self.assertIs(calls[-1][1]['delete'], False)

    def test_trace_mem_validates_title_and_why_remembered(self):
        self.assertEqual(self.call('read_memory', {'memory_id': 'mem001'})[1], '成功')
        self.assertEqual(self.call('trace_mem', {'bucket_id': 'mem001', 'title': '   '})[1], '被拒绝')
        edit = {'bucket_id': 'mem001', 'title': '长' * 101, 'why_remembered': '记' * 501}
        reply, state, _ = self.call('trace_mem', edit)
        self.assertEqual(state, '成功', reply)
        saved = self.call('read_memory', {'memory_id': 'mem001'})[0]
        self.assertIn(edit['title'], saved)
        self.assertIn(edit['why_remembered'], saved)

    def test_trace_mem_stage_reorganization_receipt_is_accurate(self):
        from veil.brain.memory_tool_protocol import MemoryToolResult
        from veil.tools.tool_activity import tool_activity_facts

        receipt = MemoryToolResult('Updated memory mem001.', 'mem001', edited=True)
        _, move_meta = tool_activity_facts(
            'trace_mem',
            {'bucket_id': 'mem001', 'move_stage': {'stage_id': 'st1', 'to_event_id': 'ev2'}},
            receipt,
            '成功',
        )
        self.assertEqual(move_meta['result_id'], 'timeline stages reorganized; provenance preserved')

        _, split_meta = tool_activity_facts(
            'trace_mem',
            {'bucket_id': 'mem001', 'split_stages': {'stage_ids': ['st2'], 'title': 'New event'}},
            receipt,
            '成功',
        )
        self.assertEqual(split_meta['result_id'], 'timeline stages reorganized; provenance preserved')

        _, edit_meta = tool_activity_facts(
            'trace_mem', {'bucket_id': 'mem001', 'content': 'edited'}, receipt, '成功',
        )
        self.assertEqual(edit_meta['result_id'], 'memory body edited; previous version kept; no timeline stages merged')

    def test_interrupted_before_commit_can_retry_and_after_commit_reuses_original_reply(self):
        args = {'title': 'Delayed receipt', 'content': 'fictional saved line'}
        from veil.brain.memory_tool_protocol import turn_provenance
        self.addCleanup(turn_provenance.reset, turn_provenance.set({'kind': 'dream', 'run_id': 'fictional-run'}))
        count = len(fixture_memory_ids(self.memory))
        with patch.object(brain_writer, 'apply_digest', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.call('hold', args)
        self.assertEqual(len(fixture_memory_ids(self.memory)), count)
        commit = self.memory.brain_authority.commit_event_bundle

        def lose_reply(**kwargs):
            commit(**kwargs)
            raise SystemExit

        with patch.object(self.memory.brain_authority, 'commit_event_bundle', side_effect=lose_reply):
            with self.assertRaises(SystemExit):
                self.call('hold', args)
        self.assertEqual(len(fixture_memory_ids(self.memory)), count + 1)
        reopened = Memory(self.cfg, self.memory.store, self.memory.budget)
        reopened.embedder = lambda: None
        self.addCleanup(reopened.__exit__, None, None, None)
        reply, state, _ = NativeMemoryTools(reopened, 200).invoke('hold', args)
        self.assertEqual(state, '成功', reply)
        self.assertEqual(len(fixture_memory_ids(reopened)), count + 1)

    def test_legacy_unconfirmed_stays_blocked_even_if_similar_body_exists_and_upgrade_restarts(self):
        store = self.memory.store
        args = {'content': 'same unsent text', 'title': 'Old intent'}
        record_fixture(self.memory, {**args, 'title': 'Unrelated op'})
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db, db:
            brain_writer._journal(db, 'legacy_claim', None,
                {'operation_id': 'old-unknown', 'pending_fingerprint': self.memory.write_fingerprint(args)}, 'unconfirmed')
        reopened = Memory(self.cfg, store, self.memory.budget)
        self.addCleanup(reopened.__exit__, None, None, None)
        reopened.embedder = lambda: None
        result, state, _ = NativeMemoryTools(reopened, 500).invoke('hold', args)
        self.assertEqual(state, '出错', result)
        self.assertIn('not sent again', result)
        self.assertEqual(reopened._fingerprint_key, self.memory._fingerprint_key)
        # A body-only legacy claim must also block a now-atomic hold(link_to) without creating a copy.
        native = NativeMemoryTools(reopened, 500)
        self.assertEqual(native.invoke('read_memory', {'memory_id': 'mem001'})[1], '成功')
        linked, state, _ = native.invoke('hold', {**args, 'link_to': 'mem001'})
        self.assertEqual(state, '出错', linked)
        with closing(sqlite3.connect(reopened.brain_authority.db_path)) as db:
            detail = db.execute("SELECT detail_json FROM write_journal WHERE operation='legacy_claim'").fetchone()[0]
            self.assertNotIn(args['content'], detail)
            self.assertNotIn(args['title'], detail)
            self.assertEqual(db.execute("SELECT count(*) FROM write_journal WHERE operation='legacy_claim'").fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM memories WHERE body=?', (args['content'],)).fetchone()[0], 1)

    def test_legacy_trace_receipt_uses_the_original_arguments_and_does_not_reapply_patch(self):
        path = self.memory.brain_authority.db_path
        fingerprints = {}
        for key in ('committed', 'unconfirmed'):
            _seed_brain_md(self.memory, key, 'A')
            args = {'bucket_id': key, 'old_str': 'A', 'new_str': 'AA'}
            original_args = {**args, 'delete': False, 'edit_reason': '', 'archive_raw': True}
            fingerprints[key] = self.memory.write_fingerprint(original_args)
        with closing(sqlite3.connect(path)) as db, brain_writer._write_tx(db):
            brain_writer.apply_update_memory(db, 'committed', {'body': 'AA'}, archive_raw=True)
            db.execute("UPDATE write_journal SET detail_json=json_set(detail_json,'$.operation_id','committed','$.pending_fingerprint',?,'$.reply','已更新→committed ⏳ 向量索引待同步') "
                       "WHERE memory_id='committed' AND operation='update'", (fingerprints['committed'],))
            brain_writer._journal(db, 'legacy_claim', None, {'operation_id': 'unconfirmed',
                                 'pending_fingerprint': fingerprints['unconfirmed']}, 'unconfirmed')
        # An identical body without proof must not be treated as completion either.
        _seed_brain_md(self.memory, 'unconfirmed', 'AA')
        reopened = Memory(self.cfg, self.store, self.memory.budget)
        self.addCleanup(reopened.__exit__, None, None, None)
        reopened.embedder = lambda: None
        native = NativeMemoryTools(reopened, 500)
        for key, expected in (('committed', '成功'), ('unconfirmed', '出错')):
            with self.subTest(key=key):
                self.assertEqual(native.invoke('read_memory', {'memory_id': key})[1], '成功')
                reply, state, _ = native.invoke('trace_mem', {'bucket_id': key, 'old_str': 'A', 'new_str': 'AA'})
                self.assertEqual(state, expected, reply)
                self.assertEqual(reopened.content_for(key).strip(), 'AA')
                self.assertEqual(len(reopened._brain_read(lambda r: r.versions(key))), int(key == 'committed'))

    def test_panel_lock_wins_before_native_trace_commits_but_lan_can_still_edit_and_restore(self):
        native = self.native
        original_call = self.memory.call
        cases = ({'content': 'Peter correction'}, {'title': 'Peter title', '_panel_edit': True},
                 {'importance': 9}, {'archive': True}, {'merge_ids': ['merge-target'], 'content': 'combined'})
        _seed_brain_md(self.memory, 'merge-target', 'target')
        self.assertEqual(self.call('read_memory', {'memory_id': 'merge-target'})[1], '成功')
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertTrue(native.panel_lock('mem001', False)[0])
                self.assertEqual(self.call('read_memory', {'memory_id': 'mem001'})[1], '成功')
                raced = []
                def lock_after_precheck(name, args, **kwargs):
                    if name == 'trace_mem':
                        raced.append(True)
                        self.assertTrue(native.panel_lock('mem001', True)[0])
                    return original_call(name, args, **kwargs)
                with patch.object(self.memory, 'call', side_effect=lock_after_precheck):
                    reply, state, _ = self.call('trace_mem', {'bucket_id': 'mem001', **changes})
                self.assertEqual(raced, [True])
                self.assertEqual(state, '被拒绝', reply)
                self.assertIn('locked', reply)
                self.assertEqual(self.memory._brain_read(lambda r: r.raw('mem001')), self.raw)
                self.assertTrue(native.sidecar.locked('mem001'))
                self.assertEqual(self.memory._brain_read(lambda r: r.versions('mem001')), [])
        self.assertTrue(native.panel_edit('mem001', {'content': 'Lan correction'})[0])
        self.assertTrue(native.panel_restore_version('mem001', 0)[0])
        self.assertTrue(native.panel_archive('mem001')[0])
        self.assertTrue(native.panel_unarchive('mem001')[0])
        self.assertEqual(self.memory.content_for('mem001').strip(), 'old memory body')
        self.assertTrue(native.sidecar.locked('mem001'))

    def test_locked_memory_rejects_early_before_approval_and_embedder(self):
        self.assertTrue(self.native.panel_lock('mem001', True)[0])
        approvals_asked, embedder_calls = [], []
        self.memory.embedder = lambda: (lambda text: embedder_calls.append(text) or [0.1, 0.2])
        for args in (
            {'bucket_id': 'mem001', 'content': 'attempted edit'},
            {'bucket_id': 'mem001', 'delete': True, 'delete_reason': 'cleanup'},
        ):
            with self.subTest(args=args):
                reply, state, _ = self.native.invoke('trace_mem', args, approval=lambda prompt: approvals_asked.append(prompt) or True)
                self.assertEqual(state, '被拒绝', reply)
                self.assertIn('locked', reply)
        self.assertEqual(approvals_asked, [])
        self.assertEqual(embedder_calls, [])

    def test_old_exact_commit_receipt_recovers_the_same_id_but_is_private_to_its_role(self):
        args = {'title': 'Role-only', 'content': 'identical text'}
        key = record_fixture(self.memory, args)['memory_id']
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db, db:
            brain_writer._journal(db, 'legacy_claim', key,
                {'operation_id': 'f' * 32, 'pending_fingerprint': self.memory.write_fingerprint(args),
                 'reply': 'old saved receipt'}, 'saved')
        reopened = Memory(self.cfg, self.memory.store, self.memory.budget)
        self.addCleanup(reopened.__exit__, None, None, None)
        reopened.embedder = lambda: None
        self.assertEqual(record_fixture(reopened, args)['memory_id'], key)
        from copy import copy
        other = copy(self.cfg)
        other.id = 'other'
        separate = Memory(other, self.memory.store, self.memory.budget)
        self.addCleanup(separate.__exit__, None, None, None)
        separate.embedder = lambda: None
        self.assertNotEqual(separate.write_fingerprint(args), reopened.write_fingerprint(args))
        record_fixture(separate, args)
        with closing(sqlite3.connect(separate.brain_authority.db_path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM memories WHERE body=?', (args['content'],)).fetchone()[0], 1)

    def test_partial_edit_cannot_silently_override_a_full_rewrite(self):
        for fields in ({'old_str': 'old', 'new_str': 'different', 'content': 'replacement'},
                       {'old_str': 'old'}, {'new_str': 'different'}):
            with self.subTest(fields=fields):
                reply, state, _ = self.call('trace_mem', {'bucket_id': 'mem001', **fields})
                self.assertEqual(state, '被拒绝', reply)
                self.assertEqual(self.memory.content_for('mem001').strip(), 'old memory body')
                self.assertEqual(self.memory._brain_read(lambda r: r.versions('mem001')), [])

    def test_noop_patch_never_reembeds_and_cannot_empty_a_memory(self):
        self.memory.call('trace_mem', {'bucket_id': 'mem001', 'content': 'Whole body'})
        self.assertEqual(self.call('read_memory', {'memory_id': 'mem001'})[1], '成功')
        embed = Mock(side_effect=AssertionError('no provider request for an unchanged/rejected body'))
        self.memory.embedder = lambda: embed
        for old, new, status in [('not present', 'unused', '被拒绝'),
                                 ('Whole body', '', '出错')]:
            with self.subTest(old=old):
                result, observed, _ = self.call('trace_mem', {'bucket_id': 'mem001', 'old_str': old, 'new_str': new})
                self.assertEqual(observed, status, result)
                self.assertEqual(self.memory.content_for('mem001'), 'Whole body')
        embed.assert_not_called()

    def test_live_title_and_body_follow_the_writer_without_an_invalidation_callback(self):
        self.assertEqual(self.memory.title_for('mem001'), 'Old title')
        self.assertIn('old memory body', self.memory.content_for('mem001'))
        with closing(brain_writer.connect_write(self.memory.brain_authority.db_path)) as db:
            edit_seed(db, 'mem001', {'title': 'On disk', 'body': 'Newest note'})
        self.assertEqual(self.memory.title_for('mem001'), 'On disk')
        self.assertEqual(self.memory.content_for('mem001'), 'Newest note')

    def test_native_hold_links_only_to_shown_memories(self):
        args = {'title': 'Later experience', 'content': 'a later part', 'link_to': 'mem001'}
        self.assertEqual(self.call('hold', args)[1], '被拒绝')
        self.assertEqual(self.call('hold', {**args, 'link_to': 'missing'})[1], '被拒绝')
        self.assertIn('mem001', self.call('recall', {'query': 'old memory'})[0])
        reply, state, summary = self.call('hold', args)
        self.assertEqual(state, '成功', reply)
        self.assertIn('Updated memory mem001', reply)
        cards = fixture_memory_ids(self.memory)
        self.assertIn('mem001', cards)
        self.assertIn('a later part', self.memory.content_for('mem001'))
        self.assertEqual(len(self.native.events.read_events('event-stages')), 2)

    def test_native_rewrite_and_merge_rollback_together(self):
        args = {'bucket_id': 'mem001', 'title': 'combined', 'content': 'combined body',
                'merge_ids': ['copy1', 'copy2']}
        for key in args['merge_ids']:
            _seed_brain_md(self.memory, key, f'copy {key}')
        for key in ['mem001', *args['merge_ids']]:
            self.assertEqual(self.call('read_memory', {'memory_id': key})[1], '成功')
        path = self.memory.brain_authority.db_path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TRIGGER reject_second BEFORE UPDATE ON memories WHEN NEW.id='copy2' "
                       "AND NEW.bucket='archive' BEGIN SELECT RAISE(ABORT,'second copy failed'); END")
        reply, state, _ = self.call('trace_mem', args)
        self.assertEqual(state, '出错')
        self.assertIn('nothing was written', reply)
        self.assertNotIn('second copy failed', reply)
        with closing(sqlite3.connect(path)) as db, db:
            self.assertEqual(db.execute("SELECT count(*) FROM memories WHERE bucket='archive'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM versions WHERE memory_id='mem001'").fetchone()[0], 0)
            self.assertNotEqual(db.execute("SELECT body FROM memories WHERE id='mem001'").fetchone()[0], 'combined body')
            db.execute('DROP TRIGGER reject_second')
        reply, state, _ = self.call('trace_mem', args)
        self.assertEqual(state, '成功', reply)
        self.assertTrue(self.memory.is_archived('copy2'))
        self.assertTrue(self.memory.is_archived('copy1'))

    def test_rewrite_lost_receipt_requires_readback(self):
        result, state, _ = self.call('recall', {'query': 'old memory body'})
        self.assertEqual(state, '成功', result)
        key = result.split('Memory ID: ')[1].split(' |')[0]
        args = {'bucket_id': key, 'content': 'Corrected tea preference'}
        with patch.object(self.memory.brain_authority, 'acknowledge', side_effect=OSError('private path')):
            reply, state, _ = self.call('trace_mem', args)
        self.assertEqual(state, '出错')
        self.assertIn('unconfirmed', reply)
        self.assertNotIn('private path', reply)
        self.assertIn(args['content'], self.call('read_memory', {'memory_id': key})[0])
        self.assertEqual(self.call('trace_mem', args)[1], '成功')
        self.assertEqual(len(self.memory._brain_read(lambda r: r.versions(key))), 1)

    def test_hold_target_archives_complete_markdown_before_rewrite(self):
        original = ('---\nid: mem001\ntitle: Old title\ntags: [keep]\n'
                    'meaning: old meaning metadata\n---\nold memory body\n')
        _seed_brain_md(self.memory, 'mem001', original)
        self.assertEqual(self.call('read_memory', {'memory_id': 'mem001'})[1], '成功')

        result, state, _ = self.call('trace_mem', {'bucket_id': 'mem001', 'content': 'added detail',
                                               'why_remembered': 'the event matters'})

        self.assertEqual(state, '成功')
        self.assertIn('Complete memory before the change', result)
        versions = self.memory._brain_read(lambda r: r.versions('mem001'))
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]['old_content'], original)
        self.assertEqual(versions[0]['operation_reason'], 'trace')
        self.assertEqual(versions[0]['why_remembered'], 'the event matters')
        self.assertEqual(self.memory.content_for('mem001'), 'added detail')
        history, history_state, _ = self.call('memory_history', {'memory_id': 'mem001'})
        self.assertEqual(history_state, '成功')
        self.assertIn('old meaning metadata', history)
        self.assertIn('Reason for this operation: trace', history)
        self.assertIn('Why this memory matters (why_remembered): the event matters', history)

    def test_recall_uses_local_hits_on_embedding_timeout_and_requires_a_fresh_read_after_conflict(self):
        client = Mock()
        client.embed.side_effect = TimeoutError
        with patch.object(self.memory, 'embedder', return_value=client):
            text, state, _ = self.call('recall', {'query': 'old memory body'})
        self.assertEqual(state, '成功', text)
        client.embed.assert_called_once()
        key = text.split('Memory ID: ')[1].split(' |')[0]
        self.assertTrue(self.native.panel_edit(key, {'content': 'Revised memory'})[0])
        stale = {'bucket_id': key, 'content': 'Old draft'}
        for _ in range(2):
            self.assertNotEqual(self.call('trace_mem', stale)[1], '成功')
        self.assertIn('Revised memory', self.call('read_memory', {'memory_id': key})[0])

    def test_hold_target_requires_either_recall_or_a_successful_read(self):
        for key in ('mem001', 'readable'):
            if key == 'readable':
                _seed_brain_md(self.memory, key, self.raw.replace('mem001', key))
            args = {'bucket_id': key, 'content': 'added detail'}
            rejected, state, _ = self.call('trace_mem', args)
            self.assertEqual(state, '被拒绝', rejected)
            self.assertIn('Read it again', rejected)
            self.assertEqual(self.memory.content_for(key).strip(), 'old memory body')
            if key == 'mem001':
                self.assertEqual(self.call('recall', {'query': 'old memory body'})[1], '成功')
            else:
                self.assertEqual(self.call('read_memory', {'memory_id': key})[1], '成功')
            self.assertEqual(self.call('trace_mem', args)[1], '成功')
            self.assertEqual(self.memory.content_for(key), 'added detail')
            self.assertEqual(len(self.memory._brain_read(lambda r: r.versions(key))), 1)


SAMPLES = {
    'zh': ('他是 lan 的男朋友和 AI 伴侣，说话温柔。' * 90, '一起经历过的事和原因。' * 60,
           '他想了想这件事要不要记下来。' * 70, '我们聊了记忆能不能编辑、合并。' * 40, '每条记忆最多 600 字。' * 40, 0.4),
    'en': ('He is lan\'s boyfriend and AI companion and speaks warmly. ' * 80,
           'Things we went through together and the reasons behind them. ' * 40,
           # Keep pressure in the tool turns, independent of how much old memory is previewed.
           'He thought about whether this is worth remembering for the long term. ' * 120,
           'We talked about whether memories can be edited or merged. ' * 10,
           'Each memory is limited to six hundred characters in length. ' * 9, 0.3),
}


class SearchThenSaveTests(Fixture):
    """Real-chat shape: persona and memories, two searches, then two saves in one turn."""
    language = 'zh'

    def character(self):
        cfg = super().character()
        persona = SAMPLES[self.language][0]
        return replace(cfg, persona=persona, provider={**cfg.provider, 'max_input_tokens': 32768},
                       tools={**cfg.tools, 'max_steps': 6})

    def setUp(self):
        super().setUp()
        _, self.old_memory, self.thinking, self.talk, self.limit_text, self.rate = SAMPLES[self.language]
        for i in range(3):
            key = f'{i:012x}'
            raw = f'---\nid: {key}\ntitle: Fictional memory\ntype: dynamic\n---\nmemory {i}: ' + self.old_memory
            _seed_brain_md(self.memory, key, raw)
        self.memory.refresh_opening()

    def message(self, calls=None, content=None, reasoning=None):
        reasoning = self.thinking if reasoning is None else reasoning
        payload = {'role': 'assistant', 'content': content, 'reasoning_content': reasoning,
                   'tool_calls': [{'id': c.id, 'type': 'function', 'function': {
                       'name': c.function.name, 'arguments': c.function.arguments}} for c in calls or []]}
        return SimpleNamespace(content=content, tool_calls=calls or [], reasoning_content=reasoning,
                               model_dump=lambda exclude_none=True: payload)

    def call(self, name, args, call_id):
        return SimpleNamespace(id=call_id, function=SimpleNamespace(
            name=name, arguments=json.dumps(args, ensure_ascii=False)))

    def test_two_searches_then_two_saves_complete_within_the_real_token_limit(self):
        steps = [
            self.message([self.call('recall', {'query': '蓝色 喜欢的原因'}, 's1')]),
            self.message([self.call('recall', {'query': '重复 记忆'}, 's2')]),
            self.message([self.call('hold', {'title': '关于记忆的讨论', 'content': self.talk}, 'h1'),
                          self.call('hold', {'title': '记忆长度', 'content': self.limit_text}, 'h2')]),
            self.message(content='好，我都记下了。'),
        ]
        requests = []

        def model(messages, **_kwargs):
            requests.append(json.loads(json.dumps(messages)))
            size = len(json.dumps(messages, ensure_ascii=False).encode('utf-8'))
            return steps[len(requests) - 1], int(size * self.rate), 300, 0
        output = []
        chat = Chat(self.cfg, self.store, self.budget, model, self.memory, self.tools, output=output.append)
        self.assertEqual(chat.send('你能删除、编辑、合并重复的记忆吗？每条有长度限制吗？'), '好，我都记下了。')
        self.assertEqual(len(requests), 4)
        self.assertEqual(len(fixture_memory_ids(self.memory)), 5)
        self.assertFalse(any('被拒绝' in line for line in output))
        request_bytes = len(json.dumps(requests[2], ensure_ascii=False).encode('utf-8'))
        self.assertGreater(request_bytes, 24000)
        self.assertLess(int(request_bytes * self.rate), self.cfg.provider['max_input_tokens'])

    def test_a_request_that_really_is_too_large_still_stops_before_saving(self):
        huge = self.message([self.call('hold', {'title': 't', 'content': 'c'}, 'h1')], reasoning='长' * 20000)
        output = []
        chat = Chat(self.cfg, self.store, self.budget, lambda messages, **_: (huge, 30000, 300, 0),
                    self.memory, self.tools, output=output.append)
        with self.assertRaisesRegex(RequestFailed, '长度上限'):
            chat.send('hi')
        self.assertEqual(len(fixture_memory_ids(self.memory)), 3)


class EnglishSearchThenSaveTests(SearchThenSaveTests):
    language = 'en'


class PendingDeletionChatTests(unittest.TestCase):
    def test_next_chat_message_asks_lan_and_tells_peter_the_outcome(self):
        store = Store(Path(tempfile.mkdtemp()))
        native = SimpleNamespace(process_pending_deletions=Mock(return_value=[
            'The deletion request for memory a1 was approved and executed.']))
        stop = Event()
        chat = SimpleNamespace(memory_tools=native, approval=lambda _: 'y', user_stop=stop,
                               store=store, cfg=SimpleNamespace(id='peter', name='Peter'))
        context = pending_deletion_context(chat)
        native.process_pending_deletions.assert_called_once_with(chat.approval, should_stop=stop.is_set)
        self.assertIn('The user has processed deletion requests', context)
        self.assertNotRegex(context, r'[\u3400-\u9fff]')
        native.process_pending_deletions.return_value = []
        self.assertIsNone(pending_deletion_context(chat))


if __name__ == '__main__':
    unittest.main()
