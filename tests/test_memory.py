import json
import sqlite3
import struct
from decimal import Decimal
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from veil.brain.memory_agent import Memory, MemoryToolError, memory_dir, ordinary_hits
from veil.brain.storage import brain_events, brain_writer, veil_brain
from veil.core.veil_agent import Budget, Character, Chat, Store, UserError


def seed_brain_memory(memory, memory_id, content, *, title='Fictional memory',
                      created='2026-10-20T10:00:00', importance=5, pinned=False,
                      bucket='dynamic', mtype=None, is_deleted=0, is_tombstone=0,
                      why_remembered='', vector=None):
    """Insert or replace one memory row directly in Brain SQLite for tests."""
    mtype = mtype or ('archived' if bucket == 'archive' else bucket)
    raw = (
        f'---\nid: {memory_id}\ntitle: {title}\ncreated: {created}\n'
        f'importance: {importance}\npinned: {str(bool(pinned)).lower()}\n'
        f'type: {mtype}\n---\n{content}'
    )
    conn = sqlite3.connect(str(memory.brain_authority.db_path), timeout=30)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone():
            conn.executescript(veil_brain.SCHEMA)
        brain_writer.ensure_schema(conn)
        brain_events.ensure_schema(conn)
        conn.execute(
            'INSERT OR REPLACE INTO memories(id,bucket,file_rel,title,name,body,body_sha256,'
            'raw_markdown,raw_sha256,frontmatter_raw,frontmatter_json,created,importance,pinned,'
            'why_remembered,type,is_hidden,is_tombstone,is_deleted,extra_json) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (memory_id, bucket, f'{bucket}/{memory_id}.md', title, title, content,
             veil_brain.sha256_text(content), raw, veil_brain.sha256_text(raw), '', '{}',
             created, importance, int(bool(pinned)), why_remembered, mtype, 0,
             int(bool(is_tombstone)), int(bool(is_deleted)), '{}'))
        if vector is not None:
            blob = struct.pack(f'<{len(vector)}f', *vector)
            conn.execute(
                'INSERT OR REPLACE INTO vectors(memory_id,dim,vector,vector_sha256,updated_at,content_hash) '
                'VALUES(?,?,?,?,?,?)',
                (memory_id, len(vector), blob, veil_brain.sha256_bytes(blob),
                 created, veil_brain.sha256_text(content)))
        conn.commit()
    finally:
        conn.close()
    memory.bucket_details_cache.pop(memory_id, None)


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'data')
        self.cfg = Character('fake', 'Example', 'fictional persona', 20, 1024,
            {'model': 'fake', 'base_url': 'https://example.invalid/v1',
             'max_input_tokens': 10000, 'input_cny_per_million': Decimal(2),
             'output_cny_per_million': Decimal(8), 'cached_input_cny_per_million': Decimal(1)}, 'fake',
            {'model': 'fake-embedding', 'base_url': 'https://example.invalid/v1',
             'dimensions': 3, 'input_cny_per_million': '0.07'})
        self.budget = Budget(self.store)
        self.model = Mock()
        self.memory = self.open()

    def open(self):
        memory = Memory(self.cfg, self.store, self.budget, self.model)
        memory.embedder = lambda: None
        self.addCleanup(memory.__exit__, None, None, None)
        return memory

    def save(self, content='Fictional memory body', title='Fictional memory'):
        args = {'content': content, 'title': title}
        text = self.memory.call('hold', args)
        self.memory.record_native(args, text)
        return self.memory.created_id(text)

    def _brain_row(self, memory, memory_id):
        conn = sqlite3.connect(str(memory.brain_authority.db_path), timeout=30)
        try:
            return conn.execute(
                'SELECT id, is_deleted, bucket FROM memories WHERE id = ?',
                (memory_id,)).fetchone()
        finally:
            conn.close()

    def test_delete_needs_confirmation_then_removes_the_memory_from_list_and_recall(self):
        key = self.save()
        asked = self.memory.command(f'/delete {key}')
        self.assertIn(f'/delete {key} 确认', asked)
        self.assertIn('不能恢复', asked)
        self.assertNotIn('/forget', asked)
        self.assertEqual(self._brain_row(self.memory, key)[1], 0)
        done = self.memory.command(f'/delete {key} 确认')
        self.assertIn('已删除', done)
        self.assertIn('不能恢复', done)
        self.assertIsNone(self._brain_row(self.memory, key))
        self.assertNotIn(key, self.memory.command('/memory'))
        self.assertEqual(self.memory.visible([(key, 'x')]), [])
        self.assertIn('没有这个记忆编号', self.memory.command(f'/delete {key} 确认'))

    def test_confirmed_delete_erases_the_file_and_local_copies(self):
        key, other = self.save('secret body'), self.save('kept body')
        self.memory.command(f'/delete {key}')
        self.assertIn('抹掉', self.memory.command(f'/delete {key} 确认'))
        self.assertIsNone(self._brain_row(self.memory, key))
        self.assertIsNotNone(self._brain_row(self.memory, other))
        entry = self.memory.state['entries'][key]
        self.assertEqual((entry['title'], entry.get('text')), ('', None))
        self.assertTrue(entry['erased'])
        self.assertEqual(self.memory.visible([(key, 'x')]), [])
        self.assertNotIn('secret body', self.store.read('fake/memory/_agent/state.jsonl')[-1]['state'].__repr__())

    def test_unconfirmed_delete_erases_nothing_until_retried(self):
        key = self.save('secret body')
        self.memory.command(f'/delete {key}')
        with patch.object(self.memory.brain_authority, 'call', side_effect=RuntimeError('fictional failure')):
            self.memory.command(f'/delete {key} 确认')
        self.assertIsNotNone(self._brain_row(self.memory, key))
        reopened = self.open()
        self.assertIsNotNone(self._brain_row(reopened, key))
        reopened.command(f'/delete {key}')
        self.assertIsNone(self._brain_row(reopened, key))

    def test_memories_deleted_before_erase_existed_are_erased_once_on_start(self):
        key = self.save('old secret')
        self.memory.call('trace', {'bucket_id': key, 'delete': True})
        with self.memory.mutex:
            self.memory.state['entries'][key].update(hidden=True, deleted=True)
            self.memory.persist()
        archived = self.save('archived not deleted')
        self.memory.call('trace', {'bucket_id': archived, 'archive': True})
        reopened = self.open()
        self.assertIsNone(self._brain_row(reopened, key))
        self.assertIsNotNone(self._brain_row(reopened, archived))
        self.assertIn('彻底抹掉 1 条', ' '.join(reopened.notices()))
        self.assertEqual(self.open().notices(), [])

    def test_failed_delete_stays_blocked_after_restart_and_can_be_retried(self):
        kept, deleted = self.save('kept body'), self.save('deleted body')
        self.memory.command(f'/delete {deleted}')
        with patch.object(self.memory.brain_authority, 'call', side_effect=RuntimeError('fictional failure')):
            self.assertIn('没能确认', self.memory.command(f'/delete {deleted} 确认'))
        reopened = self.open()
        self.assertEqual(reopened.visible([(kept, 'x'), (deleted, 'y')]), [(kept, 'x')])
        self.assertNotIn(deleted, reopened.command('/memory'))
        self.assertIn('已删除', reopened.command(f'/delete {deleted}') + reopened.command(f'/delete {deleted} 确认'))
        self.assertIsNone(self._brain_row(reopened, deleted))

    def test_hide_commands_are_retired_and_change_nothing(self):
        key = self.save()
        for command in (f'/forget {key}', f'/forget {key} 确认', f'/restore {key}'):
            self.assertIn('隐藏功能已取消', self.memory.command(command))
        self.assertIn(key, self.memory.command('/memory'))
        self.assertNotIn('/forget', self.memory.command('/memory'))
        self.assertEqual(self.memory.visible([(key, 'x')]), [(key, 'x')])

    def test_state_file_keeps_only_the_newest_snapshot(self):
        path = 'fake/memory/_agent/state.jsonl'
        state = self.store.read(path)[-1]['state']
        for _ in range(3):
            self.store.append(path, {'state': state})  # A pre-092 file with many snapshots.
        self.assertGreater(len(self.store.read(path)), 1)
        reopened = self.open()
        self.assertEqual(len(self.store.read(path)), 1)
        key = self.save()
        reopened.persist()
        self.assertEqual(len(self.store.read(path)), 1)
        self.assertEqual(self.store.read(path)[0]['state'], reopened.state)
        self.assertFalse((self.store.root / (path + '.tmp')).exists())
        self.assertIsNotNone(key)

    def test_legacy_extract_state_loads_without_its_chat_cursor(self):
        key = self.save()
        state = self.store.read('fake/memory/_agent/state.jsonl')[-1]['state']
        self.store.replace('fake/memory/_agent/state.jsonl',
                           {'state': {**state, 'cursor': 4, 'pending': [{'id': 0, 'attempts': 1}]}})
        reopened = self.open()
        self.assertNotIn('cursor', reopened.state)
        self.assertNotIn('pending', reopened.state)
        self.assertIn(key, reopened.command('/memory'))

    def test_delete_stays_out_of_recall_even_if_delete_does_not_confirm(self):
        key = self.save()
        self.memory.command(f'/delete {key}')
        with patch.object(self.memory.brain_authority, 'call', side_effect=RuntimeError('fictional failure')):
            self.assertIn('没能确认', self.memory.command(f'/delete {key} 确认'))
        self.assertEqual(self.memory.visible([(key, 'x')]), [])
        self.assertNotIn(key, self.memory.command('/memory'))
        self.assertIn('已删除', self.memory.command(f'/delete {key}'))
        self.assertIn('没有这个记忆编号', self.memory.command(f'/delete {key} 确认'))

    def test_delete_confirm_without_asking_first_only_shows_the_memory(self):
        key = self.save()
        self.assertIn(f'/delete {key} 确认', self.memory.command(f'/delete {key} 确认'))
        self.assertNotIn('deleted', self.memory.state['entries'][key])
        self.assertIn('已删除', self.memory.command(f'/delete {key} 确认'))

    def test_delete_unknown_number_changes_nothing(self):
        self.assertIn('没有这个记忆编号', self.memory.command('/delete nope 确认'))

    def test_every_visible_hit_is_provenanced_and_nohit(self):
        empty = self.memory.context('something new')
        self.assertIn('No memories were recalled for this turn', empty[-1]['content'])
        self.assertIn('not newly said', empty[-1]['content'])
        self.assertNotRegex('\n'.join(item['content'] for item in empty), r'[\u3400-\u9fff]')
        for i in range(5):
            seed_brain_memory(self.memory, str(i), f'body {i}', title=f'title {i}')
        text = self.memory.context('body')[-1]['content']
        # Ticket 419: the old "top three only" cut is gone; the request budget decides how many fit.
        self.assertEqual(text.count('[bucket_id:'), 5)
        self.assertIn('body 4', text)

    def test_later_turn_still_recalls_relevant_memories_without_opening(self):
        seed_brain_memory(self.memory, 'fictional', 'relevant remembered event', title='Relevant')
        self.memory.refresh_opening()
        context = self.memory.context('relevant', include_opening=False)
        self.assertEqual(len(context), 1)
        self.assertNotIn('Opening memories', context[0]['content'])
        self.assertIn('relevant remembered event', context[0]['content'])
        self.assertEqual(self.memory.last_context_refs, ['fictional'])

    def test_ordinary_hits_parses_bucket_blocks_and_respects_limit(self):
        raw = '[bucket_id:m1] one\n\n[bucket_id:m2] two\n\n[bucket_id:m3] three'
        self.assertEqual([k for k, _ in ordinary_hits(raw, limit=2)], ['m1', 'm2'])
        self.assertEqual(ordinary_hits(''), [])

    def diagnostics_text(self):
        return (Path(self.temp.name) / 'data/fake/memory/_agent/diagnostics.jsonl').read_text(encoding='utf-8')

    def test_failed_memory_tool_diagnostic_omits_arguments_and_memory_body(self):
        with patch.object(self.memory.brain_authority, 'call', side_effect=RuntimeError('fictional failure')):
            with self.assertRaises(RuntimeError):
                self.memory.call('hold', {'content': 'FICTIONAL_MEMORY_BODY',
                                          'query': 'FICTIONAL_QUERY', 'title': 'fictional'})
        row = json.loads(self.diagnostics_text().splitlines()[-1])
        self.assertEqual(row['code'], 'memory_tool_failed')
        self.assertEqual(row['tool'], 'hold')
        self.assertEqual(row['error_type'], 'RuntimeError')
        self.assertNotIn('FICTIONAL_MEMORY_BODY', self.diagnostics_text())
        self.assertNotIn('FICTIONAL_QUERY', self.diagnostics_text())

    def test_memory_tool_diagnostic_keeps_only_the_safe_error_code(self):
        with patch.object(self.memory.brain_authority, 'call', side_effect=MemoryToolError('unknown')):
            with self.assertRaises(MemoryToolError):
                self.memory.call('breath_search', {'query': 'FICTIONAL_QUERY'})
        row = json.loads(self.diagnostics_text().splitlines()[-1])
        self.assertEqual(row, {
            'time': row['time'], 'code': 'memory_tool_failed', 'tool': 'breath_search',
            'error_type': 'MemoryToolError', 'error_code': 'unknown',
        })
        self.assertNotIn('FICTIONAL_QUERY', self.diagnostics_text())

    def test_retrieval_failure_records_safe_stage_without_query_or_memory(self):
        with patch.object(self.memory, 'search_candidates', side_effect=MemoryToolError('unknown')):
            self.memory.context('FICTIONAL_QUERY')
        row = json.loads(self.diagnostics_text().splitlines()[-1])
        self.assertEqual(row, {
            'time': row['time'], 'code': 'retrieval_failed', 'stage': 'breath_search',
            'error_type': 'MemoryToolError', 'error_code': 'unknown',
        })
        self.assertNotIn('FICTIONAL_QUERY', self.diagnostics_text())

    def test_roles_and_redirected_directories(self):
        self.assertNotEqual(memory_dir(self.store.root, 'a'), memory_dir(self.store.root, 'b'))
        for key in ('../b', 'a/b', '..'):
            with self.assertRaises(ValueError):
                memory_dir(self.store.root, key)
        self.cfg.id = 'second'
        other = self.open()
        self.assertEqual(other.state['entries'], {})

    def test_chat_injects_memory_and_updates_truth(self):
        model = Mock(return_value=('reply', 200, 50, 0))
        chat = Chat(self.cfg, self.store, self.budget, model, self.memory)
        chat.send('hello')
        sent = model.call_args.args[0]
        self.assertIn('Long-term memory:', sent[1]['content'])
        self.assertIn('not newly said', sent[3]['content'])
        self.assertEqual([r['role'] for r in self.store.read('fake/chat.jsonl')], ['user', 'assistant'])

    def test_concurrent_reservations_share_one_atomic_limit(self):
        self.budget.daily = Decimal('0.15')
        results = []
        def reserve():
            try:
                self.budget.estimate('fake', 'embed', 100000, '1')
                results.append(True)
            except UserError:
                results.append(False)
        threads = [threading.Thread(target=reserve) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), [False, True])

    def test_recovered_legacy_reservation_is_settled_once_after_restart(self):
        pending = self.budget.reserve_amount('fake', 'fake-chat', Decimal('0.0002'),
                                             'ombre-model-estimate', estimated_tokens=150)
        self.memory.__exit__(None, None, None)
        reopened = self.open()
        self.assertEqual(self.budget.totals()[2], 0)
        rows = self.store.read('costs.jsonl')
        settles = [row for row in rows if row['type'] == 'settle' and row['id'] == pending[0]]
        self.assertEqual(len(settles), 1)
        self.assertEqual(settles[0]['amount'], str(pending[1]))
        self.assertEqual(self.budget.settle_estimate(pending, 'duplicate-recovery'), False)
        self.assertEqual(len([row for row in self.store.read('costs.jsonl')
                              if row['type'] == 'settle' and row['id'] == pending[0]]), 1)
        reopened.__exit__(None, None, None)
