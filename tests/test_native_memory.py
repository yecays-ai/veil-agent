from contextlib import closing
import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch

from veil.brain.memory_agent import Memory, MemoryToolError
from veil.brain.memory_native import HOLD, NativeMemoryTools, ToolSet
from veil.autonomy.long_tasks import LongTaskStore
from veil.tools.tools_agent import permitted_tools
from veil.core.veil_agent import Budget, Character, Chat, RequestFailed, Store, build_self_description, memory_mode, pending_deletion_context


def _seed_brain_md(memory, key, raw, bucket='dynamic'):
    from veil.brain.storage import brain_events, brain_writer, veil_brain
    from veil.brain.memory_native import parse_frontmatter
    meta, body = parse_frontmatter(raw)
    if meta:
        body = raw.split('---', 2)[2].lstrip('\n')
    mtype = meta.get('type') or ('archived' if bucket == 'archive' else 'dynamic')
    title = meta.get('title') or key
    is_deleted = 1 if 'deleted_at:' in raw else 0
    fm_lines = raw.split('---', 2)[1] if raw.startswith('---') and raw.count('---') >= 2 else ''
    fm_extra = {}
    for line in fm_lines.splitlines():
        if ':' in line and not line.strip().startswith('-'):
            k, v = line.split(':', 1)
            fm_extra[k.strip()] = v.strip()
    is_hidden = 1 if (
        mtype in ('i', 'self', 'letter', 'plan', 'unknown')
        or fm_extra.get('source_tool') == 'letter'
        or '__letter__' in fm_extra.get('tags', '')
        or fm_extra.get('original_type') == 'self'
    ) else 0
    db_path = memory.brain_authority.db_path
    conn = sqlite3.connect(str(db_path))
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone():
            conn.executescript(veil_brain.SCHEMA)
        brain_writer.ensure_schema(conn)
        brain_events.ensure_schema(conn)
        pinned_val = 1 if str(fm_extra.get('pinned', '')).lower() == 'true' else 0
        conn.execute(
            'INSERT OR REPLACE INTO memories(id,bucket,file_rel,title,name,body,body_sha256,'
            'raw_markdown,raw_sha256,frontmatter_raw,frontmatter_json,created,importance,pinned,'
            'type,is_hidden,is_tombstone,is_deleted,extra_json) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (key, bucket, f'{bucket}/{key}.md', title, title, body, veil_brain.sha256_text(body),
             raw, veil_brain.sha256_text(raw), fm_lines, json.dumps(fm_extra, ensure_ascii=False),
             fm_extra.get('created', ''), int(meta.get('importance') or 5), pinned_val,
             mtype, is_hidden, 0, is_deleted, '{}'))
        conn.commit()
    finally:
        conn.close()
    memory.bucket_details_cache.pop(key, None)


class NativeMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'data')
        provider = {'model': 'fake', 'max_input_tokens': 20000, 'input_cny_per_million': Decimal(2),
                    'output_cny_per_million': Decimal(8), 'cached_input_cny_per_million': Decimal(1)}
        self.cfg = Character('fake', 'Example', 'fictional persona', 20, 1024, provider, 'fake',
            {'model': 'fake-embedding', 'input_cny_per_million': '0.07', 'mode': 'native'},
            {'enabled': False, 'folder': 'data/fake/workspace', 'max_steps': 4, 'max_result_bytes': 200})
        self.budget = Budget(self.store)
        self.model = Mock()
        self.memory = Memory(self.cfg, self.store, self.budget, self.model)
        self.memory.embedder = lambda: None
        self.addCleanup(self.memory.__exit__, None, None, None)
        files = SimpleNamespace(tools=[], capability_event=None, description='You have no file tools. ',
                                consume_capability_event=lambda: None,
                                invoke=lambda n, a, ap: ('This tool is not authorized for the current role.', '被拒绝', n),
                                preview_summary=lambda n, a: n)
        self.tools = ToolSet(files, NativeMemoryTools(self.memory, 200))
        self.output = []

    def _memory_count(self):
        conn = sqlite3.connect(str(self.memory.brain_authority.db_path), timeout=30)
        try:
            return conn.execute('SELECT COUNT(*) FROM memories WHERE is_deleted=0 AND is_tombstone=0').fetchone()[0]
        finally:
            conn.close()

    def test_catalog_pages_and_exact_read_preserve_current_unicode_text(self):
        native = self.tools.native
        native.max_result_bytes = 800
        originals = {}
        for i in range(8):
            key = f'm{i:03}'
            raw = f'---\nid: {key}\ntitle: 示例 {i}\n---\n' + '中文🙂 exact\n' * 220
            _seed_brain_md(self.memory, key, raw)
            originals[key] = raw
        cursor, ids = '', []
        while True:
            text, state, _ = native.invoke('memory_catalog', {'after': cursor})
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
            text, state, _ = native.invoke('memory_read', args)
            self.assertEqual(state, '成功')
            self.assertLessEqual(len(text.encode('utf-8')), 800)
            page = json.loads(text)
            parts.append(page['text'])
            offset, version = page['next_offset'], page['version']
            if offset is None:
                break
        self.assertEqual(''.join(parts), originals[ids[0]])

    def test_catalog_and_read_keep_hidden_legacy_rows_but_block_deleted_private_and_cross_role(self):
        native = self.tools.native
        native.max_result_bytes = 8192
        for folder, key, metadata in [('dynamic', 'visible', ''), ('dynamic', 'secret', 'dont_surface: true\n'),
                                      ('dynamic', 'deleted', 'deleted_at: 2026-01-01\n'),
                                      ('letters', 'letter', ''), ('_sources', 'source', '')]:
            raw = f'---\nid: {key}\ntitle: {key}\n{metadata}---\nprivate'
            _seed_brain_md(self.memory, key, raw, bucket=folder)
        self.memory.state['entries']['visible'] = {'hidden': True}
        self.assertEqual({item['memory_id'] for item in json.loads(native.invoke('memory_catalog', {})[0])['items']},
                         {'visible', 'secret'})
        for key in ('visible', 'secret'):
            self.assertEqual(native.invoke('memory_read', {'memory_id': key})[1], '成功')
        for key in ('deleted', 'letter', 'source', '../other', 'other'):
            self.assertEqual(native.invoke('memory_read', {'memory_id': key})[1], '被拒绝')

    def test_catalog_and_read_keep_visible_related_memory(self):
        native = self.tools.native
        native.max_result_bytes = 8192
        raw = ('---\nid: linked\ntitle: Linked fiction\ntype: dynamic\nrelation_links:\n'
               '- auto: true\n  type: same_event\n  target_bucket_id: normal\n---\n'
               'FICTIONAL_RELATED_MEMORY\n')
        _seed_brain_md(self.memory, 'linked', raw)

        catalog, state, _ = native.invoke('memory_catalog', {})
        self.assertEqual(state, '成功')
        self.assertEqual(json.loads(catalog)['items'], [{'memory_id': 'linked', 'title': 'Linked fiction', 'created': ''}])
        read, state, _ = native.invoke('memory_read', {'memory_id': 'linked'})
        self.assertEqual(state, '成功')
        self.assertIn('FICTIONAL_RELATED_MEMORY', json.loads(read)['text'])
        self.assertEqual(self.memory.context_visible([('linked', 'FICTIONAL_RELATED_MEMORY')]),
                         [('linked', 'FICTIONAL_RELATED_MEMORY')])

    def test_catalog_blocks_private_types_even_in_public_or_archive_folders(self):
        native = self.tools.native
        native.max_result_bytes = 8192
        for i, (folder, kind, extra) in enumerate([
                ('dynamic', 'i', ''), ('dynamic', 'self', ''), ('permanent', 'letter', ''),
                ('archive', 'archived', 'original_type: self\n'),
                ('dynamic', 'plan', ''), ('dynamic', 'unknown', ''),
                ('dynamic', 'permanent', 'source_tool: letter\n'),
                ('dynamic', 'permanent', 'tags: [__letter__]\n')]):
            raw = f'---\nid: private{i}\ntitle: Private\ntype: {kind}\n{extra}---\nsecret'
            _seed_brain_md(self.memory, f'private{i}', raw, bucket=folder)
            self.assertEqual(native.invoke('memory_read', {'memory_id': f'private{i}'})[1], '被拒绝')
        self.assertEqual(json.loads(native.invoke('memory_catalog', {})[0])['items'], [])

    def test_memory_read_tiny_budget_never_returns_a_stuck_success_cursor(self):
        native = self.tools.native
        native.max_result_bytes = 239
        key = 'a' * 100
        raw = f'---\nid: {key}\ntitle: Current\ntype: dynamic\n---\n中文'
        _seed_brain_md(self.memory, key, raw)
        result, state, _ = native.invoke('memory_read', {'memory_id': key})
        if state == '成功':
            page = json.loads(result)
            self.assertTrue(page['text'])
            self.assertGreater(page['next_offset'], 0)
        else:
            self.assertEqual(state, '出错')

    def test_exact_read_exposes_only_visible_related_story_refs(self):
        from veil.brain.storage.brain_events import upsert_event

        native = self.tools.native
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

        with patch.object(native.lookup, '_visible_records', side_effect=AssertionError('no catalog scan')):
            text = native.invoke('memory_read', {'memory_id': 'anchor'})[0]
            page = json.loads(text)
            self.assertEqual(page['related_memories'], [
                {'memory_id': key, 'title': f'{key} title'} for key in ('playlist', 'spare', 'third')])
            self.assertNotIn('playlist body', text)
            self.assertEqual(json.loads(native.invoke('memory_read', {'memory_id': 'playlist'})[0])['text'],
                             '---\nid: playlist\ntitle: playlist title\n---\nplaylist body')
            continuation = json.loads(native.invoke('memory_read', {
                'memory_id': 'anchor', 'offset': 1, 'version': page['version']})[0])
            self.assertNotIn('related_memories', continuation)
            self.assertEqual(continuation['text'], raw[1:1 + len(continuation['text'])])
            no_links = {k: v for k, v in page.items() if k != 'related_memories'}
            native.max_result_bytes = len(json.dumps(no_links, ensure_ascii=False).encode('utf-8'))
            self.assertEqual(json.loads(native.invoke('memory_read', {'memory_id': 'anchor'})[0]), no_links)

    def test_memory_read_rejects_changed_page_version(self):
        native = self.tools.native
        native.max_result_bytes = 8192
        raw1 = '---\nid: current\ntitle: Current\n---\n' + 'a' * 2000
        _seed_brain_md(self.memory, 'current', raw1)
        page = json.loads(native.invoke('memory_read', {'memory_id': 'current'})[0])
        raw2 = '---\nid: current\ntitle: Current\n---\nchanged'
        _seed_brain_md(self.memory, 'current', raw2)
        self.assertEqual(native.invoke('memory_read', {'memory_id': 'current', 'offset': 1,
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
        self.model.side_effect = [(r, 100, 20, 0) for r in replies]
        return Chat(self.cfg, self.store, self.budget, self.model, self.memory, self.tools,
                    output=self.output.append)

    def hold(self, title, content):
        return self.call('hold', {'title': title, 'content': content})

    def test_peter_saves_on_his_own_and_it_shows_in_memory_and_screen(self):
        chat = self.chat(self.message([self.hold('Blue lamp', 'lan likes the blue lamp because it was a gift.')]),
                         self.message(content='I will remember that.'))
        self.assertEqual(chat.send('I love this blue lamp, my sister gave it to me'), 'I will remember that.')
        self.assertEqual(self._memory_count(), 1)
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

    def test_invalid_or_oversized_save_never_reaches_brain(self):
        limit = self.tools.native._memory_limit()
        before = self._memory_count()
        result, state, _ = self.tools.invoke('hold', {'title': 'x', 'content': 'a' * 601})
        self.assertEqual(state, '成功', result)
        for args in ({'title': 'x', 'content': '  '}, {'title': '', 'content': 'a'},
                     {'title': 'x', 'content': 'a' * (limit + 1)}, {'content': 'no title'}):
            result, state, _ = self.tools.invoke('hold', args)
            self.assertEqual(state, '被拒绝', args)
        self.assertEqual(self._memory_count(), before + 1)

    def test_feel_is_not_offered_in_hold_schema(self):
        self.assertNotIn('feel', HOLD.inputSchema['properties'])
        calls = []
        orig = self.memory.brain_authority.call
        with patch.object(self.memory.brain_authority, 'call', side_effect=lambda n, a, **kw: calls.append((n, a)) or orig(n, a, **kw)):
            self.tools.invoke('hold', {'title': 't', 'content': 'c', 'feel': True})
        self.assertNotIn('feel', next(a for n, a in calls if n == 'hold'))

    def test_failed_save_is_reported_to_the_model_and_not_tracked(self):
        with patch.object(self.memory.brain_authority, 'call', side_effect=RuntimeError('fail')):
            result, state, _ = self.tools.invoke('hold', {'title': 't', 'content': 'c'})
        self.assertEqual(state, '出错')
        self.assertEqual(self.memory.state['entries'], {})

    def test_unconfirmed_save_is_not_claimed(self):
        with patch.object(self.memory.brain_authority, 'call', return_value='没有返回保存编号'):
            result, state, _ = self.tools.invoke('hold', {'title': 't', 'content': 'c'})
        self.assertEqual(state, '出错')
        self.assertIn('Do not claim the memory was saved', result)

    def test_search_hides_deleted_memories_and_truncates(self):
        self.tools.invoke('hold', {'title': 'a', 'content': 'lamp memory'})
        key = next(iter(self.memory.state['entries']))
        text, state, _ = self.tools.invoke('breath_search', {'query': 'lamp'})
        self.assertIn('lamp memory', text)
        self.assertIn(f'Memory ID: {key}', text)
        self.assertIn('Title: a', text)
        self.tools.invoke('hold', {'target_id': key, 'content': 'lamp memory: it was a gift from her sister.'})
        self.assertEqual(self._memory_count(), 1)
        self.assertEqual(self.memory.content_for(key, refresh=True), 'lamp memory: it was a gift from her sister.')
        self.memory.command(f'/delete {key}')
        self.memory.command(f'/delete {key} 确认')
        text, _, _ = self.tools.invoke('breath_search', {'query': 'lamp'})
        self.assertEqual(text, 'No relevant memories were found.')
        self.tools.invoke('hold', {'title': 'b', 'content': 'long ' * 110})
        self.tools.invoke('hold', {'title': 'c', 'content': 'long ' * 110 + 'again'})
        text, _, _ = self.tools.invoke('breath_search', {'query': 'long'})
        self.assertIn('[已截断]', text)

    def _two_search_hits_with_timeline(self):
        native = self.tools.native
        native.max_result_bytes = 330
        entries = {'a-001': '最近的长记忆' * 180, 'a-002': 'Earlier garden visit.'}
        native.events = Mock()
        native.events.event_map.return_value = {'a-001': 'event-new-long', 'a-002': 'event-old-visit'}
        self.memory.context_visible = Mock(side_effect=lambda hits: hits)
        self.memory.mark_surfaced = Mock()
        self.memory.title_for = Mock(side_effect=lambda key: '花园 ' + key)
        self.memory.content_for = Mock(side_effect=entries.get)
        response = '\n\n'.join(f'[bucket_id:{key}] garden' for key in entries)
        self.memory.call = Mock(return_value=response)
        return native, entries

    def test_search_does_not_cut_off_later_timeline_ids(self):
        native, entries = self._two_search_hits_with_timeline()
        text, state, _ = native.invoke('breath_search', {'query': 'garden'})
        self.assertEqual(state, '成功')
        self.assertIn('memory_timeline event_id: event-new-long]', text)
        self.assertIn('memory_timeline event_id: event-old-visit]', text)
        self.assertIn(entries['a-002'], text)
        self.assertIn('[已截断]', text)
        self.assertLessEqual(len(text.encode('utf-8')), native.max_result_bytes)
        self.assertEqual(native.search_results, entries)

    def test_search_keeps_hits_when_optional_timeline_mapping_cannot_be_read(self):
        native, entries = self._two_search_hits_with_timeline()
        native.events.event_map.side_effect = OSError('events ledger temporarily unavailable')
        text, state, _ = native.invoke('breath_search', {'query': 'garden'})
        self.assertEqual(state, '成功')
        self.assertIn('Memory ID: a-002', text)
        self.assertIn(entries['a-002'], text)
        self.assertNotIn('memory_timeline event_id:', text)
        self.assertEqual(native.search_results, entries)
        self.memory.mark_surfaced.assert_called_once_with(list(entries))

    def test_delete_still_works_on_memories_peter_saved(self):
        self.tools.invoke('hold', {'title': 'Blue lamp', 'content': 'A gift lamp.'})
        key = next(iter(self.memory.state['entries']))
        self.assertIn('确认请输入', self.memory.command(f'/delete {key}'))
        self.assertIn('已删除', self.memory.command(f'/delete {key} 确认'))
        self.assertEqual(self.memory.visible([(key, 'lamp')]), [])

    def test_deleted_memory_is_not_searchable_or_updatable_by_peter(self):
        self.tools.invoke('hold', {'title': 'Blue lamp', 'content': 'A gift lamp.'})
        key = next(iter(self.memory.state['entries']))
        self.memory.command(f'/delete {key}')
        self.memory.command(f'/delete {key} 确认')
        self.assertNotIn(key, self.tools.invoke('breath_search', {'query': 'lamp'})[0])
        text, state, _ = self.tools.invoke('hold', {'title': 'Blue lamp', 'content': 'More.', 'target_id': key})
        self.assertNotEqual(state, '成功')
        self.assertTrue(self.memory.state['entries'][key]['deleted'])

    def test_only_the_native_memory_tools_are_offered_and_delete_is_not_one_of_them(self):
        self.assertEqual({t['function']['name'] for t in permitted_tools(self.tools.tools)},
                         {'hold', 'breath_search', 'trace', 'memory_history', 'memory_catalog', 'memory_read'})
        result, state, _ = self.tools.invoke('trace', {'bucket_id': 'x', 'delete': True})
        self.assertEqual(state, '被拒绝')

    def test_self_description_tells_peter_he_saves_himself(self):
        self.assertEqual(memory_mode(self.memory), 'native')
        text = build_self_description(self.cfg, self.budget, 'native', self.tools)
        self.assertIn('you decide what to save', text)
        self.assertIn('hold', text)
        self.assertNotIn('every four completed rounds', text)
        self.assertNotIn('/forget', text)


class MemoryToolGuardTests(unittest.TestCase):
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
        self.raw = '---\nid: mem001\ntitle: Old title\ntags: [keep]\n---\nold memory body\n'
        _seed_brain_md(self.memory, 'mem001', self.raw)
        self.files = SimpleNamespace(tools=[], capability_event=None, description='files ',
            consume_capability_event=lambda: None, announce_autonomy=lambda: None,
            invoke=lambda n, a, ap: ('denied', '被拒绝', n), preview_summary=lambda n, a: n)
        self.tools = ToolSet(self.files, NativeMemoryTools(self.memory))

    def call(self, name, args, approval=None):
        return self.tools.invoke(name, args, approval)

    def test_trace_saves_full_previous_markdown_and_history_is_read_only(self):
        result, state, _ = self.call('trace', {'bucket_id': 'mem001', 'content': 'corrected memory',
                                               'why_remembered': 'fix a mistake'})
        self.assertEqual(state, '成功')
        before_body = self.memory.content_for('mem001', refresh=True)
        before_raw = self.memory.raw_content_for('mem001')
        before_versions = self.memory.store.read('fake/memory-versions.jsonl')
        self.assertIn('old memory body', before_versions[0]['old_content'])
        history, history_state, _ = self.call('memory_history', {'memory_id': 'mem001'})
        self.assertEqual(history_state, '成功')
        self.assertIn('old memory body', history)
        self.assertEqual(self.memory.content_for('mem001', refresh=True), before_body)
        self.assertEqual(self.memory.raw_content_for('mem001'), before_raw)
        self.assertEqual(self.memory.store.read('fake/memory-versions.jsonl'), before_versions)

    def test_trace_wrapper_readback_resolves_full_progress_task_without_extra_progress(self):
        tasks = LongTaskStore(self.store, 'fake')
        _, state, _ = tasks.invoke('long_task_update', {
            'action': 'create', 'title': 'Correct fictional memory', 'goal': 'Verify the correction.'})
        self.assertEqual(state, '成功')
        task_id = tasks.read()['task_id']
        for index in range(40):
            _, state, _ = tasks.invoke('long_task_update', {
                'action': 'update', 'task_id': task_id,
                'progress_update': f'Fictional verified step {index + 1}.'})
            self.assertEqual(state, '成功')
        args = {'bucket_id': 'mem001', 'content': 'corrected memory'}
        target = tasks.checkpoint_target('trace', args, self.tools.preview_summary('trace', args))
        self.assertEqual(target, 'mem001')
        self.assertEqual(tasks.before_tool('trace', target, autonomy=True, args=args), (None, True))
        operation_id = tasks.read()['pending_action']['operation_id']
        result, state, changed_title = self.call('trace', args)
        self.assertEqual(state, '成功', result)
        self.assertIn('旧版本已留档', changed_title)
        tasks.finish_tool('trace', target, '出错')

        tasks.set_tool_step(1)
        tasks.observe_tool_result('memory_read', target, '成功',
                                  '{"memory_id":"mem001","text":"wrong","next_offset":null}')
        self.assertIsNone(tasks.read()['pending_action']['verified_in_step'])
        readback, read_state, _ = self.call('memory_read', {'memory_id': 'mem001'})
        self.assertEqual(read_state, '成功', readback)
        tasks.observe_tool_result('memory_read', target, read_state, readback)
        tasks.set_tool_step(2)
        _, state, _ = tasks.invoke('long_task_update', {
            'action': 'update', 'task_id': task_id, 'resolve_pending': True,
            'pending_operation_id': operation_id})
        self.assertEqual(state, '成功')
        reopened = LongTaskStore(self.store, 'fake')
        saved = reopened.read()
        self.assertEqual(len(saved['progress']), 40)
        self.assertIsNone(saved['pending_action'])
        self.assertEqual(saved['tool_events'][-1]['target'], 'mem001')
        self.assertEqual(saved['tool_events'][-1]['state'], '经检查确认')

    def test_archived_memory_cannot_be_traced_or_read_from_history(self):
        archived = self.raw.replace('tags: [keep]', 'tags: [keep]\ntype: archived')
        _seed_brain_md(self.memory, 'mem001', archived, bucket='archive')
        result, state, _ = self.call('trace', {'bucket_id': 'mem001', 'content': 'changed'})
        self.assertEqual(state, '被拒绝')
        self.assertEqual(self.call('memory_history', {'memory_id': 'mem001'})[1], '被拒绝')

    def test_history_rechecks_live_visibility_before_returning_old_text(self):
        self.memory.store.append('fake/memory-versions.jsonl', {
            'time': '2026-10-22T00:00:00Z', 'memory_id': 'mem001', 'fields': ['content'],
            'old_content': 'FICTIONAL_HIDDEN_HISTORY', 'operation_reason': 'fictional edit',
            'why_remembered': 'fictional reason',
        })
        archived = self.raw.replace('tags: [keep]', 'tags: [keep]\ntype: archived')
        _seed_brain_md(self.memory, 'mem001', archived, bucket='archive')

        hidden, state, _ = self.call('memory_history', {'memory_id': 'mem001'})
        self.assertEqual(state, '被拒绝')
        self.assertNotIn('FICTIONAL_HIDDEN_HISTORY', hidden)

        _seed_brain_md(self.memory, 'mem001', self.raw)
        self.memory.state['entries'].setdefault('mem001', {})['hidden'] = True
        restored, state, _ = self.call('memory_history', {'memory_id': 'mem001'})
        self.assertEqual(state, '成功')
        self.assertIn('FICTIONAL_HIDDEN_HISTORY', restored)

        self.memory.state['entries']['mem001']['delete_pending'] = True
        hidden, state, _ = self.call('memory_history', {'memory_id': 'mem001'})
        self.assertEqual(state, '被拒绝')
        self.assertNotIn('FICTIONAL_HIDDEN_HISTORY', hidden)

    def test_trace_archive_can_be_restored_through_the_same_tool(self):
        result, state, _ = self.call('trace', {'bucket_id': 'mem001', 'archive': True,
                                               'edit_reason': 'archive it'})
        self.assertEqual(state, '成功', result)
        self.assertFalse(self.memory.refresh_visibility('mem001'))
        self.assertTrue(self.memory.is_archived('mem001'))
        result, state, _ = self.call('trace', {'bucket_id': 'mem001', 'restore': True,
                                               'edit_reason': 'bring it back'})
        self.assertEqual(state, '成功', result)
        self.assertTrue(self.memory.refresh_visibility('mem001'))
        self.assertTrue(self.memory.is_archived('mem001') is False)

    def test_live_delete_requires_ui_approval_and_rejection_does_not_mutate(self):
        prompts = []
        result, state, _ = self.call('trace', {'bucket_id': 'mem001', 'delete': True,
                                               'delete_reason': 'not useful'},
                                     lambda prompt: prompts.append(prompt) or 'n')
        self.assertEqual(state, '被拒绝')
        self.assertIn('用户 did not approve the deletion', result)
        self.assertIn('not useful', prompts[0])
        self.assertEqual(self.memory.content_for('mem001', refresh=True).strip(), 'old memory body')
        result, state, _ = self.call('trace', {'bucket_id': 'mem001', 'delete': True,
                                               'delete_reason': 'approved'}, lambda _: 'y')
        self.assertEqual(state, '成功')
        self.assertIn('用户 approved', result)
        self.assertTrue(self.memory.state['entries']['mem001']['deleted'])

    def test_memory_title_cannot_authorize_deletion(self):
        _seed_brain_md(self.memory, 'mem001', self.raw.replace('title: Old title', 'title: safe to delete'))
        result, state, _ = self.call('trace', {'bucket_id': 'mem001', 'delete': True,
                                               'delete_reason': 'test'})
        self.assertEqual(state, '被拒绝')
        self.assertIn('用户 did not approve the deletion', result)
        self.assertIn('old memory body', self.memory.content_for('mem001', refresh=True))

    def test_approved_delete_forwards_only_the_approved_target_and_operation(self):
        approval = Mock(return_value='y')
        calls = []
        orig = self.memory.brain_authority.call
        with patch.object(self.memory.brain_authority, 'call', side_effect=lambda n, a, **kw: calls.append((n, a)) or orig(n, a, **kw)):
            self.assertEqual(self.call('trace', {'bucket_id': 'mem001', 'delete': True,
                'delete_reason': 'synthetic request', 'content': 'unrelated edit'}, approval)[1], '成功')
            approval.assert_called_once()
            self.assertEqual(calls, [('trace', {'bucket_id': 'mem001', 'delete': True})])
            calls.clear()
            self.assertEqual(self.call('trace', {'bucket_id': 'another', 'delete': True,
                'delete_reason': 'synthetic request'})[1], '被拒绝')
            self.assertEqual(calls, [])

    def test_autonomous_pending_delete_executes_only_after_explicit_approval(self):
        self.tools.set_autonomy(True)
        self.call('trace', {'bucket_id': 'mem001', 'delete': True, 'delete_reason': 'synthetic'})
        self.assertFalse(self.memory.deleted_for('mem001'))
        self.tools.native.process_pending_deletions(lambda _: 'y')
        self.assertEqual(self.memory.store.read('fake/delete-requests.jsonl')[-1]['status'], 'approved')
        self.assertIsNone(self.memory.content_for('mem001', refresh=True))

    def test_stop_during_pending_deletion_keeps_request_and_memory(self):
        self.tools.set_autonomy(True)
        self.call('trace', {'bucket_id': 'mem001', 'delete': True, 'delete_reason': 'synthetic'})
        stop = Event()

        def approve_then_stop(_):
            stop.set()
            return 'y'

        chat = SimpleNamespace(tools=self.tools, approval=approve_then_stop, user_stop=stop)
        self.assertIsNone(pending_deletion_context(chat))
        self.assertEqual(self.memory.store.read('fake/delete-requests.jsonl')[-1]['status'], 'pending')
        self.assertIn('old memory body', self.memory.content_for('mem001', refresh=True))

    def test_autonomous_delete_is_queued_and_refusal_closes_request(self):
        self.tools.set_autonomy(True)
        result, state, _ = self.call('trace', {'bucket_id': 'mem001', 'delete': True,
                                               'delete_reason': 'duplicate'})
        self.assertEqual(state, '成功')
        self.assertEqual(self.memory.store.read('fake/delete-requests.jsonl')[-1]['status'], 'pending')
        self.tools.set_autonomy(False)
        with patch.object(self.memory, 'raw_content_for', side_effect=AssertionError('denied, no snapshot')):
            notes = self.tools.native.process_pending_deletions(lambda _: 'n')
        self.assertIn('pending marker was removed', notes[0])
        self.assertEqual(self.memory.store.read('fake/delete-requests.jsonl')[-1]['status'], 'rejected')
        self.assertEqual(self.memory.store.read('fake/memory-versions.jsonl'), [])
        self.assertIn('old memory body', self.memory.content_for('mem001', refresh=True))
        self.assertEqual(self.tools.native.process_pending_deletions(lambda _: self.fail('asked again')), [])

    def test_autonomous_delete_recognizes_manual_deletion(self):
        self.tools.set_autonomy(True)
        self.call('trace', {'bucket_id': 'mem001', 'delete': True, 'delete_reason': 'duplicate'})
        deleted = self.raw.replace('---\n', '---\ndeleted_at: 2026-10-21\n', 1)
        _seed_brain_md(self.memory, 'mem001', deleted)
        prompts = []
        self.tools.native.process_pending_deletions(lambda prompt: prompts.append(prompt) or 'y')
        rows = self.memory.store.read('fake/delete-requests.jsonl')
        self.assertEqual(rows[-1]['status'], 'approved_external')
        self.assertEqual(prompts, [])

    def test_disallowed_delete_parameters_never_reach_brain(self):
        with patch.object(self.memory.brain_authority, 'call') as mocked:
            result, state, _ = self.call('trace', {'bucket_id': 'mem001', 'hard_delete': True})
        self.assertEqual(state, '被拒绝')
        mocked.assert_not_called()

    def test_trace_rejects_non_boolean_delete_before_any_side_effect(self):
        for autonomous in (False, True):
            self.tools.set_autonomy(autonomous)
            for value in (None, '', 'invalid', [], {}):
                with self.subTest(autonomous=autonomous, kind=type(value).__name__):
                    approval = Mock(return_value='y')
                    result, state, _ = self.call('trace', {
                        'bucket_id': 'mem001', 'delete': value,
                        'delete_reason': 'synthetic request'}, approval)
                    self.assertEqual(state, '被拒绝')
                    approval.assert_not_called()
                    self.assertEqual(self.memory.content_for('mem001', refresh=True).strip(), 'old memory body')
                    self.assertEqual(self.memory.store.read('fake/memory-versions.jsonl'), [])
                    self.assertEqual(self.memory.store.read('fake/delete-requests.jsonl'), [])

    def test_trace_edit_forwards_only_canonical_non_delete_flag(self):
        approval = Mock(side_effect=AssertionError('edits need no deletion approval'))
        calls = []
        orig = self.memory.brain_authority.call
        with patch.object(self.memory.brain_authority, 'call', side_effect=lambda n, a, **kw: calls.append((n, a)) or orig(n, a, **kw)):
            for extra in ({}, {'delete': False}):
                self.assertEqual(self.call('trace', {
                    'bucket_id': 'mem001', 'content': 'safe edit', **extra}, approval)[1], '成功')
                self.assertIs(calls[-1][1]['delete'], False)

    def test_dream_is_no_longer_offered(self):
        self.assertNotIn('dream', {tool.name for tool in self.tools.native.tools})
        result, state, _ = self.call('dream', {})
        self.assertNotEqual(state, '成功')

    def test_lost_hold_reply_is_persisted_and_never_replayed_after_restart(self):
        committed = []

        def commit_then_lose_reply(name, args, **kw):
            if name == 'hold':
                committed.append(dict(args))
                raise MemoryToolError('unknown')
            return ''

        with patch.object(self.memory.brain_authority, 'call', side_effect=commit_then_lose_reply):
            result, state, _ = self.call('hold', {'title': 'Lost reply', 'content': 'FICTIONAL_ONCE'})
        self.assertEqual(state, '出错')
        self.assertIn('unconfirmed', result)
        self.assertEqual(len(committed), 1)
        pending = self.memory.pending_writes
        self.assertEqual(len(pending), 1)
        self.assertNotIn('pending_writes', self.memory.state)
        self.assertNotIn('FICTIONAL_ONCE', json.dumps(pending))
        journal = self.memory.store.read('fake/memory/_agent/write-reconciliation.jsonl')
        self.assertEqual([row['status'] for row in journal[-2:]], ['submitted', 'unconfirmed'])
        self.assertNotIn('FICTIONAL_ONCE', json.dumps(journal))

        self.memory.__exit__(None, None, None)
        reopened = Memory(self.cfg, self.store, self.memory.budget, Mock())
        reopened.embedder = lambda: None
        self.addCleanup(reopened.__exit__, None, None, None)
        native = NativeMemoryTools(reopened, 200)
        with patch.object(reopened.brain_authority, 'call', side_effect=commit_then_lose_reply):
            result, state, _ = native.invoke('hold', {'title': 'Lost reply', 'content': 'FICTIONAL_ONCE'})
        self.assertEqual(state, '出错')
        self.assertIn('not sent again', result)
        self.assertEqual(len(committed), 1)

    def test_lost_trace_reply_stays_pending_and_is_not_sent_twice(self):
        calls = []

        def commit_then_lose_reply(name, args, **kw):
            if name == 'trace':
                calls.append(dict(args))
                raise MemoryToolError('unknown')
            return ''

        args = {'bucket_id': 'mem001', 'content': 'FICTIONAL_TRACE_RESULT'}
        with patch.object(self.memory.brain_authority, 'call', side_effect=commit_then_lose_reply):
            result, state, _ = self.call('trace', args)
            self.assertEqual(state, '出错')
            self.assertIn('previous version was archived', result)
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(self.memory.pending_writes), 1)
            result, state, _ = self.call('trace', args)
            self.assertEqual(state, '出错')
            self.assertIn('not sent again', result)
            self.assertEqual(len(calls), 1)

    def test_closed_hold_is_recorded_as_not_submitted_and_can_retry(self):
        with patch.object(self.memory.brain_authority, 'call', side_effect=MemoryToolError('closed')):
            result, state, _ = self.call('hold', {'title': 'Closed', 'content': 'FICTIONAL_NO_SEND'})
        self.assertEqual(state, '出错')
        self.assertIn('before this save was submitted', result)
        self.assertEqual(self.memory.pending_writes, [])
        journal = self.memory.store.read('fake/memory/_agent/write-reconciliation.jsonl')
        self.assertEqual([row['status'] for row in journal[-2:]], ['submitted', 'not_submitted'])

        result, state, _ = self.call('hold', {'title': 'Closed', 'content': 'FICTIONAL_NO_SEND'})
        self.assertEqual(state, '成功')
        self.assertEqual(len(self.memory.state['entries']), 1)

    def test_connection_before_dispatch_is_not_left_pending(self):
        with patch.object(self.memory.brain_authority, 'call', side_effect=MemoryToolError('connection')):
            result, state, _ = self.call('hold', {'title': 'Pre-dispatch', 'content': 'FICTIONAL_NO_QUEUE'})
        self.assertEqual(state, '出错')
        self.assertIn('before this save was submitted', result)
        self.assertEqual(self.memory.pending_writes, [])
        journal = self.memory.store.read('fake/memory/_agent/write-reconciliation.jsonl')
        self.assertEqual([row['status'] for row in journal[-2:]], ['submitted', 'not_submitted'])

    def test_native_tool_schemas_are_bounded_and_exclude_retired_tools(self):
        names = {tool.name for tool in self.tools.native.tools}
        self.assertIn('trace', names)
        self.assertNotIn('dream', names)
        for removed in ('letter_write', 'letter_read', 'letter_lock_update', 'anchor', 'release',
                        'plan', 'pulse', 'I', 'grow'):
            self.assertNotIn(removed, names)
        trace = next(t for t in self.tools.native.tools if t.name == 'trace')
        self.assertLess(len(trace.description.encode('utf-8')), 2200)
        self.assertIn('edit_reason', trace.description)
        self.assertIn('why_remembered', trace.description)
        self.assertIn('edit_reason', trace.inputSchema['properties'])
        for refused in ('hard_delete', 'deletion_request_id', 'deletion_decision', 'deletion_ai_reason'):
            self.assertNotIn(refused, trace.inputSchema['properties'])

    def test_hold_target_archives_complete_markdown_before_rewrite(self):
        original = ('---\nid: mem001\ntitle: Old title\ntags: [keep]\n'
                    'meaning: old meaning metadata\n---\nold memory body\n')
        _seed_brain_md(self.memory, 'mem001', original)
        self.tools.native.search_results['mem001'] = 'old memory body\n'

        result, state, _ = self.call('hold', {'target_id': 'mem001', 'content': 'added detail',
                                               'why_remembered': 'the event matters'})

        self.assertEqual(state, '成功')
        self.assertIn('previous version was archived', result)
        versions = self.memory.store.read('fake/memory-versions.jsonl')
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]['old_content'], original)
        self.assertEqual(versions[0]['operation_reason'], 'hold(target_id) 重写')
        self.assertEqual(versions[0]['why_remembered'], 'the event matters')
        self.assertEqual(self.memory.content_for('mem001', refresh=True), 'added detail')
        history, history_state, _ = self.call('memory_history', {'memory_id': 'mem001'})
        self.assertEqual(history_state, '成功')
        self.assertIn('old meaning metadata', history)
        self.assertIn('Reason for this operation: hold(target_id) 重写', history)
        self.assertIn('Why this memory matters (why_remembered): the event matters', history)

    def test_hold_target_accepts_automatically_recalled_memory_but_not_unseen_ones(self):
        rejected, state, _ = self.call('hold', {'target_id': 'mem001', 'content': 'added detail'})
        self.assertEqual(state, '被拒绝')
        self.assertIn('you were shown', rejected)
        self.assertEqual(self.memory.content_for('mem001', refresh=True).strip(), 'old memory body')
        self.memory.mark_surfaced(['mem001'])
        result, state, _ = self.call('hold', {'target_id': 'mem001', 'content': 'added detail'})
        self.assertEqual(state, '成功')
        self.assertEqual(self.memory.content_for('mem001', refresh=True), 'added detail')
        self.assertEqual(len(self.memory.store.read('fake/memory-versions.jsonl')), 1)

    def test_hold_target_accepts_a_memory_that_was_just_read(self):
        rejected, state, _ = self.call('hold', {'target_id': 'mem001', 'content': 'added detail'})
        self.assertEqual(state, '被拒绝')
        read, state, _ = self.call('memory_read', {'memory_id': 'mem001'})
        self.assertEqual(state, '成功')
        result, state, _ = self.call('hold', {'target_id': 'mem001', 'content': 'added detail'})
        self.assertEqual(state, '成功', result)
        self.assertEqual(self.memory.content_for('mem001', refresh=True), 'added detail')

    def test_a_refused_read_does_not_make_a_memory_editable(self):
        _, state, _ = self.call('memory_read', {'memory_id': 'does-not-exist'})
        self.assertEqual(state, '被拒绝')
        self.assertNotIn('does-not-exist', self.memory.surfaced_ids)

    def test_a_refused_read_of_an_archived_memory_does_not_make_it_editable(self):
        archived = self.raw.replace('tags: [keep]', 'tags: [keep]\ntype: archived')
        _seed_brain_md(self.memory, 'mem001', archived, bucket='archive')
        _, state, _ = self.call('memory_read', {'memory_id': 'mem001'})
        self.assertEqual(state, '被拒绝')
        self.assertNotIn('mem001', self.memory.surfaced_ids)

    def test_hold_target_refuses_surfaced_memory_that_became_archived(self):
        self.memory.mark_surfaced(['mem001'])
        archived = self.raw.replace('tags: [keep]', 'tags: [keep]\ntype: archived')
        _seed_brain_md(self.memory, 'mem001', archived, bucket='archive')
        result, state, _ = self.call('hold', {'target_id': 'mem001', 'content': 'added detail'})
        self.assertEqual(state, '被拒绝')
        self.assertEqual(self.memory.content_for('mem001', refresh=True).strip(), 'old memory body')

    def test_surfaced_memory_list_is_bounded(self):
        self.memory.mark_surfaced([f'm{i}' for i in range(Memory.SURFACED_LIMIT + 10)])
        self.assertEqual(len(self.memory.surfaced_ids), Memory.SURFACED_LIMIT)
        self.assertNotIn('m0', self.memory.surfaced_ids)

    def test_trace_separates_edit_reason_from_why_remembered(self):
        original = self.raw.replace('tags: [keep]', 'tags: [keep]\nmeaning: old meaning metadata')
        _seed_brain_md(self.memory, 'mem001', original)

        result, state, _ = self.call('trace', {'bucket_id': 'mem001', 'content': 'updated body',
            'why_remembered': 'why this memory matters', 'edit_reason': 'corrected the interpretation'})

        self.assertEqual(state, '成功')
        self.assertIn('Reason for this operation: corrected the interpretation', result)
        version = self.memory.store.read('fake/memory-versions.jsonl')[0]
        self.assertEqual(version['operation_reason'], 'corrected the interpretation')
        self.assertEqual(version['why_remembered'], 'why this memory matters')
        self.assertIn('meaning: old meaning metadata', version['old_content'])
        history = self.call('memory_history', {'memory_id': 'mem001'})[0]
        self.assertIn('Reason for this operation: corrected the interpretation', history)
        self.assertIn('Why this memory matters (why_remembered): why this memory matters', history)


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


class SearchThenSaveTests(unittest.TestCase):
    """Real-chat shape: persona and memories, two searches, then two saves in one turn."""
    language = 'zh'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'data')
        provider = {'model': 'fake', 'max_input_tokens': 32768, 'input_cny_per_million': Decimal(2),
                    'output_cny_per_million': Decimal(8), 'cached_input_cny_per_million': Decimal(1)}
        persona, self.old_memory, self.thinking, self.talk, self.limit_text, self.rate = SAMPLES[self.language]
        self.cfg = Character('fake', 'Example', persona, 20, 1024, provider, 'fake',
            {'model': 'fake-embedding', 'input_cny_per_million': '0.07', 'mode': 'native'},
            {'enabled': False, 'folder': 'data/fake/workspace', 'max_steps': 6, 'max_result_bytes': 8192})
        self.budget = Budget(self.store)
        self.memory = Memory(self.cfg, self.store, self.budget, Mock())
        self.memory.embedder = lambda: None
        for i in range(3):
            key = f'{i:012x}'
            raw = f'---\nid: {key}\ntitle: Fictional memory\ntype: dynamic\n---\nmemory {i}: ' + self.old_memory
            _seed_brain_md(self.memory, key, raw)
        self.memory.refresh_opening()
        self.addCleanup(self.memory.__exit__, None, None, None)
        files = SimpleNamespace(tools=[], capability_event=None, description='You have no file tools. ',
                                consume_capability_event=lambda: None)
        self.tools = ToolSet(files, NativeMemoryTools(self.memory, 8192))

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
            self.message([self.call('breath_search', {'query': '蓝色 喜欢的原因'}, 's1')]),
            self.message([self.call('breath_search', {'query': '重复 记忆'}, 's2')]),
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
        self.assertEqual(len(self.memory.state['entries']), 2)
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
        self.assertEqual(self.memory.state['entries'], {})


class EnglishSearchThenSaveTests(SearchThenSaveTests):
    language = 'en'


class PendingDeletionChatTests(unittest.TestCase):
    def test_next_chat_message_asks_lan_and_tells_peter_the_outcome(self):
        from veil.core.veil_agent import pending_deletion_context
        store = Store(Path(tempfile.mkdtemp()))
        native = SimpleNamespace(process_pending_deletions=Mock(return_value=[
            'The deletion request for memory a1 was approved and executed.']))
        stop = Event()
        chat = SimpleNamespace(tools=SimpleNamespace(native=native), approval=lambda _: 'y', user_stop=stop,
                               store=store, cfg=SimpleNamespace(id='peter', name='Peter'))
        context = pending_deletion_context(chat)
        native.process_pending_deletions.assert_called_once_with(chat.approval, should_stop=stop.is_set)
        self.assertIn('The user has processed deletion requests', context)
        self.assertNotRegex(context, r'[\u3400-\u9fff]')
        native.process_pending_deletions.return_value = []
        self.assertIsNone(pending_deletion_context(chat))


if __name__ == '__main__':
    unittest.main()
