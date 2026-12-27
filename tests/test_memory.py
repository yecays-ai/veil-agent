import json
import sqlite3
import struct
from decimal import Decimal
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from veil.brain.memory_agent import Memory, memory_dir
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
             brain_writer._sha(content), raw, brain_writer._sha(raw), '', '{}',
             created, importance, int(bool(pinned)), why_remembered, mtype, 0,
             int(bool(is_tombstone)), int(bool(is_deleted)), '{}'))
        if vector is not None:
            blob = struct.pack(f'<{len(vector)}f', *vector)
            conn.execute(
                'INSERT OR REPLACE INTO vectors(memory_id,dim,vector,vector_sha256,updated_at,content_hash) '
                'VALUES(?,?,?,?,?,?)',
                (memory_id, len(vector), blob, brain_writer._sha(blob),
                 created, brain_writer._sha(content)))
        brain_writer.refresh_digest(conn)
    finally:
        conn.close()


class MemoryToolError(RuntimeError):
    code = 'unknown'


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
        return self.memory.created_id(text)

    def _brain_row(self, memory, memory_id):
        conn = sqlite3.connect(str(memory.brain_authority.db_path), timeout=30)
        try:
            return conn.execute(
                'SELECT id, is_deleted, bucket FROM memories WHERE id = ?',
                (memory_id,)).fetchone()
        finally:
            conn.close()

    def test_continuations_survive_upgrade_and_reopen_with_one_authority(self):
        from contextlib import closing
        from types import SimpleNamespace
        from veil.brain.brain_p4_api import library
        from veil.brain.memory_native import NativeMemoryTools
        from veil.brain.storage.brain_migrate import migrate_role
        before, note, after, newest = [self.save(title) for title in ('before','note','after','newest')]
        db_path = self.memory.brain_authority.db_path
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("DROP INDEX relations_continued_by")
            db.execute("DELETE FROM meta WHERE key='continuations_v1'")
            for key, targets in ((note,[after,before]),(before,[note]),(newest,[note])):
                db.execute("INSERT INTO sidecar_state(memory_id,links_json,sources_json) VALUES(?,?,'[]') "
                           "ON CONFLICT(memory_id) DO UPDATE SET links_json=excluded.links_json",
                           (key,json.dumps(targets)))
            brain_writer.apply_digest(db)

        def related(memory):
            hub = SimpleNamespace(chat=SimpleNamespace(memory=memory,store=self.store,cfg=self.cfg))
            item, = library(hub, {'id':[note]})['items']
            return tuple([r['memory_id'] for r in item[k]] for k in ('links','continued_by'))

        self.assertEqual(related(self.memory), ([after,before],[before,newest]))
        migrate_role(self.store,self.cfg.id)
        self.assertEqual(related(self.open()), ([after,before],[before,newest]))
        self.assertTrue(NativeMemoryTools(self.memory).panel_archive(before)[0])
        self.assertEqual(related(self.memory), ([after,before],[before,newest]))  # archived card still exists
        self.assertTrue(NativeMemoryTools(self.memory).panel_delete(newest)[0])
        self.assertEqual(related(self.open()), ([after,before],[before]))
        with closing(sqlite3.connect(db_path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sidecar_state WHERE links_json!='[]'").fetchone()[0], 0)
            self.assertFalse(db.execute("SELECT 1 FROM relations WHERE memory_id=? OR target_id=?", (newest,newest)).fetchone())

    def test_permanent_deletion_leaves_no_derived_search_terms_in_sqlite_backup(self):
        from contextlib import closing
        from veil.brain.memory_native import NativeMemoryTools
        target, control = self.save('qvx'), self.save('bbb')
        path = self.memory.brain_authority.db_path
        with closing(sqlite3.connect(path)) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='library_memories'").fetchone():
                self.skipTest('SQLite has no FTS5 trigram support')
            self.assertTrue(any(b'qvx' in block for block, in db.execute('SELECT block FROM library_memories_data')))
        self.assertTrue(NativeMemoryTools(self.memory).panel_delete(target)[0])
        with closing(sqlite3.connect(path)) as db, closing(sqlite3.connect(':memory:')) as snapshot:
            db.backup(snapshot)
            self.assertEqual(snapshot.execute('SELECT id FROM memories').fetchall(), [(control,)])
            self.assertFalse(any(b'qvx' in block for block, in snapshot.execute('SELECT block FROM library_memories_data')))
            self.assertEqual(snapshot.execute("SELECT k,v FROM library_memories_config").fetchall(), [('version',4)])

    def test_delete_needs_confirmation_then_erases_from_list_and_recall(self):
        key, other = self.save('secret body'), self.save('kept body')
        asked = self.memory.command(f'/delete {key}')
        self.assertIn(f'/delete {key} 确认', asked)
        self.assertIn('不能恢复', asked)
        self.assertNotIn('/forget', asked)
        self.assertEqual(self._brain_row(self.memory, key)[1], 0)
        done = self.memory.command(f'/delete {key} 确认')
        self.assertIn('已删除', done)
        self.assertIn('抹掉', done)
        self.assertIn('不能恢复', done)
        self.assertIsNone(self._brain_row(self.memory, key))
        self.assertIsNotNone(self._brain_row(self.memory, other))
        self.assertTrue(self.memory.deleted_for(key))
        self.assertNotIn(key, self.memory.command('/memory'))
        self.assertEqual(self.memory.context_visible([(key, 'x')]), [])
        self.assertIn('没有这个记忆编号', self.memory.command(f'/delete {key} 确认'))
        self.assertFalse((self.store.root / 'fake/memory/_agent/state.jsonl').exists())

    def test_panel_delete_erases_migrated_drafts_without_losing_other_reviews(self):
        from veil.brain.memory_native import NativeMemoryTools
        from veil.brain.recent_experiences import legacy_failure_ref
        from veil.brain.storage.brain_migrate import migrate_experience_reviews
        key, other = self.save('private marker'), self.save('keep this')
        ledger, failures = 'fake/experience-memory.jsonl', 'fake/experience-memory-failures.jsonl'
        self.store.append(ledger, dict(kind='deferred-update', deferred_key='x', memory_id=key,
                                      text='private marker', seen='private marker'))
        self.store.append(ledger, dict(kind='manual-review', source_key='y', items=[
            dict(id=key, ref='a', draft='private marker'), dict(id=other, ref='b', draft='keep this')]))
        self.store.append(failures, dict(kind='update', id=key, draft='private marker', seen='private marker'))
        legacy = dict(time='old', kind='entry', title='private marker', draft='private marker', source_key='z')
        self.store.append(failures, legacy)
        self.store.append(ledger, dict(kind='recovery-state', source_key='z', ref=legacy_failure_ref(legacy),
                                       status='recovered', memory_id=key))
        migrate_experience_reviews(self.store, 'fake')
        backup, = (self.store.root / 'fake/archive').glob('experience-reviews-*/experience-memory.jsonl')
        self.assertIn(b'private marker', backup.read_bytes())
        native = NativeMemoryTools(self.memory, 500)
        with patch('veil.brain.storage.brain_writer.save_delete_request', side_effect=OSError('receipt unavailable')):
            self.assertEqual(native.panel_delete(key), (False, '未确认删除，稍后可以重试。'))
        self.assertTrue(self.open().refresh_visibility(key))
        # Even a later damaged target line must be detected before any former file is rewritten.
        original = backup.read_bytes()
        backup.write_bytes(original + ('{"memory_id":"' + key).encode())
        failure_file = self.store.root / failures
        before = failure_file.read_bytes()
        self.assertFalse(native.panel_delete(key)[0])
        self.assertEqual(failure_file.read_bytes(), before)
        torn_other = b'{"unrelated_incomplete":'
        backup.write_bytes(original + torn_other)
        from veil.paths import atomic_write_bytes
        def unavailable(path, data):
            if path == backup:
                raise OSError('fixture: archive unavailable after first write')
            atomic_write_bytes(path, data)
        with patch('veil.paths.atomic_write_bytes', side_effect=unavailable):
            ok, message = native.panel_delete(key)
        self.assertFalse(ok)
        self.assertIn('不再参与召回', message)
        self.assertFalse(self.open().refresh_visibility(key))
        self.assertNotEqual(failure_file.read_bytes(), before)
        self.assertTrue(self.open()._brain_read(lambda r: r.confirmed_delete_pending(key)))
        self.assertTrue(NativeMemoryTools(self.open(), 500).panel_delete(key)[0])
        self.assertTrue(backup.read_bytes().endswith(torn_other))
        migrate_experience_reviews(self.store, 'fake')
        self.assertTrue(self.open().deleted_for(key))
        for path in (self.store.root / ledger, self.store.root / failures, backup):
            self.assertNotIn(b'private marker', path.read_bytes())
        self.assertEqual(next(r['items'] for r in self.store.read(ledger) if r.get('source_key') == 'y'),
                         [dict(id=other, ref='b', draft='keep this', entry_index=1)])

    def test_memories_deleted_before_erase_existed_are_erased_once_on_start(self):
        key = self.save('old secret')
        from contextlib import closing
        from veil.brain.storage import brain_writer
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db:
            db.execute("UPDATE memories SET is_deleted=1 WHERE id=?", (key,))
            brain_writer.refresh_digest(db)
        self.store.replace('fake/memory/_agent/state.jsonl',
                           {'state': {'entries': {key: {'hidden': True, 'deleted': True}}}})
        archived = self.save('archived not deleted')
        self.memory.call('trace_mem', {'bucket_id': archived, 'archive': True})
        reopened = self.open()
        self.assertIsNone(self._brain_row(reopened, key))
        self.assertIsNotNone(self._brain_row(reopened, archived))
        self.assertIn('彻底抹掉 1 条', ' '.join(reopened.notices()))
        self.assertEqual(self.open().notices(), [])

    def test_replayed_legacy_delete_does_not_resurrect_the_pending_marker(self):
        from veil.brain.memory_native import NativeMemoryTools
        key = self.save('fictional already erased')
        self.assertTrue(NativeMemoryTools(self.memory).panel_delete(key)[0])
        self.store.replace('fake/memory/_agent/state.jsonl',
                           {'state': {'entries': {key: {'hidden': True, 'deleted': True}}}})
        reopened = self.open()
        self.assertTrue(reopened.deleted_for(key))
        self.assertFalse(reopened._brain_read(lambda reader: reader.confirmed_delete_pending(key)))
        self.assertEqual(reopened.notices(), [])

    def test_torn_optional_failure_ledger_does_not_block_memory_and_can_be_retried(self):
        from contextlib import closing
        ledger = self.store.root / 'fake/experience-memory-failures.jsonl'
        torn = b'{"kind":'
        ledger.write_bytes(torn)
        def migrated():
            with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db:
                return db.execute("SELECT 1 FROM meta WHERE key='experience_reviews_v1'").fetchone()
        with closing(sqlite3.connect(self.memory.brain_authority.db_path)) as db, db:
            db.execute("DELETE FROM meta WHERE key='experience_reviews_v1'")
        with self.assertLogs('veil.brain.storage.brain_migrate', level='WARNING'):
            reopened = self.open()
        self.assertEqual(ledger.read_bytes(), torn)
        self.assertIsNone(migrated())
        self.assertIn('新建→', reopened.call('hold', {'title': 'A note', 'content': 'fictional live memory'}))
        ledger.write_text(json.dumps({'kind': 'entry', 'draft': 'fixed fictional draft', 'source_key': 'fixture'})+'\n',
                          encoding='utf8')
        self.open()
        self.assertTrue(migrated())
        reviews = self.store.read('fake/experience-memory.jsonl')
        self.assertIn('fixed fictional draft', [item['draft'] for row in reviews for item in row.get('items', [])])

    def test_failed_delete_stays_private_until_retry_here_or_after_restart(self):
        kept, immediate, later = [self.save(label) for label in ('kept body', 'immediate retry', 'later retry')]
        with patch('veil.brain.storage.brain_writer.hard_delete', side_effect=RuntimeError('fictional failure')):
            for key in (immediate, later):
                self.memory.command(f'/delete {key}')
                self.assertIn('没能确认', self.memory.command(f'/delete {key} 确认'))
                self.assertIsNotNone(self._brain_row(self.memory, key))
                self.assertEqual(self.memory.context_visible([(key, 'x')]), [])
                self.assertNotIn(key, self.memory.command('/memory'))
        self.assertIn('已删除', self.memory.command(f'/delete {immediate}'))
        self.assertIn('没有这个记忆编号', self.memory.command(f'/delete {immediate} 确认'))

        reopened = self.open()
        self.assertIsNotNone(self._brain_row(reopened, later))
        self.assertEqual(reopened.context_visible([(kept, 'x'), (later, 'y')]), [(kept, 'x')])
        self.assertNotIn(later, reopened.command('/memory'))
        reopened.command(f'/delete {later} 确认')
        self.assertIsNone(self._brain_row(reopened, later))

    def test_hide_commands_are_retired_and_change_nothing(self):
        key = self.save()
        for command in (f'/forget {key}', f'/forget {key} 确认', f'/restore {key}'):
            self.assertIn('隐藏功能已取消', self.memory.command(command))
        self.assertIn(key, self.memory.command('/memory'))
        self.assertNotIn('/forget', self.memory.command('/memory'))
        self.assertEqual(self.memory.context_visible([(key, 'x')]), [(key, 'x')])

    def test_legacy_shadow_is_not_rebuilt_after_restart_or_new_save(self):
        key = self.save()
        path = 'fake/memory/_agent/state.jsonl'
        self.store.replace(path, {'state': {'entries': {}, 'cursor': 4}})
        reopened = self.open()
        self.assertIn(key, reopened.command('/memory'))
        self.save()
        self.assertFalse((self.store.root / path).exists())

    def test_delete_confirm_without_asking_first_only_shows_the_memory(self):
        key = self.save()
        self.assertIn(f'/delete {key} 确认', self.memory.command(f'/delete {key} 确认'))
        self.assertFalse(self.memory.deleted_for(key))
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
        self.assertEqual(self.memory.last_context_sources[id(context[0])], ('memory.recalled', {'fictional': 'search'}))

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
        with patch('veil.brain.recall.brain_retrieval.active_search', side_effect=MemoryToolError('unknown')):
            with self.assertRaises(MemoryToolError):
                self.memory.search('FICTIONAL_QUERY')
        row = json.loads(self.diagnostics_text().splitlines()[-1])
        self.assertEqual(row, {
            'time': row['time'], 'code': 'memory_tool_failed', 'tool': 'recall',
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
        self.assertIn('还没有保存任何记忆', other.command('/memory'))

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
