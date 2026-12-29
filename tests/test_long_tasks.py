import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.chat_fixture import _text_message, _tool_message, write_character
from veil.autonomy.long_tasks import LongTaskStore
from tests.file_tool_fixture import file_tool_options
from veil.tools.tool_access import ToolBinding, ToolDirectory
from veil.tools.tools_agent import FilesystemTools
from veil.chat.request_context import model_tool_result
from veil.core.agent_types import RequestFailed
from veil.core.veil_agent import Budget, Chat, Store, UserError


class LongTaskTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'data')
        self.tasks = LongTaskStore(self.store, 'peter')

    def create(self):
        result, state, _ = self.tasks.invoke('quest_update', {
            'action': 'create', 'title': 'Three-part study', 'goal': 'Produce three verified sections.'})
        self.assertEqual(state, '成功', result)
        self.assertEqual(model_tool_result('quest_update', result, state), result)
        self.assertTrue(result.startswith('Long task created with ID '))
        return self.tasks.read()['task_id']

    def test_desktop_edit_keeps_existing_task_and_progress(self):
        task_id = self.create()
        self.tasks.invoke('quest_update', {'action':'update','task_id':task_id,
                                               'progress_update':'Saved evidence.'})
        edited = self.tasks.edit_from_desktop(task_id, {'title': 'Renamed', 'content': 'Revised goal'})
        self.assertEqual(edited['task_id'], task_id)
        self.assertEqual(edited['progress'][0]['text'], 'Saved evidence.')
        self.assertEqual(self.tasks.read()['updated_by'], 'user')

    def test_pause_and_resume_from_life_keep_the_same_task_after_restart(self):
        from veil.life.life_records import edit_desktop_record

        task_id = self.create()
        chat = SimpleNamespace(long_tasks=self.tasks)
        body = {'id': 'long-task:' + task_id, 'expected_revision': 0}
        status, result = edit_desktop_record(chat, dict(body, state='paused'))
        self.assertEqual(status, 200, result)
        chat.long_tasks = LongTaskStore(self.store, 'peter')
        update = dict(action='update', task_id=task_id, progress_update='Next result.')
        self.assertEqual(chat.long_tasks.invoke('quest_update', update)[1], '被拒绝')
        status, result = edit_desktop_record(chat, dict(body, state='active'))
        self.assertEqual(status, 200, result)
        self.assertEqual(chat.long_tasks.invoke('quest_update', update)[1], '成功')

    def test_rejected_status_does_not_commit_a_partial_desktop_edit(self):
        from veil.life.life_records import edit_desktop_record
        task = self.create()
        chat = SimpleNamespace(long_tasks=self.tasks)
        before = self.tasks.path.read_bytes()
        status, _ = edit_desktop_record(chat, {'id': 'long-task:' + task, 'title': 'New', 'state': 'invalid'})
        self.assertEqual(status, 400)
        self.assertEqual(self.tasks.path.read_bytes(), before)

    def test_life_edits_keep_new_progress_but_reject_a_stale_title(self):
        from veil.life.life_records import edit_desktop_record
        task_id = self.create()
        chat = SimpleNamespace(long_tasks=self.tasks)
        stale = {'id': 'long-task:' + task_id, 'title': 'Original', 'content': 'Edit', 'expected_revision': 0}
        self.tasks.invoke('quest_update', {'action': 'update', 'task_id': task_id, 'progress_update': 'Done A'})
        status, result = edit_desktop_record(chat, dict(stale, title='New plan'))
        self.assertEqual(status, 200, result)
        self.assertEqual(result['record']['progress'][0]['text'], 'Done A')
        chat.long_tasks = LongTaskStore(self.store, 'peter')
        self.assertEqual(edit_desktop_record(chat, stale)[0], 400)
        self.assertEqual(chat.long_tasks.read()['title'], 'New plan')

    def test_lan_can_complete_from_life_page_without_typing_evidence(self):
        from veil.life.life_records import edit_desktop_record
        task_id = self.create()
        chat = SimpleNamespace(long_tasks=self.tasks)
        result, state, _ = self.tasks.invoke('quest_update', {
            'action': 'update', 'task_id': task_id, 'status': 'completed'})
        self.assertEqual(state, '被拒绝', result)
        status, response = edit_desktop_record(chat, {'id': 'long-task:' + task_id, 'state': 'completed'})
        self.assertEqual(status, 200, response)
        current = json.loads(self.tasks.invoke('quest_check', {})[0])
        self.assertEqual(current['completion_evidence'], '用户手动标记完成。')
        update = dict(action='update', task_id=current['task_id'], status='active')
        self.assertEqual(self.tasks.invoke('quest_update', update)[1], '被拒绝')
        self.assertEqual(json.loads(self.tasks.invoke('quest_check', {})[0]), current)

    def test_create_updates_and_refuses_to_replace_unfinished_task(self):
        task_id = self.create()
        result, state, _ = self.tasks.invoke('quest_update', {
            'action': 'create', 'title': 'Replacement', 'goal': 'New goal'})
        self.assertEqual(state, '被拒绝')
        self.assertIn(task_id, result)
        _, state, _ = self.tasks.invoke('quest_update', {
            'action': 'update', 'task_id': task_id, 'progress_update': 'Part one is in lab/part-one.md.',
            'next_step': 'Write part two.'})
        self.assertEqual(state, '成功')
        saved = self.tasks.read()
        self.assertEqual(saved['progress'][0]['text'], 'Part one is in lab/part-one.md.')
        self.assertEqual(saved['next_step'], 'Write part two.')

    def test_tasks_are_separated_by_role(self):
        self.create()
        ghost = LongTaskStore(self.store, 'ghost')
        self.assertIsNone(ghost.read())
        _, state, _ = ghost.invoke('quest_update', {
            'action': 'create', 'title': 'Ghost task', 'goal': 'Separate role task.',
            'next_step': 'Read notes.', 'progress_update': 'Saved outline.md', 'status': 'active'})
        self.assertEqual(state, '成功')
        self.assertEqual(ghost.read()['next_step'], 'Read notes.')
        self.assertEqual(ghost.read()['progress'][0]['text'], 'Saved outline.md')
        self.assertEqual(self.tasks.read()['next_step'], '')
        for tasks, title in ((self.tasks, 'Three-part study'), (ghost, 'Ghost task')):
            text, state, _ = tasks.invoke('quest_check', {})
            self.assertEqual(state, '成功')
            self.assertEqual(json.loads(text)['title'], title)

    def test_full_progress_rolls_oldest_into_archive_instead_of_refusing(self):
        from veil.autonomy.long_tasks import MAX_PROGRESS_ITEMS
        task_id = self.create()
        for index in range(MAX_PROGRESS_ITEMS + 2):
            _, state, _ = self.tasks.invoke('quest_update', {
                'action': 'update', 'task_id': task_id, 'progress_update': f'Step {index} done.'})
            self.assertEqual(state, '成功')
        progress = self.tasks.read()['progress']
        short = json.loads(self.tasks.invoke('quest_check', {})[0])['progress']
        self.assertTrue(short and len(short) < len(progress))
        self.assertEqual(short[-1], progress[-1])
        page = json.loads(self.tasks.invoke('quest_check', {'action': 'detail'})[0])
        shorter = {'action': 'detail', 'limit': 120}
        first = json.loads(self.tasks.invoke('quest_check', shorter)[0])
        second = json.loads(self.tasks.invoke('quest_check', dict(shorter, offset=first['next_offset']))[0])
        self.assertEqual(first['text'] + second['text'], page['text'][:240])
        self.assertEqual(self.tasks.invoke('quest_check', dict(shorter, limit=0))[1], '被拒绝')
        all_steps = json.loads(page['text'])['progress']
        self.assertEqual([r['text'] for r in all_steps], [f'Step {i} done.' for i in range(MAX_PROGRESS_ITEMS + 2)])
        from veil.tools.job_control import retained_output_hint
        hint = retained_output_hint(self.tasks.status_text())
        self.assertIn('quest_check(action=detail)', hint)
        self.assertEqual(len(progress), MAX_PROGRESS_ITEMS)
        self.assertEqual(progress[-1]['text'], f'Step {MAX_PROGRESS_ITEMS + 1} done.')
        archive = self.store.read('peter/long-task-progress-archive.jsonl')
        self.assertEqual([row['text'] for row in archive], ['Step 0 done.', 'Step 1 done.'])
        self.assertEqual(archive[0]['task_id'], task_id)

    def test_archive_pages_refresh_after_append_and_replacement(self):
        self.create()
        task = self.tasks.read()
        history = 'peter/long-task-history.jsonl'
        progress = 'peter/long-task-progress-archive.jsonl'
        for key in ('a', 'b', 'b'):
            self.store.append(history, dict(task, task_id=key, title='Archived ' + key, status='completed'))

        def check(**args):
            text, state, _ = self.tasks.invoke('quest_check', args, owner=True)
            self.assertEqual(state, '成功', text)
            return json.loads(text)

        with (patch.object(self.tasks, '_latest_tasks', wraps=self.tasks._latest_tasks) as scans,
              patch.object(self.tasks, '_summary', wraps=self.tasks._summary) as builds):
            first = check(action='history', limit=1)
            more = dict(action='history', offset=first['next_offset'], version=first['version'])
            self.assertEqual(check(**more)['tasks'][0]['task_id'], 'a')
            detail = dict(action='detail', task_id=first['tasks'][0]['task_id'])
            page = check(**detail, limit=30)
            part = check(**detail, offset=page['next_offset'])
            self.assertEqual(json.loads(page['text'] + part['text'])['title'], 'Archived b')
            self.assertEqual((scans.call_count, builds.call_count), (1, 1))
            self.assertEqual(self.tasks.invoke('quest_check', detail, task_control=True)[1], '被拒绝')
            self.store.append(progress, dict(task_id='b', text='saved'))
            self.assertEqual(json.loads(check(**detail)['text'])['progress'][0]['text'], 'saved')
            self.store.append(history, dict(task, task_id='c'))
            self.assertEqual(self.tasks.invoke('quest_check', more, owner=True)[1], '被拒绝')
            for name, row in [(progress, dict(task_id='b', time=task['created_at'], text='restored')),
                              (history, dict(task, task_id='b', title='Restored'))]:
                replacement = self.store.root / 'restored.jsonl'
                replacement.write_text(json.dumps(row), encoding='utf-8')
                replacement.replace(self.store.root / name)
            restored = json.loads(check(**detail)['text'])
            self.assertEqual((restored['title'], restored['progress'][0]['text']), ('Restored', 'restored'))
            (self.store.root / history).write_bytes(b'')
            self.assertEqual(self.tasks.invoke('quest_check', detail, owner=True)[1], '被拒绝')

    def test_historical_pending_write_keeps_id_and_blocks_current_dispatch(self):
        from veil.tools.tool_facts import action_replay_guard
        task_id = self.create()
        task = self.tasks.read()
        pending = {'tool': 'write_file', 'target': 'lab/old.txt', 'started_at': task['created_at'],
                   'state': '结果未知', 'verified_in_step': 1}
        task['pending_action'] = pending
        self.tasks.path.write_text(json.dumps(task), encoding='utf-8')
        reopened = LongTaskStore(self.store, 'peter')
        view = json.loads(reopened.status_text())['pending_action']
        self.assertEqual(view['tool'], 'scribble')
        self.assertEqual(view['operation_id'], reopened._operation_id(task_id, pending))
        guard = action_replay_guard(self.store, 'peter', reopened, autonomy=True, task_id=task_id,
                                    prior_request_id=None, parent_request_id=None, parent_message_id=None)
        args = {'path': 'lab/old.txt', 'content': 'fictional'}
        self.assertIn('unknown outcome', guard('scribble', args, args['path']))
        self.assertIsNone(guard('scribble', {**args, 'path': 'lab/new.txt'}, 'lab/new.txt'))

    def test_legacy_unknown_append_blocks_only_its_target_without_restoring_authority(self):
        task_id = self.create()
        legacy = self.tasks.read()
        legacy['pending_action'] = {
            'tool': 'append_file', 'target': 'lab/old.txt', 'started_at': legacy['created_at'],
            'state': '结果未知', 'verified_in_step': 1,
        }
        self.tasks.path.write_text(json.dumps(legacy), encoding='utf-8')
        reopened = LongTaskStore(self.store, 'peter')
        from veil.autonomy.long_tasks import TASK_UPDATE_TOOL as update
        from veil.tools.job_control import job_status_tool
        status = job_status_tool(owner=True)
        self.assertEqual(status.inputSchema['properties']['action']['enum'], ['status', 'detail', 'history'])
        self.assertEqual(reopened.invoke('quest_check', {'action': 'status'})[1], '成功')
        update_properties = update.inputSchema['properties']
        self.assertTrue({'resolve_pending', 'pending_operation_id'}.isdisjoint(update_properties))
        pending = json.loads(reopened.status_text())['pending_action']

        self.assertIn('unknown outcome', reopened.legacy_replay_refusal('append_file', 'lab/old.txt'))
        self.assertIsNone(reopened.legacy_replay_refusal('append_file', 'lab/new.txt'))
        self.assertIsNone(reopened.legacy_replay_refusal('read_notes', 'lab/old.txt'))
        _, state, _ = reopened.invoke('quest_update', {
            'action': 'update', 'task_id': task_id, 'resolve_pending': True,
            'pending_operation_id': pending['operation_id'],
        })
        self.assertEqual(state, '被拒绝')
        _, state, _ = reopened.invoke('quest_update', {
            'action': 'update', 'task_id': task_id, 'status': 'blocked',
        })
        self.assertEqual(state, '成功')
        self.assertIn('unknown outcome', reopened.legacy_replay_refusal('append_file', 'lab/old.txt'))
        self.assertEqual(reopened.invoke('quest_update', {
            'action': 'create', 'title': 'Different target', 'goal': 'Write a new fixture.'})[1], '成功')
        self.assertNotEqual(reopened.read()['task_id'], task_id)
        self.assertIn('unknown outcome', reopened.legacy_replay_refusal('append_file', 'lab/old.txt'))
        self.assertIsNone(reopened.legacy_replay_refusal('append_file', 'lab/new.txt'))

    def tool_character(self):
        return write_character(self.store.root.parent, role='peter', input_tokens=32768, output_tokens=80,
                                    config='''[tools]
enabled = true
max_steps = 6
max_output_tokens = 80
max_result_bytes = 4096
''')

    def test_autonomous_trace_checkpoints_the_memory_id_not_changed_display_title(self):
        cfg = self.tool_character()
        schema = SimpleNamespace(name='trace_mem', description='edit memory', inputSchema={
            'type': 'object', 'properties': {'bucket_id': {'type': 'string'}, 'content': {'type': 'string'}}})
        fake_tools = ToolDirectory([ToolBinding(
            lambda: (schema,),
            lambda *_: ('Memory changed.', '成功', 'Fictional new title（旧版本已留档）'),
            lambda name, args: 'Fictional old title')])
        call = _tool_message(('trace-one', 'trace_mem', {'bucket_id': 'memory-001', 'content': 'Corrected fictional memory.'}))
        model = Mock(side_effect=[(call, 100, 10, 0), (_text_message('Memory updated.'), 100, 10, 0)])
        budget = Budget(self.store)
        chat = Chat(cfg, self.store, budget, model, tools=fake_tools, output=lambda *_: None)
        self.create()

        result = chat.send("Correct the memory.", autonomy=True)

        saved = chat.long_tasks.read()
        self.assertEqual(result, 'Memory updated.')
        self.assertIsNone(saved['pending_action'])
        from veil.core.facts import stable_hash

        receipts = [row for row in self.store.read('peter/tools.jsonl')
                    if row.get('tool') == 'trace_mem']
        self.assertTrue(receipts)
        self.assertEqual(receipts[0]['target_hash'], stable_hash('memory-001'))
        self.assertEqual(receipts[-1]['state'], '成功')

    def test_dispatch_recovers_real_file_effect_after_model_failure_at_progress_limit(self):
        """The fake model chooses calls; checkpointing and file I/O stay real."""
        cfg = self.tool_character()
        workspace = self.store.root / 'peter' / 'workspace'
        workspace.mkdir(parents=True)
        files = FilesystemTools(self.store.root.parent, cfg, self.store)

        budget = Budget(self.store)
        first_model = Mock(side_effect=[
            (_tool_message(('write', 'scribble', {'path': 'checkpoint.txt', 'content': 'FICTIONAL_EFFECT'})), 100, 10, 0),
            RuntimeError('fictional provider disconnect'),
        ])
        chat = Chat(cfg, self.store, budget, first_model, approval=lambda _prompt: 'y', output=lambda *_: None,
                    **file_tool_options(files))
        from veil.autonomy.long_tasks import MAX_PROGRESS_ITEMS

        task_id = self.create()
        progress = [f'Fictional prior progress {index + 1}.' for index in range(MAX_PROGRESS_ITEMS)]
        for item in progress:
            self.assertEqual(self.tasks.invoke('quest_update', {
                'action': 'update', 'task_id': task_id, 'progress_update': item})[1], '成功')
        evidence = 'The fictional file was written and reported saved.'
        completion = {'action': 'update', 'task_id': task_id, 'status': 'completed', 'progress_update': evidence}
        before = self.tasks.path.read_bytes()
        with patch('veil.paths.os.replace', side_effect=OSError('simulated interruption')):
            with self.assertRaises(UserError):
                self.tasks.invoke('quest_update', completion)
        self.assertEqual(self.tasks.path.read_bytes(), before)
        self.assertEqual(self.tasks.read()['status'], 'active')
        self.assertFalse(self.tasks.read().get('completion_evidence'))
        with self.assertRaisesRegex(RequestFailed, 'RuntimeError'):
            chat.send("Run fictional task.", autonomy=True)
        self.assertTrue((workspace / 'checkpoint.txt').exists(), self.store.read('peter/tools.jsonl'))
        self.assertEqual((workspace / 'checkpoint.txt').read_text(encoding='utf-8'), 'FICTIONAL_EFFECT')
        # Ticket 152: the write returned success before the provider failed, so it is recorded
        # as done and the next run can finish the task without a read-back.
        self.assertIsNone(chat.long_tasks.read()['pending_action'])
        writes = [row for row in self.store.read('peter/tools.jsonl')
                  if row.get('tool') == 'scribble' and row.get('state') == '成功']
        self.assertEqual(len(writes), 1)

        resumed = Chat(cfg, self.store, budget, None, approval=lambda _prompt: 'y', output=lambda *_: None,
                    **file_tool_options(files))
        resumed.model = Mock(side_effect=[
            (_tool_message(('complete', 'quest_update', completion)), 100, 10, 0),
            (_text_message('Fictional task completed.'), 100, 10, 0),
        ])
        reply = resumed.send("Resume safely.", autonomy=True)
        saved = resumed.long_tasks.read()
        self.assertEqual(reply, 'Fictional task completed.')
        self.assertEqual(saved['status'], 'completed')
        self.assertEqual([row['text'] for row in saved['progress']], progress)
        self.assertEqual(saved['completion_evidence'], evidence)
        self.assertIsNone(saved['pending_action'])
        self.assertEqual([row for row in self.store.read('peter/tools.jsonl')
                          if row.get('tool') == 'scribble' and row.get('state') == '成功'], writes)
        reopened = LongTaskStore(self.store, 'peter')
        self.assertEqual(reopened.read(), saved)
        current = json.loads(reopened.invoke('quest_check', {})[0])
        self.assertEqual(current['completion_evidence'], evidence)
        update = dict(action='update', task_id=current['task_id'], status='active')
        self.assertEqual(reopened.invoke('quest_update', update)[1], '被拒绝')
        self.assertEqual(reopened.invoke('quest_update', {
            **completion, 'progress_update': 'Must not overwrite original evidence'})[1], '被拒绝')
        self.assertEqual(reopened.read(), saved)
        self.assertEqual(reopened.invoke('quest_update', {
            'action': 'create', 'title': 'Next fictional task', 'goal': 'Not blocked by the completed one.'})[1], '成功')
        archive = LongTaskStore(self.store, 'peter')
        history = json.loads(archive.invoke('quest_check', {'action': 'history'}, owner=True)[0])
        ref = history['tasks'][0]
        args = dict(action='detail', task_id=ref['task_id'])
        self.assertEqual(archive.invoke('quest_check', args, task_control=True)[1], '被拒绝')
        page = json.loads(archive.invoke('quest_check', args, owner=True)[0])
        self.assertEqual(json.loads(page['text'])['completion_evidence'], evidence)
        from veil.life.life_records import LifeRecords, desktop_records
        life = desktop_records(SimpleNamespace(long_tasks=archive, life_records=LifeRecords(self.store, 'peter')))
        old = next(row for row in life['records'] if row['id'] == 'long-task:' + ref['task_id'])
        self.assertEqual(old['progress'][-1]['text'], evidence)
        self.assertIsNone(reopened.legacy_replay_refusal('append_file', 'lab/new-note.md'))

if __name__ == '__main__':
    unittest.main()
